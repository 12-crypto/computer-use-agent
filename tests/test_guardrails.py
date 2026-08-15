"""
tests/test_guardrails.py
========================
Phase 4 acceptance tests for the guardrails layer.

Verifies:
1. Allowlist blocks out-of-allowlist actions with logged reason.
2. Allowlist permits in-allowlist actions.
3. Risk classifier correctly identifies READ / WRITE / IRREVERSIBLE.
4. Risk gate blocks IRREVERSIBLE without approval.
5. Risk gate permits IRREVERSIBLE with approval.
6. Redactor strips account numbers, passwords, tokens, SSNs, emails.
7. redact_dict recursively redacts nested structures.
"""

from __future__ import annotations

import io
import logging
import re

import pytest

from artifact.schema import ActionType, RiskLevel, Step, StepLocator, LocatorStrategy, LocatorStrategyKind, CheckpointCondition, CheckpointType
from guardrails.allowlist import AllowlistChecker, _domain_matches, _route_matches
from guardrails.redactor import redact, redact_dict
from guardrails.risk_classifier import RiskClassifier, classify_action_type


# ---------------------------------------------------------------------------
# Allowlist tests
# ---------------------------------------------------------------------------


class TestAllowlist:
    def setup_method(self):
        self.checker = AllowlistChecker()  # Loads default config

    def test_parabank_navigate_permitted(self):
        result = self.checker.check(
            url="https://parabank.parasoft.com/parabank/transfer.htm",
            action_type="navigate",
        )
        assert not result.blocked, f"Expected permitted but got: {result.reason}"

    def test_parabank_click_permitted(self):
        result = self.checker.check(
            url="https://parabank.parasoft.com/parabank/index.htm",
            action_type="click",
        )
        assert not result.blocked

    def test_parabank_type_permitted(self):
        result = self.checker.check(
            url="https://parabank.parasoft.com/parabank/login.htm",
            action_type="type",
        )
        assert not result.blocked

    def test_out_of_allowlist_domain_blocked(self):
        """Domain not in allowlist → default deny."""
        result = self.checker.check(
            url="https://evil-site.example.com/phish",
            action_type="click",
        )
        assert result.blocked
        assert "default deny" in result.reason.lower() or "no allowlist rule" in result.reason.lower()

    def test_production_bank_domain_blocked(self):
        result = self.checker.check(
            url="https://www.chase.com/personal/banking",
            action_type="click",
        )
        assert result.blocked
        # The reason should mention the domain or explicit block
        assert result.blocked

    def test_block_logs_reason(self, caplog):
        with caplog.at_level(logging.WARNING, logger="guardrails.allowlist"):
            result = self.checker.check(
                url="https://evil-site.example.com/phish",
                action_type="click",
            )
        assert result.blocked
        # Warning should have been logged
        assert any("ALLOWLIST BLOCK" in record.message or "deny" in record.message.lower()
                   for record in caplog.records)

    def test_blocked_action_has_clear_reason(self):
        result = self.checker.check(
            url="https://unknown-domain.io/page",
            action_type="navigate",
        )
        assert result.blocked
        assert len(result.reason) > 10  # Must have a real reason string

    def test_domain_matches_exact(self):
        assert _domain_matches("parabank.parasoft.com", "parabank.parasoft.com")
        assert not _domain_matches("other.parasoft.com", "parabank.parasoft.com")

    def test_domain_matches_wildcard(self):
        assert _domain_matches("sub.bank.com", "*.bank.com")
        assert not _domain_matches("bank.com", "*.bank.com")  # No subdomain

    def test_route_matches_wildcard(self):
        assert _route_matches("/any/path", "*")
        assert _route_matches("/transfer.htm", "*")

    def test_route_matches_pattern(self):
        assert _route_matches("/transfer.htm", "/transfer*")
        assert not _route_matches("/login.htm", "/transfer*")


# ---------------------------------------------------------------------------
# Risk classifier tests
# ---------------------------------------------------------------------------


