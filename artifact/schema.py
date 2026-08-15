"""
artifact/schema.py
==================
Pydantic v2 models defining the versioned, replayable capability artifact.

Design principles:
- Every Step carries its own locator fallback chain → no silent failures.
- Every Step carries its own checkpoint → the executor never assumes an action worked.
- ReplayResult is a proper discriminated union (not a log message or string enum).
- The artifact is fully decoupled from the LLM discovery transcript.
- Sensitive values are never stored; the schema describes field *shape* only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional, Union
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class ActionType(str, Enum):
    """All action types a step can perform."""
    NAVIGATE = "navigate"
    CLICK = "click"
    TYPE = "type"
    SELECT = "select"
    WAIT = "wait"
    ASSERT = "assert"
    EXTRACT = "extract"
    CLEAR = "clear"
    PRESS = "press"


class LocatorStrategyKind(str, Enum):
    """Supported locator strategies, ordered from most to least preferred."""
    ROLE = "role"              # get_by_role(role, name=...) — primary preferred
    LABEL = "label"            # get_by_label(text)
    TEXT = "text"              # get_by_text(text, exact=...)
    PLACEHOLDER = "placeholder"  # get_by_placeholder(text)
    ALT_TEXT = "alt_text"      # get_by_alt_text(text)
    TITLE = "title"            # get_by_title(text)
    TEST_ID = "test_id"        # get_by_test_id(id)
    CSS = "css"                # page.locator(selector) — last resort
    XPATH = "xpath"            # page.locator("xpath=...") — last resort
    FRAME_CHILD = "frame_child"  # for legacy frameset/iframe apps


class CheckpointType(str, Enum):
    """Condition types that a checkpoint can evaluate."""
    TEXT_PRESENT = "text_present"          # text visible anywhere on page
    TEXT_ABSENT = "text_absent"            # text must NOT be on page
    ELEMENT_VISIBLE = "element_visible"    # element resolved by locator is visible
    ELEMENT_ENABLED = "element_enabled"    # element is not disabled
    URL_MATCHES = "url_matches"            # current URL matches pattern (regex)
    URL_CONTAINS = "url_contains"          # current URL contains substring
    ATTRIBUTE_EQUALS = "attribute_equals"  # element attribute has expected value
    PAGE_TITLE_CONTAINS = "page_title_contains"
    ELEMENT_COUNT_GTE = "element_count_gte"  # at least N elements matching locator


class ParamType(str, Enum):
    """Supported input parameter types."""
    STRING = "string"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    ACCOUNT_ID = "account_id"  # semantic type: validated as numeric account identifier
    CURRENCY = "currency"      # semantic type: positive decimal, max 2 dp


class ApprovalState(str, Enum):
    """Artifact lifecycle state."""
    DRAFT = "draft"
    APPROVED = "approved"
    DEPRECATED = "deprecated"


class ErrorResponseClass(str, Enum):
    """
    Three-way classification for detected error signals.

    business_outcome — expected for a subset of inputs (e.g. insufficient funds).
                       Returned to caller as BusinessOutcome, not an exception.
    recoverable      — transient state; a defined dismiss/retry action is attempted once.
    hard_failure     — unrecoverable; triggers escalation if configured.
    """
    BUSINESS_OUTCOME = "business_outcome"
    RECOVERABLE = "recoverable"
    HARD_FAILURE = "hard_failure"


class RiskLevel(str, Enum):
    """Action risk classification used by the guardrails layer."""
    READ = "read"
    WRITE = "write"
    IRREVERSIBLE = "irreversible"


# ---------------------------------------------------------------------------
# Locator models
# ---------------------------------------------------------------------------


class LocatorStrategy(BaseModel):
    """A single strategy for resolving an element on screen."""
    kind: LocatorStrategyKind
    # For ROLE: the ARIA role string (e.g. "button", "textbox", "link")
    role: Optional[str] = None
    # Human-readable accessible name (used with role, label, text strategies)
    name: Optional[str] = None
    # Whether text/name matching should be exact (default True for precision)
    exact: bool = True
    # Generic selector string for CSS/XPATH/TEST_ID strategies
    selector: Optional[str] = None
    # For FRAME_CHILD: frame locator expression before the inner element
    frame_selector: Optional[str] = None
    # Additional Playwright filter kwargs (e.g. {"has_text": "Submit"})
    filters: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_strategy_params(self) -> "LocatorStrategy":
        if self.kind == LocatorStrategyKind.ROLE and not self.role:
            raise ValueError("LocatorStrategy with kind='role' requires 'role' field")
        if self.kind in {
            LocatorStrategyKind.CSS,
            LocatorStrategyKind.XPATH,
            LocatorStrategyKind.TEST_ID,
        } and not self.selector:
            raise ValueError(f"LocatorStrategy with kind='{self.kind}' requires 'selector' field")
        return self


class StepLocator(BaseModel):
    """
    Full locator specification for a step element.

    The executor tries `primary` first. On failure (element not found within
    timeout), it tries each entry in `fallbacks` in order. This allows the
    primary strategy to be the most semantic/stable (ARIA role + name) while
    fallbacks degrade gracefully for apps with weaker accessibility trees.
    """
    primary: LocatorStrategy
    fallbacks: list[LocatorStrategy] = Field(default_factory=list)
    # Timeout in ms for each strategy attempt (default 5s)
    timeout_ms: int = Field(default=5000, ge=100, le=60000)
    # Description for human readers / logs
    description: str = ""


# ---------------------------------------------------------------------------
# Checkpoint model
# ---------------------------------------------------------------------------


class CheckpointCondition(BaseModel):
    """
    A verifiable condition that must hold before the executor advances to the
    next step. Every step must declare one; the executor never assumes success.
    """
    type: CheckpointType
    # For TEXT_PRESENT / TEXT_ABSENT: the text to look for
    text: Optional[str] = None
    # For ELEMENT_VISIBLE / ELEMENT_ENABLED / ATTRIBUTE_EQUALS: the element
    locator: Optional[StepLocator] = None
    # For ATTRIBUTE_EQUALS: attribute name and expected value
    attribute_name: Optional[str] = None
    attribute_value: Optional[str] = None
    # For URL_MATCHES: regex pattern; for URL_CONTAINS: substring
    url_pattern: Optional[str] = None
    # For PAGE_TITLE_CONTAINS: substring
    title_substring: Optional[str] = None
    # For ELEMENT_COUNT_GTE: minimum count
    min_count: Optional[int] = None
    # Timeout for the check in ms
    timeout_ms: int = Field(default=5000, ge=100, le=30000)
    # Human-readable description of what passing this checkpoint means
    description: str = ""

    @model_validator(mode="after")
    def validate_checkpoint_params(self) -> "CheckpointCondition":
        t = self.type
        if t in {CheckpointType.TEXT_PRESENT, CheckpointType.TEXT_ABSENT} and not self.text:
            raise ValueError(f"Checkpoint type '{t}' requires 'text' field")
        if t in {CheckpointType.URL_MATCHES, CheckpointType.URL_CONTAINS} and not self.url_pattern:
            raise ValueError(f"Checkpoint type '{t}' requires 'url_pattern' field")
        if t == CheckpointType.PAGE_TITLE_CONTAINS and not self.title_substring:
            raise ValueError("Checkpoint type 'page_title_contains' requires 'title_substring'")
        if t == CheckpointType.ATTRIBUTE_EQUALS and not (self.attribute_name and self.attribute_value):
            raise ValueError("Checkpoint type 'attribute_equals' requires attribute_name and attribute_value")
        if t == CheckpointType.ELEMENT_COUNT_GTE and self.min_count is None:
            raise ValueError("Checkpoint type 'element_count_gte' requires 'min_count'")
        return self


# ---------------------------------------------------------------------------
# Input / Output schema models
# ---------------------------------------------------------------------------


class InputParam(BaseModel):
    """Typed parameter in the artifact's input schema."""
    name: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    type: ParamType
    required: bool = True
    description: str = ""
    # Regex validation pattern applied to string/account_id/currency values at call time
    validation_pattern: Optional[str] = None
    # For numeric types: inclusive bounds
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    # Example value for documentation (never a real sensitive value)
    example: Optional[str] = None

    @field_validator("validation_pattern")
    @classmethod
    def validate_regex(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            try:
                re.compile(v)
            except re.error as e:
                raise ValueError(f"Invalid regex pattern: {e}") from e
        return v


class OutputSpec(BaseModel):
    """Describes one field extracted from the page after a successful flow."""
    name: str = Field(..., pattern=r"^[a-z][a-z0-9_]*$")
    # Where to find the value on the final page
    locator: StepLocator
    # Which attribute to read: "text_content", "inner_text", "value", or any HTML attr
    attribute: str = "text_content"
    description: str = ""
    # Regex applied to the extracted raw string for normalization (group 1 = result)
    extract_pattern: Optional[str] = None


# ---------------------------------------------------------------------------
# Step model
# ---------------------------------------------------------------------------


class Step(BaseModel):
    """
    One atomic action in the replay sequence.

    Every step declares:
    - action_type: what Playwright does
    - locator: how to find the target element (primary + fallbacks)
    - value: the text to type, option to select, URL to navigate to, key to press, etc.
    - checkpoint: the condition that MUST be true after the action before advancing
    - risk_level: used by the guardrails layer before execution
    - description: human-readable intent (critical for readability)
    """
    step_id: str = Field(default_factory=lambda: str(uuid4())[:8])
    action_type: ActionType
    # Not required for WAIT / ASSERT actions that don't target a specific element
    locator: Optional[StepLocator] = None
    # Value to type, select option label, key name, URL (for navigate), wait ms (for wait)
    value: Optional[str] = None
    # Checkpoint evaluated AFTER the action
    checkpoint: CheckpointCondition
    risk_level: RiskLevel = RiskLevel.WRITE
    # If True, a failure here triggers escalation rather than immediate hard_failure
    allow_escalation: bool = True
    description: str = ""

    @model_validator(mode="after")
    def validate_step_consistency(self) -> "Step":
        action = self.action_type
        if action in {ActionType.CLICK, ActionType.TYPE, ActionType.SELECT,
                      ActionType.CLEAR, ActionType.PRESS} and not self.locator:
            raise ValueError(f"Action '{action}' requires a locator")
        if action == ActionType.TYPE and not self.value:
            raise ValueError("ActionType.TYPE requires a value")
        if action == ActionType.NAVIGATE and not self.value:
            raise ValueError("ActionType.NAVIGATE requires a URL value")
        if action == ActionType.PRESS and not self.value:
            raise ValueError("ActionType.PRESS requires a key value (e.g. 'Enter')")
        return self


# ---------------------------------------------------------------------------
# Error handler model
# ---------------------------------------------------------------------------


class ErrorHandler(BaseModel):
    """
    Declares how to respond to a detectable runtime error signal.

    Signals are detected by scanning page text / URL / dialog content.
    The three response classes map directly to the ReplayResult union variants.
    """
    # Regex or literal string to scan for in page text / URL / dialog
    signal_pattern: str
    # Where to look for the signal
    signal_location: Literal["page_text", "page_url", "dialog_text", "page_title"] = "page_text"
    response_class: ErrorResponseClass
    # Human-readable label for BusinessOutcome.kind or Failure step description
    kind_label: str
    # For RECOVERABLE: optional single action to attempt (e.g. dismiss a dialog)
    recovery_action: Optional[Step] = None
    description: str = ""

    @model_validator(mode="after")
    def recovery_needs_action(self) -> "ErrorHandler":
        if self.response_class == ErrorResponseClass.RECOVERABLE and not self.recovery_action:
            # A recoverable handler without an action is allowed — it becomes a retry
            pass
        return self


# ---------------------------------------------------------------------------
# App signature for multi-tenant fingerprinting
# ---------------------------------------------------------------------------


class AppSignature(BaseModel):
    """
    Fingerprint of stable landmark elements used to verify the target app is
    the expected one at replay time. Also the basis for multi-tenant matching:
    a tenant running the same vendor app shares this signature, with differences
    captured in a per-tenant override layer (described in REPORT.md).
    """
    # Name of the application / vendor product
    app_name: str
    # Version string of the app (if discoverable from the page)
    app_version: Optional[str] = None
    # Domain pattern (supports wildcards, e.g. "*.parabank.parasoft.com")
    domain_pattern: str
    # List of stable ARIA landmark elements expected on the login page
    landmark_elements: list[str] = Field(
        default_factory=list,
        description="Accessible names of stable landmark elements (e.g. nav headings, main heading)"
    )
    # SHA-256 of the login page HTML structure (optional, for strict matching)
    structural_fingerprint: Optional[str] = None


# ---------------------------------------------------------------------------
# Top-level Artifact model
# ---------------------------------------------------------------------------


class Artifact(BaseModel):
    """
    A versioned, replayable capability artifact.

    Created by the discovery agent compiler; executed by the replay engine.
    Never stores sensitive values — only field shapes and locator strategies.
    """
    # --- Identity ---
    capability_id: str = Field(..., pattern=r"^[a-z][a-z0-9_-]*$")
    version: str = Field(..., pattern=r"^\d+\.\d+\.\d+$")
    description: str
    approval_state: ApprovalState = ApprovalState.DRAFT

    # --- Provenance ---
    created_from_run_id: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # Free-form tags for search / filtering
    tags: list[str] = Field(default_factory=list)

    # --- App fingerprint ---
    app_signature: AppSignature

    # --- Input / Output schemas ---
    input_schema: list[InputParam] = Field(
        ...,
        min_length=0,
        description="Parameters the caller must supply at replay time"
    )
    output_schema: list[OutputSpec] = Field(
        ...,
        min_length=0,
        description="Values extracted from the page on success"
    )

    # --- Flow ---
    steps: list[Step] = Field(..., min_length=1)

    # --- Outcome conditions ---
    # Final success condition evaluated after all steps complete
    success_condition: CheckpointCondition
    # Declared error signals and their response classes
    error_handlers: list[ErrorHandler] = Field(default_factory=list)

    @field_validator("version")
    @classmethod
    def semver_valid(cls, v: str) -> str:
        parts = v.split(".")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            raise ValueError(f"version must be semver (MAJOR.MINOR.PATCH), got: {v}")
        return v

    @model_validator(mode="after")
    def steps_have_unique_ids(self) -> "Artifact":
        ids = [s.step_id for s in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("All step_ids must be unique within an artifact")
        return self


# ---------------------------------------------------------------------------
# Replay result — discriminated union
# ---------------------------------------------------------------------------


@dataclass
class Success:
    """
    The flow completed successfully.
    `outputs` contains every OutputSpec field extracted from the final page.
    """
    outputs: dict[str, Any]


@dataclass
class BusinessOutcome:
    """
    The flow reached a known, expected non-success state (e.g. insufficient funds).
    This is NOT an error — it is a valid, anticipated result for a subset of inputs.
    `kind` maps to ErrorHandler.kind_label; `detail` is the raw signal text found.
    """
    kind: str
    detail: str


@dataclass
class Failure:
    """
    An unexpected, unrecoverable failure occurred mid-flow.
    `step` is the step_id where the failure was detected.
    `expected` and `observed` describe the divergence for diagnosis.
    `evidence_ref` is a path to the screenshot/log saved at the failure point.
    """
    step: str
    expected: str
    observed: str
    evidence_ref: str


# The canonical return type for the replay engine.
ReplayResult = Union[Success, BusinessOutcome, Failure]


# ---------------------------------------------------------------------------
# Discovery / agent types (kept here to avoid circular imports)
# ---------------------------------------------------------------------------


class AgentActionKind(str, Enum):
    """Actions the LLM can emit during discovery."""
    CLICK = "click"
    TYPE = "type"
    NAVIGATE = "navigate"
    SELECT = "select"
    WAIT = "wait"
    EXTRACT = "extract"
    PRESS = "press"
    DONE = "done"
    ESCALATE = "escalate"


class AgentAction(BaseModel):
    """Typed action returned by the LLM in the discovery loop."""
    kind: AgentActionKind
    # For click/type/select/press: natural-language description of the target element
    target_description: Optional[str] = None
    # Preferred locator strategy emitted by the LLM (executor resolves it)
    locator_hint: Optional[LocatorStrategy] = None
    # Value to type, select, press, navigate URL, or wait duration ms
    value: Optional[str] = None
    # LLM's stated reasoning for this action (logged, never executed)
    reasoning: str = ""
    # For DONE / ESCALATE: summary message
    message: Optional[str] = None
