"""
escalation/handoff_manager.py
==============================
Orchestrates the full escalation and handoff lifecycle:

  1. Detect stuck condition (from StuckDetector or hard_failure).
  2. Freeze automation (stop actions, keep browser alive).
  3. Take screenshot.
  4. Write intervention_request.json with session_handle (CDP URL).
  5. Flip control_owner from agent → human.
  6. Expose CDP info for the operator to attach.
  7. Wait for the human to hand back control (sentinel file).
  8. Read operator action log.
  9. Flip control_owner back to agent.
  10. Return the live page to the caller for potential resumption.

Phase 5 acceptance demo entry point: escalation/handoff_demo.py
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Optional

from playwright.sync_api import Browser, Page

from escalation.cdp_bridge import (
    freeze_automation,
    get_cdp_ws_url,
    wait_for_human_handback,
    write_cdp_info_file,
)
from escalation.intervention import (
    ControlOwner,
    InterventionRequest,
    create_intervention_request,
    resolve_intervention,
    save_intervention_request,
)
from escalation.stuck_detector import StuckSignal

logger = logging.getLogger(__name__)


class HandoffManager:
    """
    Manages the escalation/handoff lifecycle for a single automation run.

    Usage:
        manager = HandoffManager(browser, evidence_dir, run_id, goal)
        # When stuck:
        result = manager.trigger_escalation(
            page=page,
            stuck_signal=signal,
            current_step_id="step-005",
            action_history=history,
        )
        if result.resumed:
            # Continue automation with result.page (same live session)
        else:
            # Timeout or abort
    """

    def __init__(
        self,
        browser: Browser,
        evidence_dir: str | Path,
        run_id: str,
        goal: str,
    ):
        self.browser = browser
        self.evidence_path = Path(evidence_dir)
        self.evidence_path.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.goal = goal
        self.current_intervention: Optional[InterventionRequest] = None

    def trigger_escalation(
        self,
        page: Page,
        stuck_signal: StuckSignal,
        current_step_id: str,
        action_history: Optional[list[str]] = None,
        timeout_s: float = 300.0,
    ) -> "EscalationResult":
        """
        Full escalation lifecycle: freeze → write → wait → resume.

        Returns an EscalationResult describing whether the human resolved the issue.
        """
        logger.warning(
            f"ESCALATION TRIGGERED: {stuck_signal.reason.value} — {stuck_signal.detail}"
        )

        # 1. Freeze automation
        page_state = freeze_automation(page)

        # 2. Take screenshot
        screenshot_path = self.evidence_path / "escalation_screenshot.png"
        try:
            page.screenshot(path=str(screenshot_path))
        except Exception as e:
            logger.warning(f"Screenshot failed: {e}")
            screenshot_path = Path("screenshot_unavailable.png")

        # 3. Get CDP session handle
        ws_url = get_cdp_ws_url(self.browser) or "ws://localhost:9222 (check cdp_info.json)"

        # 4. Create intervention request
        self.current_intervention = create_intervention_request(
            run_id=self.run_id,
            goal=self.goal,
            current_step_id=current_step_id,
            stuck_reason=stuck_signal.reason.value,
            stuck_detail=stuck_signal.detail,
            screenshot_path=str(screenshot_path.resolve()),
            session_handle=ws_url,
            final_url=page_state.get("url", ""),
            final_page_title=page_state.get("title", ""),
            action_history_summary=action_history or [],
        )

        # 5. Save intervention request (control_owner=human)
        intervention_file = save_intervention_request(
            self.current_intervention,
            self.evidence_path,
        )
        print(f"\n🚨 Intervention request written: {intervention_file}")
        print(f"   control_owner: {self.current_intervention.control_owner.value}")
        print(f"   Stuck reason:  {stuck_signal.reason.value}")
        print(f"   Step:          {current_step_id}")

        # 6. Write CDP info file for operator
        cdp_info_file = write_cdp_info_file(
            evidence_dir=self.evidence_path,
            ws_url=ws_url,
            intervention_file=intervention_file,
        )
        print(f"   CDP info:      {cdp_info_file}")
        print(f"\nOpen escalation/mock_operator.html to take control.")

        # 7. Wait for human handback
        resumed, operator_log = wait_for_human_handback(
            evidence_dir=self.evidence_path,
            timeout_s=timeout_s,
            session_handle=ws_url,
        )

        # 8. Resolve intervention
        notes = ""
        if operator_log:
            notes = "; ".join(e.get("action", "") for e in operator_log if e.get("action"))

        self.current_intervention = resolve_intervention(
            request=self.current_intervention,
            evidence_dir=self.evidence_path,
            operator_notes=notes,
            operator_action_log=operator_log,
        )

        print(f"\n  control_owner flipped back to: {self.current_intervention.control_owner.value}")
        if operator_log:
            print(f"  Operator actions logged: {len(operator_log)}")

        return EscalationResult(
            resumed=resumed,
            page=page if resumed else None,
            intervention=self.current_intervention,
            operator_log=operator_log,
        )


class EscalationResult:
    """Result of a handoff cycle."""
    def __init__(
        self,
        resumed: bool,
        page: Optional[Page],
        intervention: Optional[InterventionRequest],
        operator_log: list[dict],
    ):
        self.resumed = resumed
        self.page = page          # Live page if resumed; None if timed out
        self.intervention = intervention
        self.operator_log = operator_log