def make_step(
    action_type: ActionType,
    description: str = "test step",
    risk_level: RiskLevel = RiskLevel.WRITE,
    locator_name: str = "Submit",
) -> Step:
    """Helper to create minimal Steps for testing."""
    checkpoint = CheckpointCondition(
        type=CheckpointType.TEXT_PRESENT,
        text="ok",
        timeout_ms=1000,
    )
    locator = None
    if action_type not in {ActionType.NAVIGATE, ActionType.WAIT, ActionType.ASSERT}:
        locator = StepLocator(
            primary=LocatorStrategy(
                kind=LocatorStrategyKind.ROLE,
                role="button",
                name=locator_name,
            ),
            fallbacks=[],
        )
    value = None
    if action_type == ActionType.TYPE:
        value = "test_value"
    elif action_type == ActionType.NAVIGATE:
        value = "https://parabank.parasoft.com/"
    elif action_type == ActionType.PRESS:
        value = "Enter"
    return Step(
        action_type=action_type,
        locator=locator,
        value=value,
        checkpoint=checkpoint,
        risk_level=risk_level,
        description=description,
    )


class TestRiskClassifier:
    def setup_method(self):
        self.classifier = RiskClassifier()

    def test_navigate_is_read(self):
        step = make_step(ActionType.NAVIGATE, risk_level=RiskLevel.READ)
        assert self.classifier.classify(step) == RiskLevel.READ

    def test_assert_is_read(self):
        step = make_step(ActionType.ASSERT, risk_level=RiskLevel.READ)
        assert self.classifier.classify(step) == RiskLevel.READ

    def test_extract_is_read(self):
        step = make_step(ActionType.EXTRACT, risk_level=RiskLevel.READ)
        assert self.classifier.classify(step) == RiskLevel.READ

    def test_type_is_write(self):
        step = make_step(ActionType.TYPE)
        assert self.classifier.classify(step) == RiskLevel.WRITE

    def test_select_is_write(self):
        step = make_step(ActionType.SELECT, risk_level=RiskLevel.WRITE)
        assert self.classifier.classify(step) == RiskLevel.WRITE

    def test_click_non_submit_is_write(self):
        step = make_step(ActionType.CLICK, description="Click navigation link", locator_name="Accounts")
        assert self.classifier.classify(step) == RiskLevel.WRITE

    def test_click_transfer_is_irreversible(self):
        """A click on a 'Transfer' button should be IRREVERSIBLE."""
        step = make_step(ActionType.CLICK, description="Submit the transfer form", locator_name="Transfer")
        assert self.classifier.classify(step) == RiskLevel.IRREVERSIBLE

    def test_explicit_irreversible_preserved(self):
        """Explicit risk_level=IRREVERSIBLE in artifact is always respected."""
        step = make_step(ActionType.CLICK, description="Log In button", risk_level=RiskLevel.IRREVERSIBLE)
        assert self.classifier.classify(step) == RiskLevel.IRREVERSIBLE

    def test_risk_gate_read_always_passes(self):
        step = make_step(ActionType.NAVIGATE, risk_level=RiskLevel.READ)
        result = self.classifier.gate(step, human_approved=False)
        assert not result.blocked

    def test_risk_gate_write_always_passes(self):
        step = make_step(ActionType.TYPE)
        result = self.classifier.gate(step, human_approved=False)
        assert not result.blocked

    def test_risk_gate_irreversible_blocked_without_approval(self):
        step = make_step(ActionType.CLICK, description="Transfer submit", risk_level=RiskLevel.IRREVERSIBLE)
        result = self.classifier.gate(step, human_approved=False, allow_unattended_irreversible=False)
        assert result.blocked
        assert result.requires_approval

    def test_risk_gate_irreversible_allowed_with_approval(self):
        step = make_step(ActionType.CLICK, description="Transfer submit", risk_level=RiskLevel.IRREVERSIBLE)
        result = self.classifier.gate(step, human_approved=True)
        assert not result.blocked

    def test_risk_gate_irreversible_allowed_with_override(self):
        step = make_step(ActionType.CLICK, description="Transfer submit", risk_level=RiskLevel.IRREVERSIBLE)
        result = self.classifier.gate(step, human_approved=False, allow_unattended_irreversible=True)
        assert not result.blocked

    def test_risk_gate_block_has_reason(self):
        step = make_step(ActionType.CLICK, description="Pay now", risk_level=RiskLevel.IRREVERSIBLE)
        result = self.classifier.gate(step, human_approved=False, allow_unattended_irreversible=False)
        assert result.blocked
        assert len(result.reason) > 20  # Must have a substantive reason

    def test_classify_action_type_helper(self):
        assert classify_action_type("navigate") == RiskLevel.READ
        assert classify_action_type("extract") == RiskLevel.READ
        assert classify_action_type("type") == RiskLevel.WRITE
        assert classify_action_type("click") == RiskLevel.WRITE  # Default write for string-based


