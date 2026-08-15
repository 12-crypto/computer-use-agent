"""
escalation/stuck_detector.py
============================
Detects "stuck" conditions in the discovery loop and replay executor.

Trigger conditions (any one suffices):
  1. max_steps exceeded — loop ran out of budget.
  2. Repeated no-op — identical action N times with no page-state change.
  3. Unrecognized dialog — modal appeared that no error_handler covers.
  4. hard_failure from the error classifier.

Stuck detection does NOT stop the run directly — it signals to the caller
that escalation should be triggered. The caller (handoff_manager) then
freezes the browser and creates an intervention request.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class StuckReason(str, Enum):
    MAX_STEPS_EXCEEDED = "max_steps_exceeded"
    REPEATED_NO_OP = "repeated_no_op"
    UNRECOGNIZED_DIALOG = "unrecognized_dialog"
    HARD_FAILURE = "hard_failure"
    CHECKPOINT_LOOP = "checkpoint_loop"


@dataclass
class StuckSignal:
    reason: StuckReason
    detail: str
    step_num: Optional[int] = None


class StuckDetector:
    """
    Stateful detector that tracks the action history within a single run.

    Designed to be embedded in the discovery loop and replay executor.
    """

    def __init__(
        self,
        max_steps: int = 25,
        no_op_limit: int = 3,
        checkpoint_fail_limit: int = 3,
    ):
        self.max_steps = max_steps
        self.no_op_limit = no_op_limit
        self.checkpoint_fail_limit = checkpoint_fail_limit

        self._action_history: list[str] = []  # Signatures of recent actions
        self._consecutive_same: int = 0
        self._last_signature: Optional[str] = None
        self._checkpoint_fails: int = 0
        self._step_num: int = 0

    def record_step(
        self,
        action_signature: str,
        checkpoint_passed: bool,
        has_unrecognized_dialog: bool = False,
    ) -> Optional[StuckSignal]:
        """
        Record a completed step and check for stuck conditions.

        Args:
            action_signature: A string uniquely identifying the action
                              (e.g. "click:Log In" or "type:Username:john").
            checkpoint_passed: Whether the step's checkpoint passed.
            has_unrecognized_dialog: Whether an unrecognized dialog appeared.

        Returns:
            StuckSignal if stuck, None if normal.
        """
        self._step_num += 1

        # Check max steps
        if self._step_num > self.max_steps:
            return StuckSignal(
                reason=StuckReason.MAX_STEPS_EXCEEDED,
                detail=f"Step {self._step_num} exceeded max {self.max_steps}",
                step_num=self._step_num,
            )

        # Check unrecognized dialog
        if has_unrecognized_dialog:
            return StuckSignal(
                reason=StuckReason.UNRECOGNIZED_DIALOG,
                detail="Unrecognized dialog appeared with no matching error_handler",
                step_num=self._step_num,
            )

        # Check repeated no-op
        if action_signature == self._last_signature:
            self._consecutive_same += 1
            if self._consecutive_same >= self.no_op_limit:
                return StuckSignal(
                    reason=StuckReason.REPEATED_NO_OP,
                    detail=(
                        f"Action '{action_signature}' repeated "
                        f"{self._consecutive_same} times with no state change"
                    ),
                    step_num=self._step_num,
                )
        else:
            self._last_signature = action_signature
            self._consecutive_same = 0

        # Check checkpoint failure loop
        if not checkpoint_passed:
            self._checkpoint_fails += 1
            if self._checkpoint_fails >= self.checkpoint_fail_limit:
                return StuckSignal(
                    reason=StuckReason.CHECKPOINT_LOOP,
                    detail=f"Checkpoint failed {self._checkpoint_fails} consecutive times",
                    step_num=self._step_num,
                )
        else:
            self._checkpoint_fails = 0

        return None

    def record_hard_failure(self, step_id: str) -> StuckSignal:
        """Record a hard_failure result — always triggers escalation."""
        return StuckSignal(
            reason=StuckReason.HARD_FAILURE,
            detail=f"Hard failure at step '{step_id}'",
            step_num=self._step_num,
        )
