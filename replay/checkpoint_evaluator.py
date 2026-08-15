"""
replay/checkpoint_evaluator.py
===============================
Evaluates CheckpointConditions against the current Playwright page state.

Each checkpoint type maps to a specific Playwright assertion or query.
Returns True/False — the executor decides what failure means.

Supported types:
  TEXT_PRESENT        — page.inner_text("body") contains the text
  TEXT_ABSENT         — text is NOT present in body
  ELEMENT_VISIBLE     — locator resolves and is visible
  ELEMENT_ENABLED     — locator resolves and is not disabled
  URL_MATCHES         — page.url matches regex
  URL_CONTAINS        — page.url contains substring
  ATTRIBUTE_EQUALS    — element's attribute has expected value
  PAGE_TITLE_CONTAINS — page.title() contains substring
  ELEMENT_COUNT_GTE   — at least N elements match the locator
"""

from __future__ import annotations

import logging
import re
import time
from typing import Optional

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from artifact.schema import CheckpointCondition, CheckpointType
from replay.locator_resolver import resolve_locator

logger = logging.getLogger(__name__)


def evaluate_checkpoint(
    page: Page,
    checkpoint: CheckpointCondition,
    input_values: Optional[dict] = None,
) -> tuple[bool, str]:
    """
    Evaluate a checkpoint condition against the current page state.

    Returns:
        (passed: bool, detail: str) — detail is a human-readable explanation
        of what was found, for the evidence log.
    """
    cp_type = checkpoint.type
    timeout_ms = checkpoint.timeout_ms

    try:
        if cp_type == CheckpointType.TEXT_PRESENT:
            return _check_text_present(page, checkpoint.text or "", timeout_ms)

        elif cp_type == CheckpointType.TEXT_ABSENT:
            return _check_text_absent(page, checkpoint.text or "", timeout_ms)

        elif cp_type == CheckpointType.ELEMENT_VISIBLE:
            return _check_element_visible(page, checkpoint, input_values, timeout_ms)

        elif cp_type == CheckpointType.ELEMENT_ENABLED:
            return _check_element_enabled(page, checkpoint, input_values, timeout_ms)

        elif cp_type == CheckpointType.URL_MATCHES:
            return _check_url_matches(page, checkpoint.url_pattern or "", timeout_ms)

        elif cp_type == CheckpointType.URL_CONTAINS:
            return _check_url_contains(page, checkpoint.url_pattern or "", timeout_ms)

        elif cp_type == CheckpointType.ATTRIBUTE_EQUALS:
            return _check_attribute_equals(page, checkpoint, input_values, timeout_ms)

        elif cp_type == CheckpointType.PAGE_TITLE_CONTAINS:
            return _check_title_contains(page, checkpoint.title_substring or "", timeout_ms)

        elif cp_type == CheckpointType.ELEMENT_COUNT_GTE:
            return _check_element_count(page, checkpoint, input_values, timeout_ms)

        else:
            return False, f"Unknown checkpoint type: {cp_type}"

    except Exception as e:
        return False, f"Checkpoint evaluation error: {e}"


# ---------------------------------------------------------------------------
# Individual checkpoint implementations
# ---------------------------------------------------------------------------


def _get_body_text(page: Page) -> str:
    """Helper to extract visible text from the page body reliably."""
    try:
        text = page.evaluate("document.body ? document.body.innerText : ''")
        if text:
            return text
    except Exception:
        pass
    try:
        return page.inner_text("body") or ""
    except Exception:
        return ""


def _check_text_present(page: Page, text: str, timeout_ms: int) -> tuple[bool, str]:
    """Check that text appears anywhere in the page body."""
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        body_text = _get_body_text(page)
        if text.lower() in body_text.lower():
            return True, f"Text found: '{text}'"
        time.sleep(0.3)
    return False, f"Text not found within {timeout_ms}ms: '{text}'"


def _check_text_absent(page: Page, text: str, timeout_ms: int) -> tuple[bool, str]:
    """Check that text does NOT appear in the page body."""
    body_text = _get_body_text(page)
    if text.lower() not in body_text.lower():
        return True, f"Text absent as expected: '{text}'"
    return False, f"Text unexpectedly present: '{text}'"


