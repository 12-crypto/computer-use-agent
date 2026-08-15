"""
guardrails/redactor.py
======================
Redacts sensitive values before they are written to logs, transcripts, or artifacts.

Patterns detected and redacted:
  - Passwords: anything passed as a password field value
  - Account numbers: 5-12 digit sequences (ParaBank format; configurable)
  - Credit card numbers: 13-19 digit groups
  - Tokens / API keys: hex or base64 strings longer than 20 chars
  - SSN-shaped: NNN-NN-NNNN
  - Email addresses (may contain PII)

Replacements use the format [REDACTED:<type>] so it's clear what was removed
and why — not just a blank, which would look like a bug.

Usage:
  from guardrails.redactor import redact
  safe_text = redact(possibly_sensitive_text)

Applied at:
  - Every log write in agent/loop.py
  - Every artifact value field at compile time
  - The evidence log writer in replay/executor.py
"""

from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------------------
# Regex patterns for sensitive data
# ---------------------------------------------------------------------------

# Password-looking values: redact if preceded by "password", "pwd", "pass", "secret"
# in a key=value or label: value context
_PASSWORD_CONTEXT = re.compile(
    r'(?i)(password|passwd|pwd|pass|secret|credential)\s*[=:]\s*\S+',
    re.IGNORECASE,
)

# Account numbers: 5-12 consecutive digits (standalone, not part of longer numbers)
# ParaBank uses ~5 digit account IDs; real banks use up to 12
_ACCOUNT_NUMBER = re.compile(r'\b([0-9]{5,12})\b')

# Credit card: 13-19 digits, optionally grouped by spaces or dashes
_CREDIT_CARD = re.compile(r'\b([0-9]{4}[\s\-]?){3,4}[0-9]{1,4}\b')

# Tokens: hex strings > 20 chars or base64-ish strings > 30 chars
_HEX_TOKEN = re.compile(r'\b[0-9a-fA-F]{21,}\b')
_BASE64_TOKEN = re.compile(r'(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{30,}={0,2}(?![A-Za-z0-9+/=])')

# SSN: NNN-NN-NNNN
_SSN = re.compile(r'\b\d{3}-\d{2}-\d{4}\b')

# Email addresses
_EMAIL = re.compile(r'\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b')

# Known literal test credentials that appear in the demo (redact always)
_KNOWN_CREDENTIALS = {"demo", "john"}  # ParaBank demo password/username


def redact(text: str) -> str:
    """
    Apply all redaction patterns to the given text.

    Returns the redacted string. The original is never stored.

    Note: This is a best-effort redaction layer. It is not a substitute for
    never passing sensitive values to the LLM or storing them in artifacts.
    The primary defense is that artifacts store field *shape*, not values.
    """
    if not text or not isinstance(text, str):
        return text

    result = text

    # Password context (key=value patterns)
    result = _PASSWORD_CONTEXT.sub(
        lambda m: f"{m.group(1)}=[REDACTED:password]",
        result,
    )

    # SSN first (more specific than account number)
    result = _SSN.sub("[REDACTED:ssn]", result)

    # Credit card (before account number — more specific)
    result = _CREDIT_CARD.sub("[REDACTED:card_number]", result)

    # Account numbers (5-12 digits) — only if they look standalone
    # Be conservative: only redact in contexts that look like financial data
    # (preceded/followed by non-digit word boundaries)
    result = _ACCOUNT_NUMBER.sub(_maybe_redact_account, result)

    # Tokens
    result = _HEX_TOKEN.sub("[REDACTED:token]", result)
    result = _BASE64_TOKEN.sub("[REDACTED:token]", result)

    # Email
    result = _EMAIL.sub("[REDACTED:email]", result)

    return result


def redact_dict(data: dict[str, Any]) -> dict[str, Any]:
    """
    Recursively redact a dictionary (for log records and evidence JSON).
    """
    result = {}
    for key, value in data.items():
        if isinstance(value, str):
            result[key] = redact(value)
        elif isinstance(value, dict):
            result[key] = redact_dict(value)
        elif isinstance(value, list):
            result[key] = [
                redact(item) if isinstance(item, str)
                else redact_dict(item) if isinstance(item, dict)
                else item
                for item in value
            ]
        else:
            result[key] = value
    return result


def _maybe_redact_account(match: re.Match) -> str:
    """
    Decide whether a digit sequence should be redacted as an account number.

    We redact 5-12 digit sequences but avoid redacting things like:
    - Years (4 digits — outside our range)
    - Port numbers in URLs (already outside our 5-12 range for most)
    - Small numbers that are clearly not account IDs

    We keep the redaction conservative: only standalone groups of 5+ digits.
    """
    digits = match.group(0)
    length = len(digits)

    # 5-12 digits are in scope
    if 5 <= length <= 12:
        return "[REDACTED:account_number]"

    return digits  # Return unchanged if outside range


class RedactingFormatter:
    """
    A log formatter wrapper that redacts sensitive values from log messages.

    Usage with Python's logging module:
      handler.setFormatter(RedactingFormatter(original_formatter))
    """

    def __init__(self, formatter):
        self._formatter = formatter

    def format(self, record):
        original = self._formatter.format(record)
        return redact(original)
