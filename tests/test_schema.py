"""
tests/test_schema.py
====================
Phase 1 acceptance tests for the artifact schema.

Verifies:
1. Both hand-written example artifacts validate cleanly.
2. ReplayResult variants are correct dataclass types.
3. Invalid artifacts are rejected with clear errors.
4. All enum values are correctly defined.
5. Locator fallback chain structure is enforced.
6. Checkpoint parameter validation is enforced.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from artifact.schema import (
    ActionType,
    AgentAction,
    AgentActionKind,
    ApprovalState,
    AppSignature,
    Artifact,
    BusinessOutcome,
    CheckpointCondition,
    CheckpointType,
    ErrorHandler,
    ErrorResponseClass,
    Failure,
    InputParam,
    LocatorStrategy,
    LocatorStrategyKind,
    OutputSpec,
    ParamType,
    ReplayResult,
    RiskLevel,
    Step,
    StepLocator,
    Success,
)

EXAMPLES_DIR = Path(__file__).parent.parent / "artifact" / "examples"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def load_example(name: str) -> dict:
    return json.loads((EXAMPLES_DIR / name).read_text())


def minimal_locator(kind: str = "role", role: str = "button", name: str = "Submit") -> dict:
    return {
        "primary": {"kind": kind, "role": role, "name": name},
        "fallbacks": [],
        "timeout_ms": 5000,
        "description": "test locator",
    }


def minimal_checkpoint(ctype: str = "text_present", text: str = "Done") -> dict:
    return {
        "type": ctype,
        "text": text,
        "timeout_ms": 3000,
        "description": "test checkpoint",
    }


# ---------------------------------------------------------------------------
# Phase 1 Acceptance: Example artifacts validate cleanly
# ---------------------------------------------------------------------------


class TestExampleArtifacts:
    def test_transfer_funds_validates(self):
        data = load_example("transfer_funds.json")
        artifact = Artifact.model_validate(data)
        assert artifact.capability_id == "transfer-funds"
        assert artifact.version == "1.0.0"
        assert artifact.approval_state == ApprovalState.APPROVED
        assert len(artifact.steps) == 10
        assert len(artifact.input_schema) == 3
        assert len(artifact.output_schema) == 2
        assert len(artifact.error_handlers) == 6

    def test_transfer_funds_input_schema(self):
        data = load_example("transfer_funds.json")
        artifact = Artifact.model_validate(data)
        input_names = {p.name for p in artifact.input_schema}
        assert input_names == {"from_account_id", "to_account_id", "amount"}

    def test_transfer_funds_has_irreversible_step(self):
        data = load_example("transfer_funds.json")
        artifact = Artifact.model_validate(data)
        irreversible = [s for s in artifact.steps if s.risk_level == RiskLevel.IRREVERSIBLE]
        assert len(irreversible) == 1
        assert irreversible[0].step_id == "step-010"

    def test_transfer_funds_all_steps_have_checkpoints(self):
        data = load_example("transfer_funds.json")
        artifact = Artifact.model_validate(data)
        for step in artifact.steps:
            assert step.checkpoint is not None, f"Step {step.step_id} missing checkpoint"

    def test_transfer_funds_error_handlers_cover_all_classes(self):
        data = load_example("transfer_funds.json")
        artifact = Artifact.model_validate(data)
        classes = {h.response_class for h in artifact.error_handlers}
        assert ErrorResponseClass.BUSINESS_OUTCOME in classes
        assert ErrorResponseClass.RECOVERABLE in classes
        assert ErrorResponseClass.HARD_FAILURE in classes

    def test_transfer_funds_primary_locator_is_role_or_label(self):
        """Primary locator should use semantic strategies, not raw CSS/XPath."""
        data = load_example("transfer_funds.json")
        artifact = Artifact.model_validate(data)
        semantic_kinds = {LocatorStrategyKind.ROLE, LocatorStrategyKind.LABEL,
                          LocatorStrategyKind.TEXT, LocatorStrategyKind.PLACEHOLDER}
        for step in artifact.steps:
            if step.locator:
                assert step.locator.primary.kind in semantic_kinds, (
                    f"Step {step.step_id} uses non-semantic primary locator: "
                    f"{step.locator.primary.kind}"
                )

    def test_account_lookup_validates(self):
        data = load_example("account_lookup.json")
        artifact = Artifact.model_validate(data)
        assert artifact.capability_id == "account-balance-lookup"
        assert len(artifact.steps) == 6
        assert len(artifact.input_schema) == 3
        assert len(artifact.output_schema) == 3

    def test_account_lookup_output_schema(self):
        data = load_example("account_lookup.json")
        artifact = Artifact.model_validate(data)
        output_names = {o.name for o in artifact.output_schema}
        assert output_names == {"account_balance", "account_type", "transaction_count"}

    def test_both_artifacts_share_app_signature(self):
        """Both capabilities target the same ParaBank app."""
        tf = Artifact.model_validate(load_example("transfer_funds.json"))
        al = Artifact.model_validate(load_example("account_lookup.json"))
        assert tf.app_signature.app_name == al.app_signature.app_name == "ParaBank"
        assert tf.app_signature.domain_pattern == al.app_signature.domain_pattern


# ---------------------------------------------------------------------------
# ReplayResult discriminated union
# ---------------------------------------------------------------------------


class TestReplayResult:
    def test_success_is_dataclass(self):
        result = Success(outputs={"confirmation_id": "TXN-12345"})
        assert isinstance(result, Success)
        assert result.outputs["confirmation_id"] == "TXN-12345"

    def test_business_outcome_is_dataclass(self):
        result = BusinessOutcome(kind="insufficient_funds", detail="Balance: $0.00")
        assert isinstance(result, BusinessOutcome)
        assert result.kind == "insufficient_funds"

    def test_failure_is_dataclass(self):
        result = Failure(
            step="step-010",
            expected="Transfer Complete!",
            observed="Page did not load",
            evidence_ref="/evidence/replay_error/step_010_screenshot.png",
        )
        assert isinstance(result, Failure)
        assert result.step == "step-010"

    def test_replay_result_union_exhaustive(self):
        """Verify all three variants type-check as ReplayResult."""
        results: list[ReplayResult] = [
            Success(outputs={}),
            BusinessOutcome(kind="test", detail="test"),
            Failure(step="s1", expected="x", observed="y", evidence_ref="path"),
        ]
        for r in results:
            assert isinstance(r, (Success, BusinessOutcome, Failure))

    def test_pattern_match_coverage(self):
        """Simulates the executor's result handler — exhaustive isinstance dispatch."""
        def handle(result: ReplayResult) -> str:
            if isinstance(result, Success):
                return f"ok:{len(result.outputs)}"
            elif isinstance(result, BusinessOutcome):
                return f"biz:{result.kind}"
            elif isinstance(result, Failure):
                return f"fail:{result.step}"
            else:
                raise AssertionError(f"Unhandled result type: {type(result)}")

        assert handle(Success(outputs={"a": 1})) == "ok:1"
        assert handle(BusinessOutcome(kind="k", detail="d")) == "biz:k"
        assert handle(Failure(step="s", expected="e", observed="o", evidence_ref="r")) == "fail:s"


