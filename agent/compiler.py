"""
agent/compiler.py
=================
Transforms a raw discovery transcript (DiscoveryRun) into a typed, reusable
Artifact — the phase that decouples the replay artifact from the LLM.

The compiler:
1. Maps each transcript step to a typed Step with primary + fallback locators.
2. Infers checkpoints from the result of each step (what changed on page).
3. Builds the input_schema from template placeholders found in action values.
4. Builds the output_schema from EXTRACT actions in the transcript.
5. Derives error_handlers from known ParaBank patterns (base set).
6. Produces a DRAFT artifact — human review required before APPROVED.

The compiled artifact has no reference to the LLM transcript — it only contains
structured locators, checkpoints, and schemas derived from what the LLM did.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from artifact.schema import (
    ActionType,
    ApprovalState,
    AppSignature,
    Artifact,
    CheckpointCondition,
    CheckpointType,
    ErrorHandler,
    ErrorResponseClass,
    InputParam,
    LocatorStrategy,
    LocatorStrategyKind,
    OutputSpec,
    ParamType,
    RiskLevel,
    Step,
    StepLocator,
)
from agent.loop import DiscoveryRun, TranscriptStep

# Template placeholder pattern: {{param_name}}
PLACEHOLDER_RE = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")

# Known irreversible action descriptions
IRREVERSIBLE_PATTERNS = ["transfer", "submit", "confirm", "send", "pay", "delete", "remove"]


def compile_transcript_to_artifact(
    run: DiscoveryRun,
    capability_id: str,
    version: str = "1.0.0",
    description: str = "",
) -> Artifact:
    """
    Convert a DiscoveryRun transcript into a typed Artifact.

    Args:
        run: Completed discovery run (success or failure — we compile what we have).
        capability_id: Machine-readable ID for this capability (e.g. "transfer-funds").
        version: Semver string.
        description: Human-readable description.

    Returns:
        Artifact with approval_state=DRAFT.
    """
    # --- Collect input parameters from template placeholders ---
    input_params = _extract_input_params(run.steps)

    # --- Build steps ---
    artifact_steps: list[Step] = []
    for ts in run.steps:
        step = _compile_step(ts, artifact_steps)
        if step is not None:
            artifact_steps.append(step)

    if not artifact_steps:
        raise ValueError("No compilable steps found in transcript")

    # --- Build output schema from EXTRACT actions ---
    output_specs = _build_output_schema(run.steps)

    # --- Success condition: last successful step's checkpoint ---
    success_condition = _infer_success_condition(run)

    # --- Standard error handlers for ParaBank ---
    error_handlers = _standard_error_handlers()

    # --- App signature ---
    app_signature = AppSignature(
        app_name="ParaBank",
        domain_pattern="parabank.parasoft.com",
        landmark_elements=["Customer Login", "Accounts Overview"],
    )

    return Artifact(
        capability_id=capability_id,
        version=version,
        description=description or f"Compiled from discovery run {run.run_id}",
        approval_state=ApprovalState.DRAFT,
        created_from_run_id=run.run_id,
        created_at=datetime.now(timezone.utc),
        tags=["compiled", "draft"],
        app_signature=app_signature,
        input_schema=input_params,
        output_schema=output_specs,
        steps=artifact_steps,
        success_condition=success_condition,
        error_handlers=error_handlers,
    )


# ---------------------------------------------------------------------------
# Step compilation
# ---------------------------------------------------------------------------


def _compile_step(ts: TranscriptStep, prior_steps: list[Step]) -> Optional[Step]:
    """Convert a TranscriptStep into a typed artifact Step."""
    action_dict = ts.action
    kind_str = action_dict.get("kind", "")
    result_dict = ts.action_result

    # Skip failed steps and terminal signals
    if not result_dict.get("success") and kind_str not in {"done"}:
        return None
    if kind_str in {"done", "escalate"}:
        return None

    action_type = _map_action_type(kind_str)
    if action_type is None:
        return None

    # Build locator from the action's target_description + kind
    locator = _build_locator(ts, kind_str)

    # Infer checkpoint from the next successful step or page state change
    checkpoint = _infer_checkpoint(ts, action_type)

    # Risk level
    desc_lower = (action_dict.get("target_description") or "").lower()
    value_lower = (action_dict.get("value") or "").lower()
    risk = RiskLevel.READ
    if action_type in {ActionType.TYPE, ActionType.SELECT, ActionType.CLEAR}:
        risk = RiskLevel.WRITE
    if action_type == ActionType.CLICK:
        if any(p in desc_lower or p in value_lower for p in IRREVERSIBLE_PATTERNS):
            risk = RiskLevel.IRREVERSIBLE
        else:
            risk = RiskLevel.WRITE

    # Value: preserve template placeholders
    value = action_dict.get("value") or None
    if action_type == ActionType.NAVIGATE:
        value = ts.url  # For navigate, use the actual URL navigated to

    step_id = f"step-{len(prior_steps) + 1:03d}"

    return Step(
        step_id=step_id,
        action_type=action_type,
        locator=locator,
        value=value,
        checkpoint=checkpoint,
        risk_level=risk,
        allow_escalation=True,
        description=action_dict.get("target_description") or f"{kind_str} step",
    )


def _map_action_type(kind_str: str) -> Optional[ActionType]:
    mapping = {
        "navigate": ActionType.NAVIGATE,
        "click": ActionType.CLICK,
        "type": ActionType.TYPE,
        "select": ActionType.SELECT,
        "wait": ActionType.WAIT,
        "extract": ActionType.EXTRACT,
        "press": ActionType.PRESS,
    }
    return mapping.get(kind_str)


def _build_locator(ts: TranscriptStep, kind_str: str) -> Optional[StepLocator]:
    """Build a StepLocator from the action description in the transcript."""
    action_dict = ts.action
    desc = action_dict.get("target_description") or ""

    if not desc or kind_str == "navigate":
        return None

    # Primary: try to extract role/name from the description
    primary = _infer_primary_locator(desc, kind_str)

    # Fallback: text match
    fallbacks = []
    if desc:
        fallbacks.append(LocatorStrategy(
            kind=LocatorStrategyKind.TEXT,
            name=desc,
            exact=False,
        ))

    return StepLocator(
        primary=primary,
        fallbacks=fallbacks,
        timeout_ms=8000,
        description=desc,
    )


def _infer_primary_locator(desc: str, kind_str: str) -> LocatorStrategy:
    """Infer the best primary locator from the element description."""
    desc_lower = desc.lower()

    if kind_str == "click":
        # Buttons and links
        if any(k in desc_lower for k in ["button", "submit", "log in", "transfer", "sign"]):
            return LocatorStrategy(kind=LocatorStrategyKind.ROLE, role="button", name=desc, exact=False)
        if any(k in desc_lower for k in ["link", "menu", "nav"]):
            return LocatorStrategy(kind=LocatorStrategyKind.ROLE, role="link", name=desc, exact=False)
        # Default click: role=button
        return LocatorStrategy(kind=LocatorStrategyKind.ROLE, role="button", name=desc, exact=False)

    elif kind_str == "type":
        # Input fields — identified by label
        return LocatorStrategy(kind=LocatorStrategyKind.LABEL, name=desc, exact=False)

    elif kind_str == "select":
        return LocatorStrategy(kind=LocatorStrategyKind.LABEL, name=desc, exact=False)

    else:
        return LocatorStrategy(kind=LocatorStrategyKind.TEXT, name=desc, exact=False)


def _infer_checkpoint(ts: TranscriptStep, action_type: ActionType) -> CheckpointCondition:
    """
    Infer a checkpoint from what we know happened after this step.

    This is the compiler's key job: turning 'it worked' into a verifiable condition.
    """
    result = ts.action_result
    next_url = result.get("page_url_after", "")
    next_title = result.get("page_title_after", "")

    if action_type == ActionType.NAVIGATE:
        if next_url:
            return CheckpointCondition(
                type=CheckpointType.URL_CONTAINS,
                url_pattern=_url_fragment(next_url),
                timeout_ms=10000,
                description=f"Page URL contains expected path after navigation",
            )
        return CheckpointCondition(
            type=CheckpointType.TEXT_PRESENT,
            text="ParaBank",
            timeout_ms=10000,
            description="ParaBank page loaded after navigation",
        )

    elif action_type == ActionType.CLICK:
        if next_title and next_title != ts.page_title:
            return CheckpointCondition(
                type=CheckpointType.PAGE_TITLE_CONTAINS,
                title_substring=next_title[:30],
                timeout_ms=10000,
                description=f"Page title changed to '{next_title[:30]}' after click",
            )
        if next_url != ts.url:
            return CheckpointCondition(
                type=CheckpointType.URL_CONTAINS,
                url_pattern=_url_fragment(next_url),
                timeout_ms=10000,
                description=f"URL changed after click",
            )
        # Same page: just assert page is still loaded
        return CheckpointCondition(
            type=CheckpointType.TEXT_PRESENT,
            text="ParaBank",
            timeout_ms=5000,
            description="Page still responsive after click",
        )

    elif action_type == ActionType.TYPE:
        return CheckpointCondition(
            type=CheckpointType.ELEMENT_ENABLED,
            locator=StepLocator(
                primary=LocatorStrategy(
                    kind=LocatorStrategyKind.LABEL,
                    name=ts.action.get("target_description", "input"),
                    exact=False,
                ),
                fallbacks=[],
                timeout_ms=3000,
                description="Input field after typing",
            ),
            timeout_ms=3000,
            description="Input field is enabled after typing",
        )

    elif action_type == ActionType.SELECT:
        return CheckpointCondition(
            type=CheckpointType.ELEMENT_VISIBLE,
            locator=StepLocator(
                primary=LocatorStrategy(
                    kind=LocatorStrategyKind.LABEL,
                    name=ts.action.get("target_description", "select"),
                    exact=False,
                ),
                fallbacks=[],
                timeout_ms=3000,
                description="Select element after selection",
            ),
            timeout_ms=3000,
            description="Select element is visible after selection",
        )

    else:
        return CheckpointCondition(
            type=CheckpointType.TEXT_PRESENT,
            text="ParaBank",
            timeout_ms=5000,
            description="Default: ParaBank page is still loaded",
        )


def _url_fragment(url: str) -> str:
    """Extract a stable URL fragment (path without query params)."""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    # Use last meaningful path segment
    path = parsed.path.rstrip("/")
    if path:
        return path.split("/")[-1] if "/" in path else path
    return parsed.netloc


# ---------------------------------------------------------------------------
# Input / Output schema extraction
# ---------------------------------------------------------------------------


def _extract_input_params(steps: list[TranscriptStep]) -> list[InputParam]:
    """Find all {{placeholder}} values used in actions and build InputParam list."""
    found: dict[str, InputParam] = {}

    for step in steps:
        value = step.action.get("value") or ""
        for match in PLACEHOLDER_RE.finditer(value):
            name = match.group(1)
            if name not in found:
                found[name] = _make_input_param(name)

    return list(found.values())


def _make_input_param(name: str) -> InputParam:
    """Infer parameter type from its name."""
    if "account" in name:
        return InputParam(
            name=name,
            type=ParamType.ACCOUNT_ID,
            required=True,
            description=f"Account ID for {name}",
            validation_pattern=r"^[0-9]{5,12}$",
        )
    elif name == "amount":
        return InputParam(
            name=name,
            type=ParamType.CURRENCY,
            required=True,
            description="Transfer amount in USD",
            validation_pattern=r"^[0-9]+(\.[0-9]{1,2})?$",
            min_value=0.01,
        )
    elif name in {"username", "password"}:
        return InputParam(
            name=name,
            type=ParamType.STRING,
            required=True,
            description=f"Login {name} — passed at runtime, never stored",
        )
    else:
        return InputParam(
            name=name,
            type=ParamType.STRING,
            required=True,
            description=f"Parameter: {name}",
        )


def _build_output_schema(steps: list[TranscriptStep]) -> list[OutputSpec]:
    """Build output specs from EXTRACT actions."""
    specs: list[OutputSpec] = []
    for step in steps:
        if step.action.get("kind") == "extract" and step.action_result.get("success"):
            field_name = step.action.get("value") or step.action.get("target_description") or "extracted"
            # Sanitize name
            field_name = re.sub(r"[^a-z0-9_]", "_", field_name.lower())
            if not field_name[0].isalpha():
                field_name = "field_" + field_name
            specs.append(OutputSpec(
                name=field_name,
                locator=StepLocator(
                    primary=LocatorStrategy(
                        kind=LocatorStrategyKind.TEXT,
                        name=step.action.get("target_description", ""),
                        exact=False,
                    ),
                    fallbacks=[],
                    timeout_ms=5000,
                    description=f"Output: {field_name}",
                ),
                attribute="text_content",
                description=f"Extracted value: {field_name}",
            ))
    return specs


def _infer_success_condition(run: DiscoveryRun) -> CheckpointCondition:
    """Infer the final success condition from the last successful step."""
    if run.final_url:
        return CheckpointCondition(
            type=CheckpointType.URL_CONTAINS,
            url_pattern=_url_fragment(run.final_url),
            timeout_ms=5000,
            description="Final page URL matches expected success destination",
        )
    return CheckpointCondition(
        type=CheckpointType.TEXT_PRESENT,
        text="ParaBank",
        timeout_ms=5000,
        description="Default success: ParaBank page loaded",
    )


def _standard_error_handlers() -> list[ErrorHandler]:
    """Return the standard set of error handlers for ParaBank."""
    return [
        ErrorHandler(
            signal_pattern="An internal error has occurred",
            signal_location="page_text",
            response_class=ErrorResponseClass.HARD_FAILURE,
            kind_label="internal_server_error",
            description="ParaBank server error — unrecoverable",
        ),
        ErrorHandler(
            signal_pattern="Insufficient funds",
            signal_location="page_text",
            response_class=ErrorResponseClass.BUSINESS_OUTCOME,
            kind_label="insufficient_funds",
            description="Transfer declined: insufficient balance",
        ),
        ErrorHandler(
            signal_pattern="Invalid account",
            signal_location="page_text",
            response_class=ErrorResponseClass.BUSINESS_OUTCOME,
            kind_label="invalid_account",
            description="Account not found",
        ),
        ErrorHandler(
            signal_pattern="Please enter a valid amount",
            signal_location="page_text",
            response_class=ErrorResponseClass.BUSINESS_OUTCOME,
            kind_label="invalid_amount",
            description="Amount failed validation",
        ),
        ErrorHandler(
            signal_pattern="Error",
            signal_location="page_title",
            response_class=ErrorResponseClass.HARD_FAILURE,
            kind_label="page_error",
            description="Error page title detected",
        ),
    ]
