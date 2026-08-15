"""
agent/discovery_runner.py
=========================
CLI entry point for running the discovery loop.

Usage:
  python -m agent.discovery_runner \\
    --goal "Log in as john/demo, transfer $50 from account X to account Y" \\
    --run-id discovery_run_1 \\
    --capability-id transfer-funds \\
    --evidence-dir evidence/discovery_run_1

Requires ANTHROPIC_API_KEY environment variable.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

# Ensure the project root is on the path when run as a module
sys.path.insert(0, str(Path(__file__).parent.parent))

from agent.compiler import compile_transcript_to_artifact
from agent.loop import DiscoveryRun, run_discovery, save_transcript
from artifact.serialization import save_artifact

load_dotenv()

DEFAULT_GOAL = (
    "Log in to ParaBank as john/demo. Navigate to the Transfer Funds page. "
    "Select the first available account as the from-account, the second available "
    "account as the to-account, enter the amount $50, and submit the transfer. "
    "Confirm you reach the 'Transfer Complete!' confirmation page."
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the LLM discovery loop to record a ParaBank automation flow."
    )
    parser.add_argument(
        "--goal",
        default=DEFAULT_GOAL,
        help="Natural-language goal for the discovery run",
    )
    parser.add_argument(
        "--run-id",
        default="discovery_run_1",
        help="Unique identifier for this run",
    )
    parser.add_argument(
        "--capability-id",
        default="transfer-funds",
        help="Capability ID for the compiled artifact",
    )
    parser.add_argument(
        "--evidence-dir",
        default="evidence/discovery_run_1",
        help="Directory to save evidence (transcripts, screenshots, artifact)",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=25,
        help="Maximum loop iterations",
    )
    parser.add_argument(
        "--model",
        default="claude-opus-4-5",
        help="Anthropic model to use",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        default=False,
        help="Run browser in headless mode (default: visible)",
    )
    args = parser.parse_args()

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("ERROR: ANTHROPIC_API_KEY environment variable not set.")
        print("Set it with: export ANTHROPIC_API_KEY=your-key-here")
        return 1

    evidence_dir = Path(args.evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    print(f"Starting discovery run: {args.run_id}")
    print(f"Goal: {args.goal}")
    print(f"Evidence dir: {evidence_dir.resolve()}")
    print(f"Model: {args.model}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless, slow_mo=300)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        # Navigate to start page before entering the loop
        page.goto("https://parabank.parasoft.com/parabank/index.htm", timeout=30000)

        try:
            run: DiscoveryRun = run_discovery(
                page=page,
                goal=args.goal,
                run_id=args.run_id,
                evidence_dir=evidence_dir,
                max_steps=args.max_steps,
                llm_model=args.model,
            )
        finally:
            # Always save evidence, even on failure
            pass

        # Save raw transcript
        transcript_path = evidence_dir / "raw_transcript.json"
        save_transcript(run, transcript_path)

        # Compile to artifact
        print("\nCompiling transcript to artifact...")
        try:
            artifact = compile_transcript_to_artifact(
                run=run,
                capability_id=args.capability_id,
                version="1.0.0",
                description=(
                    f"Transfer Funds capability for ParaBank. "
                    f"Discovered in run {args.run_id}. Requires human review before approval."
                ),
            )
            artifact_path = evidence_dir / "compiled_artifact.json"
            save_artifact(artifact, artifact_path)
            print(f"Artifact saved: {artifact_path}")
            print(f"  Steps: {len(artifact.steps)}")
            print(f"  Input params: {[p.name for p in artifact.input_schema]}")
            print(f"  Approval state: {artifact.approval_state.value}")
        except Exception as e:
            print(f"Compilation error: {e}")
            print("Raw transcript was saved; manual artifact construction may be needed.")

        context.close()
        browser.close()

    print(f"\n{'='*60}")
    print(f"Discovery run complete: {'✅ SUCCESS' if run.success else '❌ ' + run.stop_reason}")
    print(f"Steps executed: {len(run.steps)}")
    print(f"Evidence saved to: {evidence_dir.resolve()}")
    print(f"{'='*60}")

    return 0 if run.success else 1


if __name__ == "__main__":
    sys.exit(main())
