"""
agent/actor.py
==============
Executes AgentActions via Playwright.

Locator resolution follows the accessibility-first principle:
  1. Use get_by_role / get_by_label / get_by_text from the AgentAction's locator_hint
  2. Fall back to target_description as a text search
  3. CSS selector as last resort (only for extract)

This is separate from the replay engine's locator resolver — the actor works with
the LLM's free-form hints; the replay engine works with the artifact's typed
fallback chain. The separation keeps discovery flexible and replay strict.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from artifact.schema import AgentAction, AgentActionKind, LocatorStrategyKind


@dataclass
class ActionResult:
    """Result of executing a single AgentAction."""
    success: bool
    description: str
    extracted_value: Optional[str] = None
    error: Optional[str] = None
    page_url_after: str = ""
    page_title_after: str = ""
    extra: dict = field(default_factory=dict)


def execute_action(page: Page, action: AgentAction, timeout_ms: int = 10000) -> ActionResult:
    """
    Execute an AgentAction on the given Playwright page.

    Returns an ActionResult describing what happened.
    Never raises — all errors are captured in ActionResult.error.
    """
    kind = action.kind

    try:
        if kind == AgentActionKind.NAVIGATE:
            return _navigate(page, action, timeout_ms)
        elif kind == AgentActionKind.CLICK:
            return _click(page, action, timeout_ms)
        elif kind == AgentActionKind.TYPE:
            return _type(page, action, timeout_ms)
        elif kind == AgentActionKind.SELECT:
            return _select(page, action, timeout_ms)
        elif kind == AgentActionKind.WAIT:
            return _wait(page, action)
        elif kind == AgentActionKind.EXTRACT:
            return _extract(page, action, timeout_ms)
        elif kind in {AgentActionKind.DONE, AgentActionKind.ESCALATE}:
            return ActionResult(
                success=True,
                description=f"Terminal action: {kind.value} — {action.message}",
                page_url_after=page.url,
                page_title_after=_safe_title(page),
            )
        else:
            return ActionResult(
                success=False,
                description=f"Unknown action kind: {kind}",
                error=f"Unhandled AgentActionKind: {kind}",
                page_url_after=page.url,
                page_title_after=_safe_title(page),
            )
    except Exception as e:
        return ActionResult(
            success=False,
            description=f"Unexpected error executing {kind.value}",
            error=str(e),
            page_url_after=page.url,
            page_title_after=_safe_title(page),
        )


# ---------------------------------------------------------------------------
# Individual action handlers
# ---------------------------------------------------------------------------


def _navigate(page: Page, action: AgentAction, timeout_ms: int) -> ActionResult:
    url = action.value or ""
    if not url:
        return ActionResult(success=False, description="Navigate: no URL provided", error="Missing URL")

    page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
    return ActionResult(
        success=True,
        description=f"Navigated to {url}",
        page_url_after=page.url,
        page_title_after=_safe_title(page),
    )


def _click(page: Page, action: AgentAction, timeout_ms: int) -> ActionResult:
    locator = _resolve_locator_for_action(page, action, timeout_ms)
    if locator is None:
        return ActionResult(
            success=False,
            description=f"Click: could not resolve locator for '{action.target_description}'",
            error="Locator not found",
            page_url_after=page.url,
            page_title_after=_safe_title(page),
        )

    locator.click(timeout=timeout_ms)
    # Brief wait for page to settle
    page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    return ActionResult(
        success=True,
        description=f"Clicked '{action.target_description}'",
        page_url_after=page.url,
        page_title_after=_safe_title(page),
    )


def _type(page: Page, action: AgentAction, timeout_ms: int) -> ActionResult:
    if not action.value:
        return ActionResult(success=False, description="Type: no value provided", error="Missing value")

    locator = _resolve_locator_for_action(page, action, timeout_ms)
    if locator is None:
        return ActionResult(
            success=False,
            description=f"Type: could not resolve locator for '{action.target_description}'",
            error="Locator not found",
            page_url_after=page.url,
            page_title_after=_safe_title(page),
        )

    # Clear first, then type
    try:
        locator.clear(timeout=timeout_ms)
    except Exception:
        pass  # Not all inputs support clear; proceed to fill

    locator.fill(action.value, timeout=timeout_ms)
    return ActionResult(
        success=True,
        description=f"Typed into '{action.target_description}'",
        page_url_after=page.url,
        page_title_after=_safe_title(page),
    )


def _select(page: Page, action: AgentAction, timeout_ms: int) -> ActionResult:
    if not action.value:
        return ActionResult(success=False, description="Select: no option value provided", error="Missing value")

    locator = _resolve_locator_for_action(page, action, timeout_ms)
    if locator is None:
        # Try locating any select element with the label text
        try:
            label_text = action.target_description or ""
            sel = page.get_by_label(label_text, exact=False)
            sel.wait_for(state="visible", timeout=timeout_ms)
            locator = sel
        except Exception:
            return ActionResult(
                success=False,
                description=f"Select: could not find dropdown '{action.target_description}'",
                error="Locator not found",
                page_url_after=page.url,
                page_title_after=_safe_title(page),
            )

    try:
        # Try selecting by value first, then by label
        locator.select_option(value=action.value, timeout=timeout_ms)
    except Exception:
        try:
            locator.select_option(label=action.value, timeout=timeout_ms)
        except Exception as e:
            return ActionResult(
                success=False,
                description=f"Select: failed to select option '{action.value}'",
                error=str(e),
                page_url_after=page.url,
                page_title_after=_safe_title(page),
            )

    return ActionResult(
        success=True,
        description=f"Selected '{action.value}' in '{action.target_description}'",
        page_url_after=page.url,
        page_title_after=_safe_title(page),
    )


def _wait(page: Page, action: AgentAction) -> ActionResult:
    duration = 2000
    if action.value:
        try:
            duration = min(int(action.value), 10000)
        except ValueError:
            pass

    time.sleep(duration / 1000.0)
    return ActionResult(
        success=True,
        description=f"Waited {duration}ms — {action.target_description}",
        page_url_after=page.url,
        page_title_after=_safe_title(page),
    )


def _extract(page: Page, action: AgentAction, timeout_ms: int) -> ActionResult:
    """Extract text from a page element."""
    locator = _resolve_locator_for_action(page, action, timeout_ms)
    if locator:
        try:
            text = locator.text_content(timeout=timeout_ms) or ""
            return ActionResult(
                success=True,
                description=f"Extracted '{action.target_description}': {text[:100]}",
                extracted_value=text.strip(),
                page_url_after=page.url,
                page_title_after=_safe_title(page),
            )
        except Exception as e:
            pass

    # Fallback: get all body text
    try:
        text = page.inner_text("body")[:500]
        return ActionResult(
            success=True,
            description=f"Extracted page body text for '{action.target_description}'",
            extracted_value=text,
            page_url_after=page.url,
            page_title_after=_safe_title(page),
        )
    except Exception as e:
        return ActionResult(
            success=False,
            description=f"Extract failed for '{action.target_description}'",
            error=str(e),
            page_url_after=page.url,
            page_title_after=_safe_title(page),
        )


# ---------------------------------------------------------------------------
# Locator resolution for discovery (flexible, hint-based)
# ---------------------------------------------------------------------------


def _resolve_locator_for_action(page: Page, action: AgentAction, timeout_ms: int):
    """
    Resolve a Playwright locator from an AgentAction's hint.

    Tries in order:
    1. locator_hint (typed LocatorStrategy from LLM)
    2. target_description as text search
    3. None (caller handles the None case)
    """
    hint = action.locator_hint
    if hint:
        loc = _strategy_to_playwright(page, hint)
        if loc is not None:
            try:
                loc.wait_for(state="visible", timeout=timeout_ms)
                return loc
            except PlaywrightTimeoutError:
                pass  # Fall through to next strategy

    # Try target_description as text
    desc = action.target_description or ""
    if desc:
        try:
            loc = page.get_by_text(desc, exact=True)
            loc.wait_for(state="visible", timeout=min(timeout_ms, 3000))
            return loc
        except PlaywrightTimeoutError:
            pass

        # Partial text
        try:
            loc = page.get_by_text(desc, exact=False)
            loc.wait_for(state="visible", timeout=min(timeout_ms, 3000))
            return loc
        except PlaywrightTimeoutError:
            pass

    return None


def _strategy_to_playwright(page: Page, strategy):
    """Convert a LocatorStrategy model to a Playwright locator."""
    kind = strategy.kind

    if kind == LocatorStrategyKind.ROLE:
        kwargs = {}
        if strategy.name:
            kwargs["name"] = strategy.name
            kwargs["exact"] = strategy.exact
        return page.get_by_role(strategy.role, **kwargs)

    elif kind == LocatorStrategyKind.LABEL:
        return page.get_by_label(strategy.name or "", exact=strategy.exact)

    elif kind == LocatorStrategyKind.TEXT:
        return page.get_by_text(strategy.name or "", exact=strategy.exact)

    elif kind == LocatorStrategyKind.PLACEHOLDER:
        return page.get_by_placeholder(strategy.name or "", exact=strategy.exact)

    elif kind == LocatorStrategyKind.ALT_TEXT:
        return page.get_by_alt_text(strategy.name or "", exact=strategy.exact)

    elif kind == LocatorStrategyKind.TITLE:
        return page.get_by_title(strategy.name or "", exact=strategy.exact)

    elif kind == LocatorStrategyKind.TEST_ID:
        return page.get_by_test_id(strategy.selector or "")

    elif kind in {LocatorStrategyKind.CSS, LocatorStrategyKind.XPATH}:
        return page.locator(strategy.selector or "")

    return None


def _safe_title(page: Page) -> str:
    try:
        return page.title()
    except Exception:
        return ""
