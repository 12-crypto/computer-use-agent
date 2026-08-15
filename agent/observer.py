"""
agent/observer.py
=================
Observes the current page state via Playwright's accessibility tree and screenshots.

The accessibility tree (ARIA snapshot) is the primary input to the LLM — it gives
structured, semantic information about what's on screen without the noise of raw HTML.
Screenshots supplement for evidence logging.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from playwright.sync_api import Page


def get_accessibility_snapshot(page: Page, max_chars: int = 8000) -> str:
    """
    Returns a condensed text representation of the page's ARIA accessibility tree.

    This is what the LLM sees — not raw HTML, not a screenshot description.
    Playwright's snapshot gives structured role/name/state info.

    Args:
        page: Active Playwright Page object.
        max_chars: Truncation limit to stay within LLM context windows.

    Returns:
        Multi-line string with role, name, and state of each ARIA node.
    """
    try:
        snapshot = page.accessibility.snapshot(interesting_only=True)
    except Exception as e:
        return f"[ACCESSIBILITY SNAPSHOT FAILED: {e}]"

    if not snapshot:
        return "[EMPTY ACCESSIBILITY TREE]"

    lines: list[str] = []
    _flatten_node(snapshot, lines, depth=0)
    raw = "\n".join(lines)

    # Truncate if needed, adding a clear marker
    if len(raw) > max_chars:
        raw = raw[:max_chars] + f"\n... [TRUNCATED — {len(lines)} nodes total]"

    return raw


def _flatten_node(node: dict, lines: list[str], depth: int) -> None:
    """Recursively flatten an accessibility tree node into human-readable lines."""
    indent = "  " * depth
    role = node.get("role", "unknown")
    name = node.get("name", "")
    # Include the most useful state flags
    states = []
    if node.get("disabled"):
        states.append("disabled")
    if node.get("checked") is True:
        states.append("checked")
    if node.get("checked") == "mixed":
        states.append("mixed")
    if node.get("expanded") is True:
        states.append("expanded")
    if node.get("selected"):
        states.append("selected")
    if node.get("required"):
        states.append("required")
    if node.get("focused"):
        states.append("focused")

    value = node.get("value", "")
    # Avoid duplicating name and value
    value_str = f' value="{value}"' if value and value != name else ""
    state_str = f" [{', '.join(states)}]" if states else ""
    name_str = f' "{name}"' if name else ""
    description = node.get("description", "")
    desc_str = f' ({description})' if description else ""

    lines.append(f"{indent}{role}{name_str}{value_str}{state_str}{desc_str}")

    for child in node.get("children", []):
        _flatten_node(child, lines, depth + 1)


def get_page_text_summary(page: Page, max_chars: int = 3000) -> str:
    """
    Extract visible text from the page body as a fallback summary.
    Used when the accessibility tree is sparse (e.g. server-rendered legacy apps).
    """
    try:
        text = page.inner_text("body")
        # Normalize whitespace
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = re.sub(r" {2,}", " ", text)
        if len(text) > max_chars:
            text = text[:max_chars] + "\n... [TRUNCATED]"
        return text
    except Exception as e:
        return f"[PAGE TEXT FAILED: {e}]"


def get_screenshot(page: Page, path: str | Path, full_page: bool = False) -> str:
    """
    Capture a screenshot and save it to disk.

    Returns the absolute path string (for inclusion in logs/evidence).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(path), full_page=full_page)
    return str(path.resolve())


def get_current_url(page: Page) -> str:
    """Return the current page URL."""
    return page.url


def get_page_title(page: Page) -> str:
    """Return the current page title."""
    try:
        return page.title()
    except Exception:
        return "[TITLE UNAVAILABLE]"


def get_page_state(page: Page) -> dict:
    """
    Composite page state snapshot used as the LLM's observation at each loop step.

    Returns a dict with all observation channels:
    - url: current URL
    - title: page title
    - accessibility_tree: ARIA snapshot
    - page_text_summary: fallback plain text (first 1000 chars)
    """
    return {
        "url": get_current_url(page),
        "title": get_page_title(page),
        "accessibility_tree": get_accessibility_snapshot(page),
        "page_text_summary": get_page_text_summary(page, max_chars=1000),
    }
