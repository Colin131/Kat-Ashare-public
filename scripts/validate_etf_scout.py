from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
from typing import Any


ROOT = pathlib.Path(__file__).resolve().parents[1]
VALID_SLOTS = {"MIDDAY", "POST_CLOSE"}
VALID_STATUSES = {"SUCCESS", "EMPTY_SUCCESS", "DEGRADED"}
FORBIDDEN_KEYS = {
    "action", "side", "shares", "quantity", "limit_price", "order",
    "position_size", "stop", "stop_loss", "take_profit", "target_price",
}


def fail(message: str) -> None:
    raise ValueError(message)


def non_empty(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        fail(f"{context} must be a non-empty string")
    return value.strip()


def non_negative_int(value: Any, context: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        fail(f"{context} must be a non-negative integer")
    return value


def validate(path: pathlib.Path, root: pathlib.Path = ROOT) -> dict[str, Any]:
    path = path.resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        fail("schema_version must equal 1")
    trade_date = non_empty(data.get("trade_date"), "trade_date")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", trade_date):
        fail("trade_date must use YYYY-MM-DD")
    if data.get("run_slot") not in VALID_SLOTS:
        fail("run_slot must be MIDDAY or POST_CLOSE")
    non_empty(data.get("as_of_bj"), "as_of_bj")
    if data.get("status") not in VALID_STATUSES:
        fail("status is invalid")
    if data.get("selection_policy") != "ETF_SCOUT_MAX_10_SECURITIES_BEFORE_CIO":
        fail("selection_policy mismatch")

    source = data.get("source_snapshot")
    if not isinstance(source, dict):
        fail("source_snapshot must be an object")
    ref = non_empty(source.get("artifact"), "source_snapshot.artifact")
    source_path = (root / ref).resolve()
    try:
        source_path.relative_to(root.resolve())
    except ValueError:
        fail("source_snapshot.artifact escapes repository")
    if not source_path.is_file():
        fail("source_snapshot.artifact does not exist")
    expected_hash = non_empty(source.get("sha256"), "source_snapshot.sha256")
    actual_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
    if expected_hash != actual_hash:
        fail("source_snapshot.sha256 mismatch")
    snapshot = json.loads(source_path.read_text(encoding="utf-8"))
    snapshot_date = snapshot.get("trade_date") or snapshot.get("date")
    if snapshot_date is not None and snapshot_date != trade_date:
        fail("source snapshot date differs from trade_date")

    coverage = data.get("coverage")
    if not isinstance(coverage, dict):
        fail("coverage must be an object")
    counts = {
        key: non_negative_int(coverage.get(key), f"coverage.{key}")
        for key in (
            "full_universe_count", "eligible_passive_count",
            "evaluated_economic_group_count", "excluded_product_count",
        )
    }
    if counts["eligible_passive_count"] + counts["excluded_product_count"] > counts["full_universe_count"]:
        fail("coverage counts exceed full universe")
    if not isinstance(coverage.get("exclusion_distribution"), dict):
        fail("coverage.exclusion_distribution must be an object")

    candidates = data.get("candidates")
    if not isinstance(candidates, list):
        fail("candidates must be an array")
    if len(candidates) > 10:
        fail("ETF Scout may present at most 10 securities to CIO")
    seen_codes: set[str] = set()
    seen_ranks: set[int] = set()
    for index, item in enumerate(candidates):
        context = f"candidates[{index}]"
        if not isinstance(item, dict):
            fail(f"{context} must be an object")
        forbidden = FORBIDDEN_KEYS.intersection(item)
        if forbidden:
            fail(f"{context} contains decision/order fields: {sorted(forbidden)}")
        rank = item.get("rank")
        if not isinstance(rank, int) or isinstance(rank, bool) or rank < 1 or rank > 10:
            fail(f"{context}.rank must be an integer from 1 to 10")
        if rank in seen_ranks:
            fail("candidate ranks must be unique")
        seen_ranks.add(rank)
        code = non_empty(item.get("ts_code"), f"{context}.ts_code")
        if code in seen_codes:
            fail("candidate ts_code values must be unique")
        seen_codes.add(code)
        for key in (
            "name", "economic_hypothesis", "opportunity_thesis", "why_now",
            "representative_selection", "source_evidence", "data_status",
        ):
            non_empty(item.get(key), f"{context}.{key}")
        missing = item.get("missing_fields")
        if not isinstance(missing, list) or not all(isinstance(x, str) for x in missing):
            fail(f"{context}.missing_fields must be a string array")
    if not candidates and not non_empty(data.get("zero_candidate_reason"), "zero_candidate_reason"):
        fail("zero_candidate_reason is required when candidates is empty")
    if candidates and data.get("status") == "EMPTY_SUCCESS":
        fail("EMPTY_SUCCESS cannot contain candidates")
    if not candidates and data.get("status") == "SUCCESS":
        fail("SUCCESS must contain at least one candidate")
    if not isinstance(data.get("errors"), list):
        fail("errors must be an array")
    return {
        "status": "PASS",
        "trade_date": trade_date,
        "run_slot": data["run_slot"],
        "candidate_count": len(candidates),
        "maximum_candidate_count": 10,
        "source_snapshot": ref,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate ETF Scout CIO-input artifact")
    parser.add_argument("artifact", type=pathlib.Path)
    args = parser.parse_args()
    try:
        result = validate(args.artifact)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        print(f"ETF_SCOUT_VALIDATION_FAILED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
