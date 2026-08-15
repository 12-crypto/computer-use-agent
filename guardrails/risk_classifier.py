"""
guardrails/risk_classifier.py
==============================
Classifies actions by risk level and enforces a human-approval gate for
IRREVERSIBLE actions in financial workflows.

Risk levels:
  READ        — safe, unattended (navigate, assert, extract, wait)
  WRITE       — modifies state but reversible (type, select, clear)
  IRREVERSIBLE — cannot be undone (final submits, confirms, deletes, payments)

Design decision — BLOCK irreversible actions by default in automated runs:
  In a financial context, allowing automation to submit money transfers without
  a human-in-the-loop gate would be unacceptable. We hard-block IRREVERSIBLE
  actions unless the caller explicitly sets `human_approved=True` for that step.

  A softer "warn and log" approach was considered and rejected: if the automation
  system can silently proceed past a warning, the warning provides no guarantee.
  The REPORT.md justification section covers this design choice in full.

Usage in the replay executor:
  classifier = RiskClassifier()
  result = classifier.gate(step, human_approved=inputs.get("_human_approved", False))
  if result.blocked:
      return Failure(step=step.step_id, ...)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from artifact.schema import ActionType, RiskLevel, Step

logger = logging.getLogger(__name__)

# Actions that are always READ-level regardless of context
READ_ACTIONS = {ActionType.NAVIGATE, ActionType.ASSERT, ActionType.EXTRACT, ActionType.WAIT}

# Actions that are always WRITE-level (unless overridden by the step's risk_level field)
WRITE_ACTIONS = {ActionType.TYPE, ActionType.SELECT, ActionType.CLEAR, ActionType.PRESS}

# Keywords in element descriptions that escalate CLICK to IRREVERSIBLE
IRREVERSIBLE_CLICK_KEYWORDS = {
    "transfer", "submit", "confirm", "send", "pay", "delete",
    "remove", "purchase", "buy", "checkout", "place order",
    "approve", "authorize", "wire",
}


@dataclass
class RiskGateResult:
    """Outcome of a risk gate check."""
    blocked: bool
    risk_level: RiskLevel
    reason: str
    requires_approval: bool = False


class RiskClassifier:
    """
    Classifies and gates actions by risk level.

    IRREVERSIBLE actions are blocked by default — the caller must set
    human_approved=True to proceed.
    """

    def classify(self, step: Step) -> RiskLevel:
        """
        Return the effective risk level for a step.

        The step's declared risk_level takes precedence over inference.
        This allows the compiler to override inference for specific steps.
        """
        # If explicitly set in the artifact, trust it
        if step.risk_level == RiskLevel.IRREVERSIBLE:
            return RiskLevel.IRREVERSIBLE
        if step.risk_level == RiskLevel.READ:
            return RiskLevel.READ

        # Infer from action type
        if step.action_type in READ_ACTIONS:
            return RiskLevel.READ

        if step.action_type in WRITE_ACTIONS:
            return RiskLevel.WRITE

        if step.action_type == ActionType.CLICK:
            # Check description for irreversible keywords
            desc = (step.description or "").lower()
            locator_desc = ""
            if step.locator:
                locator_desc = step.locator.description.lower()
                if step.locator.primary.name:
                    locator_desc += " " + step.locator.primary.name.lower()

            combined = desc + " " + locator_desc
            if any(kw in combined for kw in IRREVERSIBLE_CLICK_KEYWORDS):
                return RiskLevel.IRREVERSIBLE
            return RiskLevel.WRITE

        # Default: treat unknown actions as WRITE (not READ)
        return RiskLevel.WRITE

    def gate(
        self,
        step: Step,
        human_approved: bool = False,
        allow_unattended_irreversible: bool = False,
    ) -> RiskGateResult:
        """
        Determine whether this step can proceed.

        Args:
            step: The step about to be executed.
            human_approved: True if a human has explicitly approved this step.
            allow_unattended_irreversible: Override to allow unattended IRREVERSIBLE
                actions (only for test/demo runs — never production).

        Returns:
            RiskGateResult. If blocked=True, the executor must not proceed.
        """
        level = self.classify(step)

        if level == RiskLevel.READ:
            return RiskGateResult(
                blocked=False,
                risk_level=level,
                reason="Read-level action — unattended OK",
            )

        if level == RiskLevel.WRITE:
            return RiskGateResult(
                blocked=False,
                risk_level=level,
                reason="Write-level action — unattended OK",
            )

        # IRREVERSIBLE
        if human_approved or allow_unattended_irreversible:
            logger.info(
                f"IRREVERSIBLE action approved for step '{step.step_id}': {step.description}"
            )
            return RiskGateResult(
                blocked=False,
                risk_level=level,
                reason="Irreversible action — human approved",
                requires_approval=True,
            )

        reason = (
            f"IRREVERSIBLE action blocked: step '{step.step_id}' ({step.description}). "
            f"Requires explicit human approval (set human_approved=True or use escalation)."
        )
        logger.warning(f"RISK GATE BLOCK: {reason}")
        return RiskGateResult(
            blocked=True,
            risk_level=level,
            reason=reason,
            requires_approval=True,
        )


def classify_action_type(action_type: str) -> RiskLevel:
    """
    Quick classification for discovery loop usage (before artifact compilation).
    Takes a string action type name, not a Step object.
    """
    action_lower = action_type.lower()
    if action_lower in {"navigate", "assert", "extract", "wait"}:
        return RiskLevel.READ
    if action_lower in {"type", "select", "clear", "press"}:
        return RiskLevel.WRITE
    # Click and submit are WRITE by default; IRREVERSIBLE is set per-step in artifacts
    return RiskLevel.WRITE
