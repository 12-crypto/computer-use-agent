"""
replay/error_classifier.py
==========================
Scans the current page for declared error signals and classifies them into
the three-way ReplayResult union: BusinessOutcome, recoverable (None return
to let the executor retry), or Failure.

Called by the executor:
  1. After each step action (to catch inline error banners).
  2. After a checkpoint fails (to distinguish business error from crash).

The error_handlers list comes from the artifact — it is the explicit contract
of what can go wrong and how to respond. The classifier never guesses;
it only recognizes declared signals.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from playwright.sync_api import Page

from artifact.schema import (
    Artifact,
    BusinessOutcome,
    ErrorHandler,
    ErrorResponseClass,
    Failure,
    ReplayResult,
)

logger = logging.getLogger(__name__)


def classify_error(
    page: Page,
    artifact: Artifact,
    current_step_id: str,
    evidence_ref: str = "",
) -> Optional[ReplayResult]:
    """
    Scan the page for any declared error signal from the artifact's error_handlers.

    Returns:
        - BusinessOutcome if a business-outcome signal matches.
        - Failure if a hard-failure signal matches.
        - None if a recoverable signal matches (caller should attempt recovery).
        - None if no signal matches (page state is clean).
    """
    page_text = _get_page_text(page)
    page_url = page.url
    page_title = _get_page_title(page)

    for handler in artifact.error_handlers:
        matched = _check_signal(handler, page_text, page_url, page_title)
        if not matched:
            continue

        signal_text = _extract_signal_text(handler, page_text, page_url, page_title)
        logger.info(
            f"Error signal detected: [{handler.response_class.value}] "
            f"pattern='{handler.signal_pattern}' signal='{signal_text[:100]}'"
        )

        if handler.response_class == ErrorResponseClass.BUSINESS_OUTCOME:
            return BusinessOutcome(
                kind=handler.kind_label,
                detail=signal_text[:500],
            )

        elif handler.response_class == ErrorResponseClass.HARD_FAILURE:
            return Failure(
                step=current_step_id,
                expected="No error signal",
                observed=f"[{handler.kind_label}] {signal_text[:200]}",
                evidence_ref=evidence_ref,
            )

        elif handler.response_class == ErrorResponseClass.RECOVERABLE:
            # Return None to signal "recoverable" — caller handles recovery
            logger.info(f"Recoverable error: '{handler.kind_label}' — will attempt recovery")
            return None  # Caller checks this specifically for recoverable handling

    return None  # No signal found — page is clean


def attempt_recovery(
    page: Page,
    handler: ErrorHandler,
    evidence_dir: str,
) -> bool:
    """
    Attempt the recovery action defined in an ErrorHandler.

    Returns True if recovery succeeded (recovery checkpoint passed), False otherwise.
    """
    if not handler.recovery_action:
        logger.info("No recovery action defined — skipping recovery attempt")
        return False

    action = handler.recovery_action
    logger.info(f"Attempting recovery: {action.description}")

    try:
        if action.action_type.value == "navigate" and action.value:
            page.goto(action.value, timeout=10000)
            # Check recovery checkpoint
            from replay.checkpoint_evaluator import evaluate_checkpoint
            passed, detail = evaluate_checkpoint(page, action.checkpoint)
            if passed:
                logger.info(f"Recovery succeeded: {detail}")
                return True
            else:
                logger.warning(f"Recovery checkpoint failed: {detail}")
                return False
    except Exception as e:
        logger.warning(f"Recovery action failed: {e}")
        return False

    return False


def find_matching_handler(
    page: Page,
    artifact: Artifact,
) -> Optional[ErrorHandler]:
    """
    Return the first matching error handler, or None if no signal is found.
    Used by the executor to handle recovery separately from classification.
    """
    page_text = _get_page_text(page)
    page_url = page.url
    page_title = _get_page_title(page)

    for handler in artifact.error_handlers:
        if _check_signal(handler, page_text, page_url, page_title):
            return handler
    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _check_signal(
    handler: ErrorHandler,
    page_text: str,
    page_url: str,
    page_title: str,
) -> bool:
    """Check if this handler's signal pattern matches the current page state."""
    pattern = handler.signal_pattern
    location = handler.signal_location

    target = {
        "page_text": page_text,
        "page_url": page_url,
        "dialog_text": page_text,  # Dialog text treated as page text for simplicity
        "page_title": page_title,
    }.get(location, page_text)

    try:
        return bool(re.search(pattern, target, re.IGNORECASE))
    except re.error:
        # Literal match fallback if pattern is invalid regex
        return pattern.lower() in target.lower()


def _extract_signal_text(
    handler: ErrorHandler,
    page_text: str,
    page_url: str,
    page_title: str,
) -> str:
    """Extract the actual text that matched the signal pattern."""
    location = handler.signal_location
    source = {
        "page_text": page_text,
        "page_url": page_url,
        "dialog_text": page_text,
        "page_title": page_title,
    }.get(location, page_text)

    try:
        match = re.search(handler.signal_pattern, source, re.IGNORECASE)
        if match:
            # Return a window of context around the match
            start = max(0, match.start() - 50)
            end = min(len(source), match.end() + 100)
            return source[start:end].strip()
    except re.error:
        pass
    return source[:200]


def _get_page_text(page: Page) -> str:
    try:
        text = page.evaluate("document.body ? document.body.innerText : ''")
        if text:
            return text
        return page.inner_text("body") or ""
    except Exception:
        return ""


def _get_page_title(page: Page) -> str:
    try:
        return page.title() or ""
    except Exception:
        return ""
