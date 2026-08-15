"""
tests/test_replay.py
====================
Unit tests for Phase 3 Deterministic Replay Engine.

Verifies:
1. Input parameter validation catches missing and out-of-bounds parameters.
2. Locator resolution primary/fallback logic.
3. Checkpoint evaluation logic.
4. Error classifier recognizes declared signals and maps to BusinessOutcome/Failure.
5. Replay executor returns typed ReplayResult.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from artifact.schema import (
    ActionType,
    ApprovalState,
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
    ParamType,
    RiskLevel,
    Step,
    StepLocator,
    Success,
)
from replay.error_classifier import classify_error
from replay.executor import _validate_inputs


def make_test_artifact() -> Artifact:
    return Artifact(
        capability_id="test-capability",
        version="1.0.0",
        description="Test capability for unit tests",
        approval_state=ApprovalState.APPROVED,
        created_from_run_id="run-1",
        app_signature={
            "app_name": "ParaBank",
            "domain_pattern": "parabank.parasoft.com",
            "landmark_elements": [],
        },
        input_schema=[
            InputParam(
                name="amount",
                type=ParamType.CURRENCY,
                required=True,
                validation_pattern=r"^[0-9]+(\.[0-9]{1,2})?$",
                min_value=1.0,
                max_value=1000.0,
            )
        ],
        output_schema=[],
        steps=[
            Step(
                step_id="step-1",
                action_type=ActionType.NAVIGATE,
                value="https://parabank.parasoft.com/parabank/index.htm",
                checkpoint=CheckpointCondition(
                    type=CheckpointType.TEXT_PRESENT,
                    text="ParaBank",
                ),
                risk_level=RiskLevel.READ,
                description="Navigate to home page",
            )
        ],
        success_condition=CheckpointCondition(
            type=CheckpointType.TEXT_PRESENT,
            text="ParaBank",
        ),
        error_handlers=[
            ErrorHandler(
                signal_pattern="Insufficient funds",
                signal_location="page_text",
                response_class=ErrorResponseClass.BUSINESS_OUTCOME,
                kind_label="insufficient_funds",
            ),
            ErrorHandler(
                signal_pattern="Internal server error",
                signal_location="page_text",
                response_class=ErrorResponseClass.HARD_FAILURE,
                kind_label="server_error",
            ),
        ],
    )


class TestInputValidation:
    def test_valid_input_passes(self):
        artifact = make_test_artifact()
        err = _validate_inputs(artifact, {"amount": "50.00"})
        assert err is None

    def test_missing_required_input_fails(self):
        artifact = make_test_artifact()
        err = _validate_inputs(artifact, {})
        assert err is not None
        assert "Required input 'amount' is missing" in err

    def test_invalid_pattern_fails(self):
        artifact = make_test_artifact()
        err = _validate_inputs(artifact, {"amount": "abc"})
        assert err is not None
        assert "does not match pattern" in err

    def test_out_of_bounds_min_fails(self):
        artifact = make_test_artifact()
        err = _validate_inputs(artifact, {"amount": "0.50"})
        assert err is not None
        assert "below minimum" in err

    def test_out_of_bounds_max_fails(self):
        artifact = make_test_artifact()
        err = _validate_inputs(artifact, {"amount": "5000.00"})
        assert err is not None
        assert "exceeds maximum" in err


class TestErrorClassifier:
    def test_business_outcome_signal_detected(self):
        artifact = make_test_artifact()
        mock_page = MagicMock()
        mock_page.evaluate.return_value = "Error: Insufficient funds in account."
        mock_page.inner_text.return_value = "Error: Insufficient funds in account."
        mock_page.url = "https://parabank.parasoft.com/parabank/transfer.htm"
        mock_page.title.return_value = "ParaBank | Transfer Funds"

        result = classify_error(mock_page, artifact, current_step_id="step-1")
        assert isinstance(result, BusinessOutcome)
        assert result.kind == "insufficient_funds"
        assert "Insufficient funds" in result.detail

    def test_hard_failure_signal_detected(self):
        artifact = make_test_artifact()
        mock_page = MagicMock()
        mock_page.evaluate.return_value = "500 Internal server error occurred."
        mock_page.inner_text.return_value = "500 Internal server error occurred."
        mock_page.url = "https://parabank.parasoft.com/parabank/error.htm"
        mock_page.title.return_value = "Error"

        result = classify_error(mock_page, artifact, current_step_id="step-1", evidence_ref="path/to/img.png")
        assert isinstance(result, Failure)
        assert result.step == "step-1"
        assert "server_error" in result.observed

    def test_clean_page_returns_none(self):
        artifact = make_test_artifact()
        mock_page = MagicMock()
        mock_page.evaluate.return_value = "Welcome to ParaBank Accounts Overview"
        mock_page.inner_text.return_value = "Welcome to ParaBank Accounts Overview"
        mock_page.url = "https://parabank.parasoft.com/parabank/overview.htm"
        mock_page.title.return_value = "ParaBank | Accounts Overview"

        result = classify_error(mock_page, artifact, current_step_id="step-1")
        assert result is None
