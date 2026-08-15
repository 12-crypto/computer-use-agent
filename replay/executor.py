"""
replay/executor.py
==================
Deterministic replay executor — zero LLM calls.

For each step in the artifact:
  1. Validate inputs against the artifact's input_schema.
  2. Check the allowlist (domain + action type must be permitted).
  3. Gate on risk level (IRREVERSIBLE steps require explicit approval).
  4. Resolve the locator (primary → fallbacks).
  5. Perform the action via Playwright.
  6. Scan for error signals (error_handlers).
  7. Evaluate the step's checkpoint.
  8. Advance only if the checkpoint passes; otherwise classify and stop.

On success, evaluate the artifact's top-level success_condition.
Extract all output_schema fields from the final page.

All steps are logged to an evidence directory with screenshots.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Optional

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from artifact.schema import (
    ActionType,
    Artifact,
    BusinessOutcome,
    Failure,
    InputParam,
    ParamType,
    ReplayResult,
    RiskLevel,
    Success,
)
from guardrails.allowlist import AllowlistChecker
from guardrails.redactor import redact
from guardrails.risk_classifier import RiskClassifier
from replay.checkpoint_evaluator import evaluate_checkpoint
from replay.error_classifier import attempt_recovery, classify_error, find_matching_handler
from replay.locator_resolver import resolve_locator

logger = logging.getLogger(__name__)


def replay(
    artifact: Artifact,
    inputs: dict[str, Any],
    evidence_dir: str | Path,
    human_approved: bool = False,
    allow_unattended_irreversible: bool = False,
    page: Optional[Page] = None,
    playwright_context=None,
) -> ReplayResult:
    """
    Execute a capability artifact deterministically against a live browser.

    Args:
        artifact: The validated Artifact to execute.
        inputs: Runtime input values (must satisfy artifact.input_schema).
        evidence_dir: Directory to save step logs and screenshots.
        human_approved: If True, IRREVERSIBLE steps are allowed to proceed.
        allow_unattended_irreversible: Override for test/demo runs only.
        page: If provided, use this existing Page. Otherwise create one.
        playwright_context: If page is None, use this context to create a page.

    Returns:
        ReplayResult: Success, BusinessOutcome, or Failure.
    """
    evidence_path = Path(evidence_dir)
    evidence_path.mkdir(parents=True, exist_ok=True)
    screenshots_dir = evidence_path / "screenshots"
    screenshots_dir.mkdir(exist_ok=True)

    log_entries: list[dict] = []
    allowlist = AllowlistChecker()
    risk_classifier = RiskClassifier()

    # --- Validate inputs ---
    validation_error = _validate_inputs(artifact, inputs)
    if validation_error:
        result = Failure(
            step="input_validation",
            expected="Valid inputs matching artifact.input_schema",
            observed=validation_error,
            evidence_ref=str(evidence_path),
        )
        _save_log(log_entries, evidence_path, result)
        return result

    own_page = False
    if page is None:
        if playwright_context is None:
            raise ValueError("Either page or playwright_context must be provided")
        page = playwright_context.new_page()
        own_page = True

    print(f"\n{'='*60}")
    print(f"Replay: {artifact.capability_id} v{artifact.version}")
    print(f"Evidence: {evidence_path.resolve()}")
    print(f"{'='*60}")

    result: ReplayResult = Failure(
        step="unknown",
        expected="Replay to complete",
        observed="Replay did not finish",
        evidence_ref=str(evidence_path),
    )

    try:
        result = _execute_steps(
            page=page,
            artifact=artifact,
            inputs=inputs,
            evidence_path=evidence_path,
            screenshots_dir=screenshots_dir,
            log_entries=log_entries,
            allowlist=allowlist,
            risk_classifier=risk_classifier,
            human_approved=human_approved,
            allow_unattended_irreversible=allow_unattended_irreversible,
        )
    except Exception as e:
        logger.exception(f"Unexpected replay error: {e}")
        screenshot = _take_screenshot(page, screenshots_dir / "crash.png")
        result = Failure(
            step="unexpected_exception",
            expected="Replay to complete without exceptions",
            observed=str(e),
            evidence_ref=screenshot,
        )
    finally:
        if own_page:
            page.close()
        _save_log(log_entries, evidence_path, result)

    return result


# ---------------------------------------------------------------------------
# Core execution loop
# ---------------------------------------------------------------------------


def _execute_steps(
    page: Page,
    artifact: Artifact,
    inputs: dict[str, Any],
    evidence_path: Path,
    screenshots_dir: Path,
    log_entries: list[dict],
    allowlist: AllowlistChecker,
    risk_classifier: RiskClassifier,
    human_approved: bool,
    allow_unattended_irreversible: bool,
) -> ReplayResult:

    for step_index, step in enumerate(artifact.steps):
        step_num = step_index + 1
        print(f"\n  Step {step_num}/{len(artifact.steps)}: [{step.action_type.value}] {step.description}")

        step_log: dict[str, Any] = {
            "step_num": step_num,
            "step_id": step.step_id,
            "action_type": step.action_type.value,
            "description": step.description,
            "risk_level": step.risk_level.value,
        }

        # --- Allowlist check ---
        current_url = page.url
        # For navigate actions, check the target URL; for others, check current page URL
        target_url = None
        if step.action_type == ActionType.NAVIGATE and step.value:
            target_url = _substitute(step.value, inputs)

        block_result = allowlist.check(
            url=current_url,
            action_type=step.action_type.value,
            target_url=target_url,
        )
        if block_result.blocked:
            msg = f"Allowlist blocked: {block_result.reason}"
            print(f"    ⛔ {msg}")
            step_log["outcome"] = "blocked_allowlist"
            step_log["detail"] = msg
            log_entries.append(step_log)
            screenshot = _take_screenshot(page, screenshots_dir / f"step_{step_num:03d}_blocked.png")
            return Failure(
                step=step.step_id,
                expected=f"Action '{step.action_type.value}' permitted by allowlist",
                observed=msg,
                evidence_ref=screenshot,
            )

        # --- Risk gate ---
        gate_result = risk_classifier.gate(
            step=step,
            human_approved=human_approved,
            allow_unattended_irreversible=allow_unattended_irreversible,
        )
        if gate_result.blocked:
            msg = f"Risk gate blocked: {gate_result.reason}"
            print(f"    ⛔ {msg}")
            step_log["outcome"] = "blocked_risk"
            step_log["detail"] = msg
            log_entries.append(step_log)
            screenshot = _take_screenshot(page, screenshots_dir / f"step_{step_num:03d}_risk.png")
            return Failure(
                step=step.step_id,
                expected="IRREVERSIBLE step to have human approval",
                observed=msg,
                evidence_ref=screenshot,
            )

        # --- Execute action ---
        try:
            _perform_action(page, step, inputs)
            step_log["action_executed"] = True
        except Exception as e:
            print(f"    ❌ Action failed: {e}")
            step_log["action_executed"] = False
            step_log["action_error"] = str(e)

            # Check for error signals before giving up
            error_result = classify_error(
                page=page,
                artifact=artifact,
                current_step_id=step.step_id,
                evidence_ref=_take_screenshot(page, screenshots_dir / f"step_{step_num:03d}_error.png"),
            )
            if error_result is not None:
                log_entries.append(step_log)
                return error_result

            screenshot = _take_screenshot(page, screenshots_dir / f"step_{step_num:03d}_fail.png")
            log_entries.append(step_log)
            return Failure(
                step=step.step_id,
                expected=f"Action {step.action_type.value} to succeed",
                observed=str(e),
                evidence_ref=screenshot,
            )

        # Take screenshot after action
        screenshot = _take_screenshot(page, screenshots_dir / f"step_{step_num:03d}.png")
        step_log["screenshot"] = screenshot

        # --- Scan for error signals ---
        error_result = classify_error(
            page=page,
            artifact=artifact,
            current_step_id=step.step_id,
            evidence_ref=screenshot,
        )
        # Handle recoverable errors
        handler = find_matching_handler(page, artifact)
        if handler is not None and error_result is None:
            # Recoverable: attempt recovery
            recovered = attempt_recovery(page, handler, str(evidence_path))
            if not recovered:
                step_log["outcome"] = "recovery_failed"
                log_entries.append(step_log)
                return Failure(
                    step=step.step_id,
                    expected="Recovery to succeed",
                    observed=f"Recoverable error: {handler.kind_label}",
                    evidence_ref=screenshot,
                )
        elif error_result is not None:
            step_log["outcome"] = f"error_signal:{type(error_result).__name__}"
            log_entries.append(step_log)
            return error_result

        # --- Evaluate checkpoint ---
        checkpoint_passed, checkpoint_detail = evaluate_checkpoint(
            page=page,
            checkpoint=step.checkpoint,
            input_values=inputs,
        )
        step_log["checkpoint_passed"] = checkpoint_passed
        step_log["checkpoint_detail"] = checkpoint_detail

        if checkpoint_passed:
            print(f"    ✅ Checkpoint: {checkpoint_detail}")
            step_log["outcome"] = "success"
        else:
            print(f"    ❌ Checkpoint FAILED: {checkpoint_detail}")

            # One more error signal scan after checkpoint failure
            error_result = classify_error(
                page=page,
                artifact=artifact,
                current_step_id=step.step_id,
                evidence_ref=screenshot,
            )
            if error_result is not None:
                log_entries.append(step_log)
                return error_result

            step_log["outcome"] = "checkpoint_failed"
            log_entries.append(step_log)
            return Failure(
                step=step.step_id,
                expected=f"Checkpoint: {step.checkpoint.description}",
                observed=checkpoint_detail,
                evidence_ref=screenshot,
            )

        log_entries.append(step_log)

    # --- All steps complete — evaluate success condition ---
    print(f"\n  Evaluating success condition...")
    success_passed, success_detail = evaluate_checkpoint(
        page=page,
        checkpoint=artifact.success_condition,
        input_values=inputs,
    )

    final_screenshot = _take_screenshot(page, screenshots_dir / "final.png")

    if not success_passed:
        print(f"  ❌ Success condition failed: {success_detail}")
        return Failure(
            step="success_condition",
            expected=artifact.success_condition.description,
            observed=success_detail,
            evidence_ref=final_screenshot,
        )

    print(f"  ✅ Success condition: {success_detail}")

    # --- Extract output schema fields ---
    outputs = _extract_outputs(page, artifact, inputs)
    outputs["_final_screenshot"] = final_screenshot
    outputs["_final_url"] = page.url

    print(f"\n✅ Replay SUCCESS — {artifact.capability_id}")
    return Success(outputs=outputs)


# ---------------------------------------------------------------------------
# Action execution
# ---------------------------------------------------------------------------


def _perform_action(page: Page, step, inputs: dict[str, Any]) -> None:
    """Execute a single step action via Playwright."""
    action_type = step.action_type
    value = _substitute(step.value or "", inputs)
    timeout_ms = 15000

    if action_type == ActionType.NAVIGATE:
        url = _substitute(value, inputs)
        page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
        # Wait for page to settle so checkpoint text checks reliably find content
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass  # networkidle may not fire; domcontentloaded is sufficient
        try:
            page.wait_for_selector("body", timeout=5000)
        except Exception:
            pass

    elif action_type == ActionType.CLICK:
        locator = resolve_locator(page, step.locator, inputs)
        if locator is None:
            raise RuntimeError(f"Could not resolve locator for click: {step.locator.description if step.locator else 'no locator'}")
        locator.click(timeout=timeout_ms)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:
            pass  # Page may not fully reload on a click
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass

    elif action_type == ActionType.TYPE:
        locator = resolve_locator(page, step.locator, inputs)
        if locator is None:
            raise RuntimeError(f"Could not resolve locator for type: {step.locator.description if step.locator else 'no locator'}")
        try:
            locator.clear(timeout=3000)
        except Exception:
            pass
        locator.fill(value, timeout=timeout_ms)

    elif action_type == ActionType.SELECT:
        locator = resolve_locator(page, step.locator, inputs)
        if locator is None:
            raise RuntimeError(f"Could not resolve locator for select: {step.locator.description if step.locator else 'no locator'}")
        try:
            locator.select_option(value=value, timeout=timeout_ms)
        except Exception:
            locator.select_option(label=value, timeout=timeout_ms)

    elif action_type == ActionType.CLEAR:
        locator = resolve_locator(page, step.locator, inputs)
        if locator is None:
            raise RuntimeError(f"Could not resolve locator for clear: {step.locator.description if step.locator else 'no locator'}")
        locator.clear(timeout=timeout_ms)

    elif action_type == ActionType.PRESS:
        if step.locator:
            locator = resolve_locator(page, step.locator, inputs)
            if locator:
                locator.press(value, timeout=timeout_ms)
                return
        page.keyboard.press(value)

    elif action_type == ActionType.WAIT:
        wait_ms = int(value) if value.isdigit() else 2000
        time.sleep(min(wait_ms, 10000) / 1000.0)

    elif action_type == ActionType.ASSERT:
        # Assert is a no-op action — just evaluates checkpoint
        pass

    elif action_type == ActionType.EXTRACT:
        # Extract is handled in _extract_outputs at the end
        pass

    else:
        raise RuntimeError(f"Unsupported action type: {action_type}")


# ---------------------------------------------------------------------------
# Output extraction
# ---------------------------------------------------------------------------


def _extract_outputs(page: Page, artifact: Artifact, inputs: dict[str, Any]) -> dict[str, Any]:
    """Extract all output_schema fields from the current page."""
    outputs: dict[str, Any] = {}
    for spec in artifact.output_schema:
        try:
            locator = resolve_locator(page, spec.locator, inputs)
            if locator is None:
                outputs[spec.name] = None
                continue

            attr = spec.attribute
            if attr == "text_content" or attr == "inner_text":
                raw = locator.text_content(timeout=5000) or ""
            elif attr == "value":
                raw = locator.input_value(timeout=5000) or ""
            else:
                raw = locator.get_attribute(attr) or ""

            # Apply extraction pattern if defined
            if spec.extract_pattern and raw:
                match = re.search(spec.extract_pattern, raw)
                raw = match.group(1) if match and match.lastindex else raw

            outputs[spec.name] = raw.strip()
        except Exception as e:
            outputs[spec.name] = f"[extraction_failed: {e}]"

    return outputs


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _validate_inputs(artifact: Artifact, inputs: dict[str, Any]) -> Optional[str]:
    """Validate runtime inputs against the artifact's input_schema. Returns error string or None."""
    errors = []
    for param in artifact.input_schema:
        if param.required and param.name not in inputs:
            errors.append(f"Required input '{param.name}' is missing")
            continue

        value = inputs.get(param.name)
        if value is None:
            continue

        str_value = str(value)

        if param.validation_pattern:
            if not re.fullmatch(param.validation_pattern, str_value):
                errors.append(
                    f"Input '{param.name}' value '{str_value}' "
                    f"does not match pattern '{param.validation_pattern}'"
                )

        if param.min_value is not None:
            try:
                if float(value) < param.min_value:
                    errors.append(f"Input '{param.name}' is below minimum {param.min_value}")
            except (TypeError, ValueError):
                pass

        if param.max_value is not None:
            try:
                if float(value) > param.max_value:
                    errors.append(f"Input '{param.name}' exceeds maximum {param.max_value}")
            except (TypeError, ValueError):
                pass

    return "; ".join(errors) if errors else None