def _check_element_visible(
    page: Page,
    checkpoint: CheckpointCondition,
    input_values: Optional[dict],
    timeout_ms: int,
) -> tuple[bool, str]:
    if not checkpoint.locator:
        return False, "ELEMENT_VISIBLE checkpoint missing locator"
    locator = resolve_locator(page, checkpoint.locator, input_values)
    if locator is None:
        return False, f"Element not found: {checkpoint.locator.description}"
    try:
        locator.wait_for(state="visible", timeout=timeout_ms)
        return True, f"Element visible: {checkpoint.locator.description}"
    except PlaywrightTimeoutError:
        return False, f"Element not visible within {timeout_ms}ms: {checkpoint.locator.description}"


def _check_element_enabled(
    page: Page,
    checkpoint: CheckpointCondition,
    input_values: Optional[dict],
    timeout_ms: int,
) -> tuple[bool, str]:
    if not checkpoint.locator:
        return False, "ELEMENT_ENABLED checkpoint missing locator"
    locator = resolve_locator(page, checkpoint.locator, input_values)
    if locator is None:
        return False, f"Element not found: {checkpoint.locator.description}"
    try:
        locator.wait_for(state="visible", timeout=timeout_ms)
        is_enabled = locator.is_enabled()
        if is_enabled:
            return True, f"Element enabled: {checkpoint.locator.description}"
        return False, f"Element found but disabled: {checkpoint.locator.description}"
    except PlaywrightTimeoutError:
        return False, f"Element not visible within {timeout_ms}ms"


def _check_url_matches(page: Page, pattern: str, timeout_ms: int) -> tuple[bool, str]:
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        current_url = page.url
        if re.search(pattern, current_url, re.IGNORECASE):
            return True, f"URL matches pattern '{pattern}': {current_url}"
        time.sleep(0.3)
    return False, f"URL does not match '{pattern}' within {timeout_ms}ms. Current: {page.url}"


def _check_url_contains(page: Page, substring: str, timeout_ms: int) -> tuple[bool, str]:
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        current_url = page.url
        if substring.lower() in current_url.lower():
            return True, f"URL contains '{substring}': {current_url}"
        time.sleep(0.3)
    return False, f"URL does not contain '{substring}' within {timeout_ms}ms. Current: {page.url}"


def _check_attribute_equals(
    page: Page,
    checkpoint: CheckpointCondition,
    input_values: Optional[dict],
    timeout_ms: int,
) -> tuple[bool, str]:
    if not checkpoint.locator:
        return False, "ATTRIBUTE_EQUALS checkpoint missing locator"

    # Substitute template variables in expected value
    expected = checkpoint.attribute_value or ""
    if input_values:
        for key, val in input_values.items():
            expected = expected.replace(f"{{{{{key}}}}}", str(val))

    locator = resolve_locator(page, checkpoint.locator, input_values)
    if locator is None:
        return False, f"Element not found: {checkpoint.locator.description}"

    try:
        attr_name = checkpoint.attribute_name or "value"
        if attr_name == "value":
            actual = locator.input_value(timeout=timeout_ms)
        else:
            actual = locator.get_attribute(attr_name) or ""

        if actual == expected:
            return True, f"Attribute '{attr_name}'='{expected}' ✓"
        return False, f"Attribute '{attr_name}' expected='{expected}' actual='{actual}'"
    except Exception as e:
        return False, f"Attribute check failed: {e}"


def _check_title_contains(page: Page, substring: str, timeout_ms: int) -> tuple[bool, str]:
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        try:
            title = page.title()
            if substring.lower() in title.lower():
                return True, f"Title contains '{substring}': '{title}'"
        except Exception:
            pass
        time.sleep(0.3)
    try:
        title = page.title()
    except Exception:
        title = "[unavailable]"
    return False, f"Title does not contain '{substring}'. Actual: '{title}'"


def _check_element_count(
    page: Page,
    checkpoint: CheckpointCondition,
    input_values: Optional[dict],
    timeout_ms: int,
) -> tuple[bool, str]:
    if not checkpoint.locator:
        return False, "ELEMENT_COUNT_GTE checkpoint missing locator"
    min_count = checkpoint.min_count or 1

    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        locator = resolve_locator(page, checkpoint.locator, input_values)
        if locator:
            try:
                count = locator.count()
                if count >= min_count:
                    return True, f"Element count {count} >= {min_count}: {checkpoint.locator.description}"
            except Exception:
                pass
        time.sleep(0.3)
    return False, f"Element count < {min_count} within {timeout_ms}ms: {checkpoint.locator.description}"
