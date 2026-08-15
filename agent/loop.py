"""
agent/loop.py
=============
The observe→decide→act discovery loop.

Each iteration:
  1. Observe: capture ARIA tree + URL + title + screenshot
  2. Decide: send observation to LLM, get one AgentAction
  3. Act: execute the action via Playwright
  4. Log: record full step detail to transcript (raw log)
  5. Check stopping conditions: done, escalate, max steps, repeated no-op

The raw transcript produced here is kept separate from the compiled artifact.
The compiler (compiler.py) transforms the transcript into the reusable artifact.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from playwright.sync_api import Page

from agent.actor import ActionResult, execute_action
from agent.llm_client import call_llm
from agent.observer import get_page_state, get_screenshot
from artifact.schema import AgentAction, AgentActionKind
from guardrails.allowlist import AllowlistChecker
from guardrails.redactor import redact


@dataclass
class TranscriptStep:
    """One entry in the raw discovery transcript."""
    step_num: int
    timestamp: float
    # Observation (condensed for log readability; full tree in screenshot)
    url: str
    page_title: str
    accessibility_tree_summary: str  # First 500 chars of ARIA tree
    # Decision
    action: dict  # Serialized AgentAction
    llm_reasoning: str
    # Execution
    action_result: dict  # Serialized ActionResult
    screenshot_path: Optional[str] = None


@dataclass
class DiscoveryRun:
    """The full output of a discovery loop run."""
    run_id: str
    goal: str
    success: bool
    steps: list[TranscriptStep] = field(default_factory=list)
    final_url: str = ""
    final_title: str = ""
    stop_reason: str = ""
    extracted_values: dict[str, Any] = field(default_factory=dict)
    evidence_dir: str = ""


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def run_discovery(
    page: Page,
    goal: str,
    run_id: str,
    evidence_dir: str | Path,
    max_steps: int = 25,
    no_op_limit: int = 3,
    llm_model: str = "claude-opus-4-5",
) -> DiscoveryRun:
    """
    Run the observe→decide→act loop until the goal is reached or a stopping
    condition fires.

    Args:
        page: Active Playwright page (pre-navigated or at start URL).
        goal: Natural-language goal statement.
        run_id: Unique identifier for this discovery run.
        evidence_dir: Directory to save screenshots and logs.
        max_steps: Maximum loop iterations before forced escalation.
        no_op_limit: How many identical-action repeats trigger stuck detection.
        llm_model: Claude model to use.

    Returns:
        DiscoveryRun with full transcript and outcome.
    """
    evidence_path = Path(evidence_dir)
    evidence_path.mkdir(parents=True, exist_ok=True)
    screenshots_dir = evidence_path / "screenshots"
    screenshots_dir.mkdir(exist_ok=True)

    allowlist = AllowlistChecker()
    action_history: list[dict] = []
    transcript_steps: list[TranscriptStep] = []
    extracted_values: dict[str, Any] = {}

    # Repeated-action detection
    last_action_signature = None
    no_op_count = 0

    print(f"\n{'='*60}")
    print(f"Discovery Run: {run_id}")
    print(f"Goal: {goal}")
    print(f"{'='*60}\n")

    for step_num in range(1, max_steps + 1):
        print(f"\n--- Step {step_num}/{max_steps} ---")

        # === OBSERVE ===
        page_state = get_page_state(page)
        screenshot_path = get_screenshot(
            page,
            screenshots_dir / f"step_{step_num:03d}.png",
        )

        print(f"  URL:   {page_state['url']}")
        print(f"  Title: {page_state['title']}")
        print(f"  ARIA:  {page_state['accessibility_tree'][:200]}...")

        # === DECIDE ===
        action: AgentAction = call_llm(
            goal=goal,
            page_state=page_state,
            action_history=action_history,
            model=llm_model,
        )

        print(f"  Action: [{action.kind.value}] {action.target_description or action.value or action.message or ''}")
        print(f"  Reasoning: {action.reasoning[:200]}")

        # === GUARD: Allowlist check before acting ===
        if action.kind not in {AgentActionKind.DONE, AgentActionKind.ESCALATE, AgentActionKind.WAIT}:
            block = allowlist.check(
                url=page_state["url"],
                action_type=action.kind.value,
            )
            if block.blocked:
                print(f"  ⛔ BLOCKED: {block.reason}")
                transcript_steps.append(TranscriptStep(
                    step_num=step_num,
                    timestamp=time.time(),
                    url=page_state["url"],
                    page_title=page_state["title"],
                    accessibility_tree_summary=page_state["accessibility_tree"][:500],
                    action=_serialize_action(action),
                    llm_reasoning=action.reasoning,
                    action_result={"success": False, "description": f"BLOCKED: {block.reason}"},
                    screenshot_path=screenshot_path,
                ))
                break

        # === Repeated-action / stuck detection ===
        action_sig = f"{action.kind.value}:{action.target_description}:{action.value}"
        if action_sig == last_action_signature:
            no_op_count += 1
            if no_op_count >= no_op_limit:
                print(f"  ⚠️  Stuck: same action repeated {no_op_count}x with no state change")
                action = AgentAction(
                    kind=AgentActionKind.ESCALATE,
                    reasoning="Repeated identical action with no state change",
                    message=f"Stuck: '{action_sig}' repeated {no_op_count} times",
                )
        else:
            last_action_signature = action_sig
            no_op_count = 0

        # === ACT ===
        result: ActionResult = execute_action(page, action)

        if result.extracted_value and action.value:
            extracted_values[action.value] = result.extracted_value

        print(f"  Result: {'✅' if result.success else '❌'} {result.description[:150]}")
        if result.error:
            print(f"  Error:  {result.error}")

        # Build history entry for next LLM call
        history_entry = {
            "step_num": step_num,
            "action": f"{action.kind.value}:{action.target_description or action.value or ''}",
            "result": "ok" if result.success else f"error: {result.error}",
        }
        action_history.append(history_entry)

        # Record in transcript (redact sensitive values before logging)
        step_record = TranscriptStep(
            step_num=step_num,
            timestamp=time.time(),
            url=page_state["url"],
            page_title=page_state["title"],
            accessibility_tree_summary=redact(page_state["accessibility_tree"][:500]),
            action=_serialize_action(action),
            llm_reasoning=redact(action.reasoning),
            action_result=_serialize_result(result),
            screenshot_path=screenshot_path,
        )
        transcript_steps.append(step_record)

        # === STOPPING CONDITIONS ===
        if action.kind == AgentActionKind.DONE:
            print(f"\n✅ Goal achieved at step {step_num}: {action.message}")
            return DiscoveryRun(
                run_id=run_id,
                goal=goal,
                success=True,
                steps=transcript_steps,
                final_url=page.url,
                final_title=result.page_title_after,
                stop_reason="done",
                extracted_values=extracted_values,
                evidence_dir=str(evidence_path),
            )

        if action.kind == AgentActionKind.ESCALATE:
            print(f"\n⚠️  Escalated at step {step_num}: {action.message}")
            return DiscoveryRun(
                run_id=run_id,
                goal=goal,
                success=False,
                steps=transcript_steps,
                final_url=page.url,
                final_title=result.page_title_after,
                stop_reason=f"escalate: {action.message}",
                extracted_values=extracted_values,
                evidence_dir=str(evidence_path),
            )

    # Max steps exceeded
    print(f"\n⚠️  Max steps ({max_steps}) reached without completing goal")
    return DiscoveryRun(
        run_id=run_id,
        goal=goal,
        success=False,
        steps=transcript_steps,
        final_url=page.url,
        final_title="",
        stop_reason=f"max_steps_exceeded: {max_steps}",
        extracted_values=extracted_values,
        evidence_dir=str(evidence_path),
    )


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def save_transcript(run: DiscoveryRun, path: str | Path) -> None:
    """Save the raw discovery transcript as JSON."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "run_id": run.run_id,
        "goal": run.goal,
        "success": run.success,
        "stop_reason": run.stop_reason,
        "final_url": run.final_url,
        "final_title": run.final_title,
        "extracted_values": run.extracted_values,
        "evidence_dir": run.evidence_dir,
        "steps": [
            {
                "step_num": s.step_num,
                "timestamp": s.timestamp,
                "url": s.url,
                "page_title": s.page_title,
                "accessibility_tree_summary": s.accessibility_tree_summary,
                "action": s.action,
                "llm_reasoning": s.llm_reasoning,
                "action_result": s.action_result,
                "screenshot_path": s.screenshot_path,
            }
            for s in run.steps
        ],
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"\nTranscript saved: {path}")


def _serialize_action(action: AgentAction) -> dict:
    return {
        "kind": action.kind.value,
        "target_description": action.target_description,
        "value": redact(action.value or ""),
        "reasoning": redact(action.reasoning),
        "message": action.message,
    }


def _serialize_result(result: ActionResult) -> dict:
    return {
        "success": result.success,
        "description": redact(result.description),
        "extracted_value": redact(result.extracted_value or "") if result.extracted_value else None,
        "error": result.error,
        "page_url_after": result.page_url_after,
        "page_title_after": result.page_title_after,
    }
