"""
replay/locator_resolver.py
==========================
Resolves a StepLocator to a Playwright Locator using the primary strategy first,
then each fallback in order.

This is the strict, typed counterpart to agent/actor.py's flexible hint-based
locator resolution. The replay executor uses this — not the actor.

Design:
- Each strategy attempt has its own bounded timeout (StepLocator.timeout_ms).
- If the primary strategy finds nothing, we try fallbacks in sequence.
- If all strategies fail, we return None — the executor decides what to do (error/escalate).
- We log every strategy attempt for evidence traceability.
- FRAME_CHILD strategy is supported for legacy frameset/iframe apps.
"""

from __future__ import annotations

import logging
from typing import Optional

from playwright.sync_api import FrameLocator, Locator, Page, TimeoutError as PlaywrightTimeoutError

from artifact.schema import LocatorStrategy, LocatorStrategyKind, StepLocator

logger = logging.getLogger(__name__)


def resolve_locator(
    page: Page,
    step_locator: StepLocator,
    input_values: Optional[dict] = None,
) -> Optional[Locator]:
    """
    Resolve a StepLocator to a Playwright Locator.

    Tries the primary strategy first, then each fallback in order.

    Args:
        page: Active Playwright Page.
        step_locator: The typed locator spec from the artifact.
        input_values: Template variables to substitute into locator values
                      (e.g. {"from_account_id": "12345"}).

    Returns:
        A resolved Playwright Locator, or None if all strategies fail.
    """
    strategies = [step_locator.primary] + step_locator.fallbacks
    timeout_ms = step_locator.timeout_ms

    for i, strategy in enumerate(strategies):
        strategy_name = f"{'primary' if i == 0 else f'fallback[{i}]'} ({strategy.kind.value})"
        try:
            locator = _strategy_to_locator(page, strategy, input_values)
            if locator is None:
                logger.debug(f"  Locator {strategy_name}: unsupported strategy, skipping")
                continue

            # Check visibility within timeout
            locator.wait_for(state="visible", timeout=timeout_ms)
            logger.debug(f"  Locator {strategy_name}: resolved ✓")
            return locator

        except PlaywrightTimeoutError:
            logger.debug(f"  Locator {strategy_name}: timeout after {timeout_ms}ms")
        except Exception as e:
            logger.debug(f"  Locator {strategy_name}: error — {e}")

    logger.warning(
        f"All locator strategies failed for: {step_locator.description or '[no description]'}"
    )
    return None


def resolve_locator_strict(
    page: Page,
    step_locator: StepLocator,
    input_values: Optional[dict] = None,
) -> Locator:
    """
    Like resolve_locator but raises RuntimeError if nothing is found.
    Use in replay executor where a None result means hard failure.
    """
    result = resolve_locator(page, step_locator, input_values)
    if result is None:
        strategies_desc = _describe_strategies(step_locator)
        raise RuntimeError(
            f"Locator resolution failed. Tried: {strategies_desc}. "
            f"Description: {step_locator.description}"
        )
    return result


# ---------------------------------------------------------------------------
# Strategy → Playwright Locator conversion
# ---------------------------------------------------------------------------


def _strategy_to_locator(
    page: Page,
    strategy: LocatorStrategy,
    input_values: Optional[dict] = None,
) -> Optional[Locator]:
    """Convert a single LocatorStrategy to a Playwright Locator."""
    # Substitute template variables in name/selector/value
    name = _substitute(strategy.name or "", input_values)
    selector = _substitute(strategy.selector or "", input_values)

    kind = strategy.kind

    if kind == LocatorStrategyKind.ROLE:
        kwargs = {}
        if name:
            kwargs["name"] = name
            kwargs["exact"] = strategy.exact
        return page.get_by_role(strategy.role, **kwargs)  # type: ignore[arg-type]

    elif kind == LocatorStrategyKind.LABEL:
        return page.get_by_label(name, exact=strategy.exact)

    elif kind == LocatorStrategyKind.TEXT:
        if strategy.filters:
            return page.get_by_text(name, exact=strategy.exact)
        return page.get_by_text(name, exact=strategy.exact)

    elif kind == LocatorStrategyKind.PLACEHOLDER:
        return page.get_by_placeholder(name, exact=strategy.exact)

    elif kind == LocatorStrategyKind.ALT_TEXT:
        return page.get_by_alt_text(name, exact=strategy.exact)

    elif kind == LocatorStrategyKind.TITLE:
        return page.get_by_title(name, exact=strategy.exact)

    elif kind == LocatorStrategyKind.TEST_ID:
        return page.get_by_test_id(selector)

    elif kind == LocatorStrategyKind.CSS:
        return page.locator(selector)

    elif kind == LocatorStrategyKind.XPATH:
        xpath = selector if selector.startswith("xpath=") else f"xpath={selector}"
        return page.locator(xpath)

    elif kind == LocatorStrategyKind.FRAME_CHILD:
        # For legacy frameset/iframe applications.
        # frame_selector identifies the frame; then resolve the inner element.
        frame_sel = _substitute(strategy.frame_selector or "", input_values)
        frame: FrameLocator = page.frame_locator(frame_sel)
        if name:
            return frame.get_by_role(strategy.role or "button", name=name)  # type: ignore[arg-type]
        if selector:
            return frame.locator(selector)
        return None

    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _substitute(text: str, values: Optional[dict]) -> str:
    """Replace {{param}} placeholders with values from the input dict."""
    if not values or not text:
        return text
    import re
    def replace(m: re.Match) -> str:
        key = m.group(1)
        return str(values.get(key, m.group(0)))
    return re.sub(r"\{\{([a-z][a-z0-9_]*)\}\}", replace, text)


def _describe_strategies(step_locator: StepLocator) -> str:
    strategies = [step_locator.primary] + step_locator.fallbacks
    return ", ".join(f"{s.kind.value}({s.role or s.name or s.selector})" for s in strategies)
