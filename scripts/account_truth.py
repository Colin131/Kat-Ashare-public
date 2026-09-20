"""Account-truth policy helpers shared by infrastructure entry points."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


INTERNAL_LEDGER_MODE = "COLIN_CONFIRMED_INTERNAL_LEDGER"


class AccountTruthPolicyError(ValueError):
    """Raised when an explicit account-truth policy is malformed."""


def load_account_truth_policy(path: Path) -> dict[str, Any] | None:
    """Load an optional UTF-8 JSON policy; missing means legacy behavior."""
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise AccountTruthPolicyError(f"cannot read account truth policy: {exc}") from exc
    if not isinstance(payload, dict):
        raise AccountTruthPolicyError("account truth policy must be a JSON object")
    return payload


def validate_account_truth_policy(policy: dict[str, Any]) -> dict[str, Any]:
    """Validate the explicit internal-ledger policy and return it unchanged."""
    if policy.get("schema_version") != 1:
        raise AccountTruthPolicyError("account truth policy schema_version must be 1")
    mode = policy.get("mode")
    if mode != INTERNAL_LEDGER_MODE:
        raise AccountTruthPolicyError(f"unsupported account truth mode: {mode!r}")
    if policy.get("qmt_required") is not False:
        raise AccountTruthPolicyError("internal-ledger mode requires qmt_required=false")
    if policy.get("qmt_sync_enabled") is not False:
        raise AccountTruthPolicyError("internal-ledger mode requires qmt_sync_enabled=false")
    for field in ("effective_at_bj", "confirmed_by", "decision_ref", "baseline_ref"):
        if not isinstance(policy.get(field), str) or not policy[field].strip():
            raise AccountTruthPolicyError(f"account truth policy missing {field}")
    if policy.get("fill_source") != "COLIN_CONFIRMED":
        raise AccountTruthPolicyError("internal-ledger fill_source must be COLIN_CONFIRMED")
    if policy.get("direct_trading_enabled") is not False:
        raise AccountTruthPolicyError("internal-ledger policy must keep direct trading disabled")
    return policy


def internal_ledger_enabled(policy: dict[str, Any] | None) -> bool:
    """Return true only for a fully valid explicit internal-ledger policy."""
    if policy is None or policy.get("mode") != INTERNAL_LEDGER_MODE:
        return False
    validate_account_truth_policy(policy)
    return True


def policy_for_state_dir(state_dir: Path) -> dict[str, Any] | None:
    return load_account_truth_policy(state_dir / "account_truth_policy.json")