# ---------------------------------------------------------------------------
# Schema validation — invalid inputs rejected
# ---------------------------------------------------------------------------


class TestSchemaValidation:
    def test_invalid_capability_id_rejected(self):
        data = load_example("transfer_funds.json")
        data["capability_id"] = "Transfer Funds!"  # spaces and special chars
        with pytest.raises(ValidationError):
            Artifact.model_validate(data)

    def test_invalid_version_rejected(self):
        data = load_example("transfer_funds.json")
        data["version"] = "v1.0"  # not semver
        with pytest.raises(ValidationError):
            Artifact.model_validate(data)

    def test_empty_steps_rejected(self):
        data = load_example("transfer_funds.json")
        data["steps"] = []
        with pytest.raises(ValidationError):
            Artifact.model_validate(data)

    def test_role_locator_without_role_rejected(self):
        with pytest.raises(ValidationError):
            LocatorStrategy(kind=LocatorStrategyKind.ROLE, name="Click me")

    def test_css_locator_without_selector_rejected(self):
        with pytest.raises(ValidationError):
            LocatorStrategy(kind=LocatorStrategyKind.CSS, name="something")

    def test_type_action_without_value_rejected(self):
        with pytest.raises(ValidationError):
            Step(
                action_type=ActionType.TYPE,
                locator=StepLocator(
                    primary=LocatorStrategy(kind=LocatorStrategyKind.ROLE, role="textbox", name="Input")
                ),
                value=None,  # missing!
                checkpoint=CheckpointCondition(type=CheckpointType.TEXT_PRESENT, text="ok"),
            )

    def test_navigate_without_url_rejected(self):
        with pytest.raises(ValidationError):
            Step(
                action_type=ActionType.NAVIGATE,
                locator=None,
                value=None,  # missing URL
                checkpoint=CheckpointCondition(type=CheckpointType.TEXT_PRESENT, text="ok"),
            )

    def test_text_present_checkpoint_without_text_rejected(self):
        with pytest.raises(ValidationError):
            CheckpointCondition(type=CheckpointType.TEXT_PRESENT)  # no text

    def test_url_matches_checkpoint_without_pattern_rejected(self):
        with pytest.raises(ValidationError):
            CheckpointCondition(type=CheckpointType.URL_MATCHES)  # no url_pattern

    def test_attribute_equals_checkpoint_requires_both_fields(self):
        with pytest.raises(ValidationError):
            CheckpointCondition(
                type=CheckpointType.ATTRIBUTE_EQUALS,
                attribute_name="value",
                # attribute_value missing
            )

    def test_duplicate_step_ids_rejected(self):
        data = load_example("transfer_funds.json")
        # Force duplicate step IDs
        data["steps"][1]["step_id"] = data["steps"][0]["step_id"]
        with pytest.raises(ValidationError):
            Artifact.model_validate(data)

    def test_invalid_input_param_name_rejected(self):
        with pytest.raises(ValidationError):
            InputParam(name="From Account", type=ParamType.STRING)  # spaces not allowed

    def test_invalid_regex_in_input_param_rejected(self):
        with pytest.raises(ValidationError):
            InputParam(name="amount", type=ParamType.CURRENCY, validation_pattern="[invalid")

    def test_semver_validation(self):
        data = load_example("transfer_funds.json")
        data["version"] = "1.0"
        with pytest.raises(ValidationError):
            Artifact.model_validate(data)


# ---------------------------------------------------------------------------
# AppSignature model
# ---------------------------------------------------------------------------


class TestAppSignature:
    def test_minimal_app_signature(self):
        sig = AppSignature(app_name="TestApp", domain_pattern="app.example.com")
        assert sig.app_name == "TestApp"
        assert sig.landmark_elements == []

    def test_app_signature_with_landmarks(self):
        sig = AppSignature(
            app_name="ParaBank",
            domain_pattern="parabank.parasoft.com",
            landmark_elements=["Customer Login", "Accounts Overview"],
        )
        assert len(sig.landmark_elements) == 2


# ---------------------------------------------------------------------------
# AgentAction (discovery loop types)
# ---------------------------------------------------------------------------


class TestAgentAction:
    def test_agent_action_click(self):
        action = AgentAction(
            kind=AgentActionKind.CLICK,
            target_description="Submit button",
            reasoning="The form is complete",
        )
        assert action.kind == AgentActionKind.CLICK

    def test_agent_action_done(self):
        action = AgentAction(
            kind=AgentActionKind.DONE,
            message="Transfer complete, confirmation visible",
            reasoning="Saw 'Transfer Complete!' heading on page",
        )
        assert action.kind == AgentActionKind.DONE
        assert action.message is not None
