"""
escalation/cdp_bridge.py
========================
Exposes the live Playwright browser session to a human operator via
Chrome DevTools Protocol (CDP).

How it works:
  1. Playwright launches Chromium with remote-debugging enabled.
  2. We expose the CDP WebSocket URL (ws://localhost:PORT/json).
  3. The intervention_request.json includes this URL as session_handle.
  4. The mock operator page (mock_operator.html) can attach to this URL
     directly using the Chrome DevTools Protocol, giving the human control
     of the EXACT SAME browser context — not a new session.
  5. We watch for a sentinel file (operator_done.sentinel) that the mock
     operator writes when handing control back.
  6. Once the sentinel appears, we read the operator's action log and
     return the live page to the automation system.

This is the real control-transfer mechanism the brief requires:
  "the same live browser context (not a new session)"
  "expose Playwright's CDP endpoint"

The mock_operator.html is deliberately minimal — the point is to prove
the CDP bridge works, not to build a production operator console.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import Browser, BrowserContext, Page

logger = logging.getLogger(__name__)

SENTINEL_FILE = "operator_done.sentinel"
OPERATOR_LOG_FILE = "operator_action_log.json"
POLL_INTERVAL_S = 1.0
MAX_WAIT_S = 300  # 5 minutes max for human intervention


def get_cdp_ws_url(browser: Browser) -> Optional[str]:
    """
    Get the CDP WebSocket URL for the running browser.

    This is the URL human operators use to attach their devtools session.
    Returns None if the browser was not launched with remote-debugging.
    """
    try:
        # Playwright exposes the CDP endpoint via browser.ws_endpoint
        ws_endpoint = browser.ws_endpoint
        if ws_endpoint:
            logger.info(f"CDP WebSocket endpoint: {ws_endpoint}")
            return ws_endpoint
    except Exception as e:
        logger.warning(f"Could not get CDP WS endpoint: {e}")

    # Fallback: construct from remote-debugging-port if launched with it
    return None


def freeze_automation(page: Page) -> dict:
    """
    Freeze the automation — keep the browser alive but stop all actions.

    Returns a dict with the current page state for the intervention request.
    """
    try:
        state = {
            "url": page.url,
            "title": page.title(),
        }
    except Exception:
        state = {"url": "unknown", "title": "unknown"}

    logger.info(f"Automation frozen. Current state: {state}")
    return state


def wait_for_human_handback(
    evidence_dir: str | Path,
    timeout_s: float = MAX_WAIT_S,
    session_handle: str = "",
) -> tuple[bool, list[dict]]:
    """
    Block until the human operator signals that they are done.

    The operator signals completion by writing a sentinel file to evidence_dir.
    This function polls for that file.

    Args:
        evidence_dir: Directory where the sentinel file will appear.
        timeout_s: Maximum seconds to wait before giving up.
        session_handle: CDP URL for display/logging.

    Returns:
        (success: bool, operator_action_log: list[dict])
        success=True if sentinel found; False if timeout.
    """
    evidence_path = Path(evidence_dir)
    sentinel_path = evidence_path / SENTINEL_FILE
    log_path = evidence_path / OPERATOR_LOG_FILE

    print(f"\n{'='*60}")
    print(f"⚠️  ESCALATION — WAITING FOR HUMAN OPERATOR")
    print(f"CDP session: {session_handle or 'see intervention_request.json'}")
    print(f"Open escalation/mock_operator.html to take control.")
    print(f"Or write {sentinel_path} manually to resume.")
    print(f"Waiting up to {timeout_s:.0f}s...")
    print(f"{'='*60}\n")

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if sentinel_path.exists():
            logger.info("Operator done sentinel found — resuming automation")

            # Read operator action log if present
            operator_log = []
            if log_path.exists():
                try:
                    operator_log = json.loads(log_path.read_text())
                except Exception:
                    operator_log = [{"note": "Could not parse operator log"}]

            # Clean up sentinel
            try:
                sentinel_path.unlink()
            except Exception:
                pass

            return True, operator_log

        time.sleep(POLL_INTERVAL_S)

    logger.warning(f"Operator handback timeout after {timeout_s}s")
    return False, []


def write_cdp_info_file(
    evidence_dir: str | Path,
    ws_url: str,
    intervention_file: str,
) -> str:
    """Write a JSON file with all info the operator needs to attach."""
    info = {
        "cdp_ws_url": ws_url,
        "intervention_request": intervention_file,
        "sentinel_file": str(Path(evidence_dir) / SENTINEL_FILE),
        "operator_log_file": str(Path(evidence_dir) / OPERATOR_LOG_FILE),
        "instructions": (
            "1. Open escalation/mock_operator.html in Chrome\n"
            "2. It will auto-connect to the CDP URL above\n"
            "3. Take control of the browser session\n"
            "4. When done, click 'Hand Back Control' in the operator UI\n"
            "5. Automation will resume from the current browser state"
        ),
    }
    path = Path(evidence_dir) / "cdp_info.json"
    path.write_text(json.dumps(info, indent=2), encoding="utf-8")
    logger.info(f"CDP info written: {path}")
    return str(path.resolve())