def _substitute(text: str, values: dict[str, Any]) -> str:
    """Replace {{param}} placeholders with runtime values."""
    if not text or not values:
        return text

    def replace(m: re.Match) -> str:
        key = m.group(1)
        return str(values.get(key, m.group(0)))

    return re.sub(r"\{\{([a-z][a-z0-9_]*)\}\}", replace, text)


def _take_screenshot(page: Page, path: Path) -> str:
    try:
        page.screenshot(path=str(path))
        return str(path.resolve())
    except Exception as e:
        logger.warning(f"Screenshot failed: {e}")
        return str(path)


def _save_log(log_entries: list[dict], evidence_path: Path, result: ReplayResult) -> None:
    """Save the step-by-step execution log to evidence."""
    result_dict: dict[str, Any]
    if isinstance(result, Success):
        result_type = "Success"
        result_dict = {"type": result_type, "outputs": redact(str(result.outputs))}
    elif isinstance(result, BusinessOutcome):
        result_type = "BusinessOutcome"
        result_dict = {"type": result_type, "kind": result.kind, "detail": result.detail}
    elif isinstance(result, Failure):
        result_type = "Failure"
        result_dict = {
            "type": result_type,
            "step": result.step,
            "expected": result.expected,
            "observed": result.observed,
            "evidence_ref": result.evidence_ref,
        }
    else:
        result_type = "Unknown"
        result_dict = {"type": result_type}

    log_data = {
        "result_type": result_type,
        "result": result_dict,
        "steps": log_entries,
    }

    log_path = evidence_path / "replay_log.json"
    log_path.write_text(json.dumps(log_data, indent=2), encoding="utf-8")
    print(f"\nReplay log saved: {log_path}")
