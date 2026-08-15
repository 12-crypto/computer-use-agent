"""
replay/replay_runner.py
=======================
CLI entry point for deterministic replay of a saved artifact.

Usage — success run:
  python -m replay.replay_runner \\
    --artifact artifact/examples/transfer_funds.json \\
    --inputs '{"from_account_id": "12345", "to_account_id": "67890", "amount": "50"}' \\
    --evidence-dir evidence/replay_success

Usage — error run (triggers BusinessOutcome):
  python -m replay.replay_runner \\
    --artifact artifact/examples/transfer_funds.json \\
    --inputs '{"from_account_id": "12345", "to_account_id": "67890", "amount": "99999999"}' \\
    --evidence-dir evidence/replay_error \\
    --allow-unattended-irreversible
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).parent.parent))

from artifact.schema import BusinessOutcome, Failure, Success
from artifact.serialization import load_artifact
from replay.executor import replay


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Replay a capability artifact deterministically (zero LLM calls)."
    )
    parser.add_argument(
        "--artifact",
        required=True,
        help="Path to the artifact JSON file",
    )
    parser.add_argument(
        "--inputs",
        required=True,
        help="JSON string of input values (e.g. '{\"amount\": \"50\"}')",
    )
    parser.add_argument(
        "--evidence-dir",
        required=True,
        help="Directory to save replay evidence",
    )
    parser.add_argument(
        "--human-approved",
        action="store_true",
        default=False,
        help="Mark irreversible actions as human-approved",
    )
    parser.add_argument(
        "--allow-unattended-irreversible",
        action="store_true",
        default=False,
        help="Allow irreversible actions without human approval (for testing only)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        default=False,
        help="Run browser in headless mode",
    )
    args = parser.parse_args()

    # Load artifact
    artifact_path = Path(args.artifact)
    if not artifact_path.exists():
        print(f"ERROR: Artifact file not found: {artifact_path}")
        return 1

    print(f"Loading artifact: {artifact_path}")
    artifact = load_artifact(artifact_path)
    print(f"  Capability: {artifact.capability_id} v{artifact.version}")
    print(f"  Steps: {len(artifact.steps)}")
    print(f"  Approval state: {artifact.approval_state.value}")

    # Parse inputs
    try:
        inputs = json.loads(args.inputs)
    except json.JSONDecodeError as e:
        print(f"ERROR: Could not parse --inputs JSON: {e}")
        return 1

    # Add default credentials if not provided
    if "username" not in inputs:
        inputs["username"] = "john"
    if "password" not in inputs:
        inputs["password"] = "demo"

    print(f"\nInputs: {json.dumps({k: v if k not in ('password',) else '[REDACTED]' for k, v in inputs.items()}, indent=2)}")

    evidence_dir = Path(args.evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    print(f"\nStarting replay (zero LLM calls)...")

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=args.headless,
            slow_mo=200,
        )
        context = browser.new_context(viewport={"width": 1280, "height": 800})

        result = replay(
            artifact=artifact,
            inputs=inputs,
            evidence_dir=evidence_dir,
            human_approved=args.human_approved,
            allow_unattended_irreversible=args.allow_unattended_irreversible,
            playwright_context=context,
        )

        context.close()
        browser.close()

    # Report result
    print(f"\n{'='*60}")
    if isinstance(result, Success):
        print(f"✅ REPLAY SUCCESS")
        print(f"Outputs:")
        for k, v in result.outputs.items():
            if not k.startswith("_"):
                print(f"  {k}: {v}")
    elif isinstance(result, BusinessOutcome):
        print(f"💼 BUSINESS OUTCOME (expected, not a failure)")
        print(f"  Kind:   {result.kind}")
        print(f"  Detail: {result.detail[:200]}")
    elif isinstance(result, Failure):
        print(f"❌ REPLAY FAILURE")
        print(f"  Step:     {result.step}")
        print(f"  Expected: {result.expected}")
        print(f"  Observed: {result.observed}")
        print(f"  Evidence: {result.evidence_ref}")
    print(f"{'='*60}")
    print(f"Evidence saved to: {evidence_dir.resolve()}")

    # Exit code: 0 for Success or BusinessOutcome (both are expected outcomes)
    # 1 for Failure (unexpected)
    return 0 if isinstance(result, (Success, BusinessOutcome)) else 1


if __name__ == "__main__":
    sys.exit(main())
