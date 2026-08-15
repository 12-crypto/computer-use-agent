"""
escalation/handoff_demo.py
==========================
Demonstration of Phase 5: Escalation & Handoff.

This script:
1. Navigates to ParaBank and deliberately triggers a stuck state.
2. Fires the escalation machinery (intervention request + CDP info).
3. Waits for a human to create the sentinel file.
4. Logs what the human did and hands control back to the agent.

Run:
  python -m escalation.handoff_demo

To trigger handback:
  touch evidence/escalation_demo/operator_done.sentinel
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).parent.parent))

from escalation.cdp_bridge import write_cdp_info_file
from escalation.handoff_manager import EscalationResult, HandoffManager
from escalation.intervention import create_intervention_request, save_intervention_request
from escalation.stuck_detector import StuckDetector, StuckReason, StuckSignal

EVIDENCE_DIR = Path("evidence/escalation_demo")


def main() -> int:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    print(f"\n{'='*60}")
    print("Phase 5 Escalation & Handoff Demo")
    print(f"Evidence: {EVIDENCE_DIR.resolve()}")
    print(f"{'='*60}\n")

    with sync_playwright() as p:
        # Launch with remote-debugging so CDP endpoint is available
        browser = p.chromium.launch(
            headless=False,
            slow_mo=200,
            args=["--remote-debugging-port=9222"],
        )
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        # Navigate to ParaBank
        print("Navigating to ParaBank...")
        page.goto("https://parabank.parasoft.com/parabank/index.htm", timeout=30000)

        # Deliberately trigger stuck: try to click a non-existent element 3 times
        print("\nSimulating stuck state (clicking a non-existent element 3x)...")
        detector = StuckDetector(max_steps=10, no_op_limit=3)
        stuck_signal = None

        for i in range(4):
            action_sig = "click:NonExistentButton"
            signal = detector.record_step(
                action_signature=action_sig,
                checkpoint_passed=False,
            )
            print(f"  Attempt {i+1}: no-op recorded (same action, no state change)")
            if signal:
                stuck_signal = signal
                print(f"\n⚠️  Stuck detected: {signal.reason.value} — {signal.detail}")
                break
            time.sleep(0.5)

        if not stuck_signal:
            stuck_signal = StuckSignal(
                reason=StuckReason.REPEATED_NO_OP,
                detail="Demo: repeated no-op action triggered escalation",
            )

        # Create HandoffManager and trigger escalation
        manager = HandoffManager(
            browser=browser,
            evidence_dir=EVIDENCE_DIR,
            run_id="escalation_demo",
            goal="Log in and transfer $50 between accounts",
        )

        print(f"\nTriggering escalation...")
        result: EscalationResult = manager.trigger_escalation(
            page=page,
            stuck_signal=stuck_signal,
            current_step_id="step-005",
            action_history=[
                "navigate: https://parabank.parasoft.com → ok",
                "click: Log In → ok",
                "click: Transfer Funds → repeated 3x (no state change)",
            ],
            timeout_s=120.0,  # 2 minutes for demo
        )

        if result.resumed:
            print(f"\n✅ Control returned to agent successfully!")
            print(f"   Live page URL: {page.url}")
            print(f"   Operator log entries: {len(result.operator_log)}")
            if result.operator_log:
                print("   Operator actions:")
                for entry in result.operator_log:
                    print(f"     - {entry.get('action', entry)}")

            # Show the intervention record was updated
            intervention_path = EVIDENCE_DIR / "intervention_request.json"
            if intervention_path.exists():
                data = json.loads(intervention_path.read_text())
                print(f"\n   Intervention record:")
                print(f"     control_owner: {data.get('control_owner')} ← flipped back to agent")
                print(f"     resolution: {data.get('resolution')}")
                print(f"     resolved_at: {data.get('resolved_at')}")
        else:
            print(f"\n⏱️  Operator timeout — run would be aborted in production")

        context.close()
        browser.close()

    print(f"\nEvidence saved: {EVIDENCE_DIR.resolve()}")
    print(f"  - intervention_request.json")
    print(f"  - cdp_info.json")
    print(f"  - escalation_screenshot.png")
    return 0 if result.resumed else 1


if __name__ == "__main__":
    sys.exit(main())
