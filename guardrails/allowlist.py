"""
guardrails/allowlist.py
=======================
Explicit allowlist enforcement — checked before every action.

Design:
- Rules are loaded from guardrails/config/allowlist.yaml at init time.
- Each rule specifies a domain pattern, route patterns, and allowed action types.
- A URL that matches no rule is BLOCKED (default-deny).
- A URL that matches a rule but has no matching action type is BLOCKED.
- An empty allowed_actions list means ALL actions are blocked for that domain.

This is checked at two call sites:
  1. The discovery loop (agent/loop.py) before each LLM-driven action.
  2. The replay executor (replay/executor.py) before each step execution.
"""

from __future__ import annotations

import fnmatch
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import yaml

logger = logging.getLogger(__name__)

ALLOWLIST_CONFIG_PATH = Path(__file__).parent / "config" / "allowlist.yaml"


@dataclass
class AllowlistResult:
    """Result of an allowlist check."""
    blocked: bool
    reason: str
    matched_rule: Optional[str] = None


class AllowlistChecker:
    """
    Checks whether a (URL, action_type) pair is permitted by the allowlist config.

    Thread-safe for reads after construction (rules don't change at runtime).
    """

    def __init__(self, config_path: str | Path = ALLOWLIST_CONFIG_PATH):
        self._rules: list[dict] = []
        self._load(Path(config_path))

    def _load(self, path: Path) -> None:
        if not path.exists():
            logger.warning(f"Allowlist config not found at {path} — using default deny-all")
            return
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        self._rules = data.get("rules", [])
        logger.info(f"Loaded {len(self._rules)} allowlist rules from {path}")

    def check(self, url: str, action_type: str, target_url: Optional[str] = None) -> AllowlistResult:
        """
        Check whether the given URL and action type are permitted.

        Args:
            url: The current page URL.
            action_type: String action type (e.g. 'click', 'type', 'navigate').
            target_url: For navigate actions, the URL being navigated TO.
                        If provided, the target URL is checked instead of current URL.

        Returns:
            AllowlistResult with blocked=False if permitted, blocked=True with reason if not.
        """
        # For navigate actions, check the target URL not the current (which may be about:blank)
        check_url = target_url if (target_url and action_type == "navigate") else url

        # about:blank and empty URLs are start states — allow navigate to configured domains
        if not check_url or check_url in {"about:blank", ""}:
            if action_type == "navigate" and target_url:
                check_url = target_url
            elif not check_url:
                return AllowlistResult(
                    blocked=True,
                    reason=f"Empty URL for action '{action_type}'",
                )

        try:
            parsed = urlparse(check_url)
            domain = parsed.netloc.lower()
        except Exception:
            return AllowlistResult(
                blocked=True,
                reason=f"Could not parse URL: {check_url}",
            )

        # Find matching rule (first match wins)
        for rule in self._rules:
            rule_domain = rule.get("domain", "").lower()
            if not _domain_matches(domain, rule_domain):
                continue

            # Domain matched — check routes
            routes = rule.get("routes", ["*"])
            path = parsed.path or "/"
            route_matched = any(_route_matches(path, r) for r in routes)
            if not route_matched:
                continue

            # Route matched — check action type
            allowed = rule.get("allowed_actions", [])
            rule_desc = rule.get("description", rule_domain)

            if not allowed:
                msg = f"Domain '{domain}' is explicitly blocked (rule: '{rule_desc}')"
                logger.warning(f"ALLOWLIST BLOCK: {msg}")
                return AllowlistResult(blocked=True, reason=msg, matched_rule=rule_desc)

            if action_type not in allowed:
                msg = (
                    f"Action '{action_type}' not in allowed_actions for '{domain}' "
                    f"(rule: '{rule_desc}'). Allowed: {allowed}"
                )
                logger.warning(f"ALLOWLIST BLOCK: {msg}")
                return AllowlistResult(blocked=True, reason=msg, matched_rule=rule_desc)

            return AllowlistResult(
                blocked=False,
                reason=f"Permitted by rule: '{rule_desc}'",
                matched_rule=rule_desc,
            )

        # No rule matched — default deny
        msg = f"No allowlist rule matches domain '{domain}' (action: '{action_type}') — default deny"
        logger.warning(f"ALLOWLIST BLOCK: {msg}")
        return AllowlistResult(blocked=True, reason=msg)


# ---------------------------------------------------------------------------
# Pattern matching helpers
# ---------------------------------------------------------------------------


def _domain_matches(domain: str, pattern: str) -> bool:
    """
    Match a domain against a pattern that may include wildcards.

    Examples:
      "parabank.parasoft.com" matches "parabank.parasoft.com" ✓
      "sub.bank.com" matches "*.bank.com" ✓
      "bank.com" matches "*.bank.com" ✗ (wildcard requires at least one subdomain)
    """
    if not pattern:
        return False
    if pattern.startswith("*."):
        suffix = pattern[2:]  # strip "*."
        return domain.endswith(f".{suffix}")
    return domain == pattern


def _route_matches(path: str, pattern: str) -> bool:
    """
    Match a URL path against a route pattern.

    "*" matches everything. Supports fnmatch-style wildcards.
    """
    if pattern == "*":
        return True
    return fnmatch.fnmatch(path, pattern)