# ---------------------------------------------------------------------------
# Redactor tests
# ---------------------------------------------------------------------------


class TestRedactor:
    def test_plain_text_unchanged(self):
        text = "Transfer Complete! Your transfer was successful."
        assert redact(text) == text

    def test_ssn_redacted(self):
        text = "SSN: 123-45-6789 in record"
        result = redact(text)
        assert "123-45-6789" not in result
        assert "[REDACTED:ssn]" in result

    def test_email_redacted(self):
        text = "Contact user@example.com for support"
        result = redact(text)
        assert "user@example.com" not in result
        assert "[REDACTED:email]" in result

    def test_account_number_5_digits_redacted(self):
        text = "Account 12345 has a balance"
        result = redact(text)
        assert "12345" not in result
        assert "[REDACTED:account_number]" in result

    def test_account_number_10_digits_redacted(self):
        text = "Account 1234567890 is invalid"
        result = redact(text)
        assert "1234567890" not in result
        assert "[REDACTED:account_number]" in result

    def test_short_number_not_redacted(self):
        """4-digit numbers should NOT be redacted (could be year, port, etc.)"""
        text = "Year 2024 and port 8080"
        result = redact(text)
        # Should NOT be redacted (4 digits is below our threshold of 5)
        assert "2024" in result
        assert "8080" in result

    def test_password_context_redacted(self):
        text = "password=mysecretpassword123"
        result = redact(text)
        assert "mysecretpassword123" not in result

    def test_hex_token_redacted(self):
        text = "Token: abc123def456789012345 is invalid"
        result = redact(text)
        assert "abc123def456789012345" not in result
        assert "[REDACTED:token]" in result

    def test_empty_string_unchanged(self):
        assert redact("") == ""

    def test_none_handled(self):
        # Should not raise
        result = redact(None)
        assert result is None

    def test_non_string_handled(self):
        result = redact(42)
        assert result == 42

    def test_redact_dict_strings(self):
        data = {
            "message": "Transfer account 12345 complete",
            "amount": 50.0,
        }
        result = redact_dict(data)
        assert "12345" not in result["message"]
        assert result["amount"] == 50.0  # Non-string unchanged

    def test_redact_dict_nested(self):
        data = {
            "user": {
                "email": "test@example.com",
                "account": "98765",
            },
            "status": "ok",
        }
        result = redact_dict(data)
        assert "test@example.com" not in result["user"]["email"]
        assert "98765" not in result["user"]["account"]
        assert result["status"] == "ok"

    def test_redact_dict_list_items(self):
        data = {
            "accounts": ["12345", "67890"],
        }
        result = redact_dict(data)
        for item in result["accounts"]:
            assert "12345" not in item
            assert "67890" not in item

    def test_multiple_patterns_in_one_string(self):
        text = "SSN 123-45-6789 email user@test.com account 98765"
        result = redact(text)
        assert "123-45-6789" not in result
        assert "user@test.com" not in result
        assert "98765" not in result

    def test_parabank_url_not_redacted(self):
        """URLs should not be redacted (port numbers, paths are not PII)."""
        text = "Navigated to https://parabank.parasoft.com/parabank/transfer.htm"
        result = redact(text)
        # The URL itself should not be mangled
        assert "parabank.parasoft.com" in result
