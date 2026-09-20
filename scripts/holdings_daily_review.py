#!/usr/bin/env python3
"""Build a read-only holdings checklist and validate daily per-security reviews.

The module deliberately does not create manifests, research artifacts, orders, or
portfolio decisions.  ``list`` prints the current non-zero internal-ledger
holdings.  ``validate`` fail-closes the daily review protocol against a fresh
read of that ledger.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any


BJ = timezone(timedelta(hours=8))
SCHEMA_VERSION = 1
ITEM_STATUSES = {"COMPLETE", "DATA_PENDING", "REUNDERWRITE_REQUIRED", "FAILED"}
CALENDAR_STATUSES = {"TRADING_DAY", "NON_TRADING_DAY", "UNKNOWN"}
PRICE_STATUSES = {"AVAILABLE", "SUSPENDED", "UNAVAILABLE"}
ASSESSMENTS = {"SUPPORTED", "CHALLENGED", "INSUFFICIENT_EVIDENCE"}
OVERALL_STATUSES = {
    "FULLY_COMPLETE",
    "INCOMPLETE_DATA_PENDING",
    "INCOMPLETE_REUNDERWRITE_REQUIRED",
    "INCOMPLETE_FAILED",
    "INCOMPLETE_MULTIPLE",
    "INCOMPLETE_CALENDAR_UNKNOWN",
    "INCOMPLETE_PRICE_ANCHOR",
    "INCOMPLETE_HOLDINGS_CHANGED",
}
SYMBOL_RE = re.compile(r"^[0-9A-Za-z_.-]+$")
EV_TOLERANCE_PCT = 1e-4


class ContractError(ValueError):
    """A review artifact violates the machine-readable contract."""


def _fail(message: str) -> None:
    raise ContractError(message)


def _object(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{context} must be an object")
    return value


def _array(value: Any, context: str) -> list[Any]:
    if not isinstance(value, list):
        _fail(f"{context} must be an array")
    return value


def _required(mapping: dict[str, Any], key: str, context: str) -> Any:
    if key not in mapping:
        _fail(f"{context} missing required field: {key}")
    return mapping[key]


def _text(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(f"{context} must be a non-empty string")
    return value.strip()


def _number(value: Any, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(f"{context} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        _fail(f"{context} must be a finite number")
    return result


def _aware_datetime(value: Any, context: str) -> datetime:
    raw = _text(value, context)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        _fail(f"{context} must be a valid ISO datetime")
    if parsed.tzinfo is None:
        _fail(f"{context} must include timezone")
    return parsed


def _iso_date(value: Any, context: str) -> date:
    raw = _text(value, context)
    try:
        return date.fromisoformat(raw)
    except ValueError:
        _fail(f"{context} must be an ISO date")


def _json(path: Path, context: str) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return _object(json.load(handle), context)
    except FileNotFoundError:
        _fail(f"{context} does not exist: {path}")
    except json.JSONDecodeError as exc:
        _fail(f"{context} is not valid JSON: {exc}")
    except UnicodeDecodeError as exc:
        _fail(f"{context} is not UTF-8: {exc}")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _shares(value: Any, context: str) -> int | float:
    amount = _number(value, context)
    if amount == 0:
        _fail(f"{context} must be non-zero")
    if amount.is_integer():
        return int(amount)
    return amount


def _position_product_type(position: dict[str, Any]) -> str:
    for key in ("product_type", "asset_class", "instrument_type", "security_type"):
        value = position.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    symbol = str(position.get("symbol", "")).upper()
    name = str(position.get("name", "")).upper()
    code, _, exchange = symbol.partition(".")
    if "ETF" in name:
        return "ETF"
    if "LOF" in name or "基金" in name:
        return "FUND"
    if exchange == "SH" and code.startswith(("110", "111", "113")):
        return "CONVERTIBLE_BOND"
    if exchange == "SZ" and code.startswith(("123", "127", "128")):
        return "CONVERTIBLE_BOND"
    if exchange == "SH" and code.startswith(("51", "52", "56", "58")):
        return "EXCHANGE_TRADED_FUND"
    if exchange == "SZ" and code.startswith(("15", "16")):
        return "EXCHANGE_TRADED_FUND"
    if exchange in {"SH", "SZ", "BJ"}:
        return "A_SHARE"
    return "UNKNOWN"


def load_holdings_snapshot(positions_path: Path, observed_at_bj: datetime | None = None) -> dict[str, Any]:
    """Read the internal ledger once and return its complete non-zero set."""

    positions_path = positions_path.resolve()
    data = _json(positions_path, "positions ledger")
    raw_positions = _array(_required(data, "positions", "positions ledger"), "positions ledger.positions")
    holdings: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_positions):
        position = _object(raw, f"positions[{index}]")
        value = position.get("shares", 0)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _fail(f"positions[{index}].shares must be numeric")
        if not math.isfinite(float(value)):
            _fail(f"positions[{index}].shares must be finite")
        if float(value) == 0:
            continue
        symbol = _text(position.get("symbol"), f"positions[{index}].symbol")
        if not SYMBOL_RE.fullmatch(symbol):
            _fail(f"positions[{index}].symbol is unsafe: {symbol!r}")
        if symbol in seen:
            _fail(f"duplicate non-zero holding symbol: {symbol}")
        seen.add(symbol)
        holdings.append(
            {
                "symbol": symbol,
                "name": _text(position.get("name"), f"positions[{index}].name"),
                "shares": _shares(value, f"positions[{index}].shares"),
                "product_type": _position_product_type(position),
            }
        )

    holdings.sort(key=lambda item: item["symbol"])
    observed = observed_at_bj or datetime.now(BJ)
    if observed.tzinfo is None:
        _fail("observed_at_bj must include timezone")
    ledger_as_of = _text(data.get("as_of"), "positions ledger.as_of")
    return {
        "schema_version": SCHEMA_VERSION,
        "positions_ref": positions_path.as_posix(),
        "ledger_as_of": ledger_as_of,
        "observed_at_bj": observed.astimezone(BJ).isoformat(timespec="seconds"),
        "file_sha256": _file_sha256(positions_path),
        "active_positions_sha256": _canonical_sha256(holdings),
        "active_position_count": len(holdings),
        "positions": holdings,
    }


def _same_number(left: Any, right: Any) -> bool:
    try:
        return math.isclose(_number(left, "quantity"), _number(right, "quantity"), abs_tol=1e-9)
    except ContractError:
        return False


def _non_empty_strings(value: Any, context: str, *, allow_empty: bool = False) -> list[str]:
    items = _array(value, context)
    if not items and not allow_empty:
        _fail(f"{context} must not be empty")
    result: list[str] = []
    for index, item in enumerate(items):
        result.append(_text(item, f"{context}[{index}]"))
    return result


def _safe_child(base: Path, relative: Any, context: str) -> Path:
    raw = _text(relative, context)
    candidate = Path(raw)
    if candidate.is_absolute():
        _fail(f"{context} must be relative")
    resolved = (base / candidate).resolve()
    try:
        resolved.relative_to(base.resolve())
    except ValueError:
        _fail(f"{context} escapes review directory")
    return resolved


def _validate_missing_data(review: dict[str, Any], context: str) -> None:
    missing = _object(_required(review, "missing_data", context), f"{context}.missing_data")
    _non_empty_strings(
        _required(missing, "missing_fields", f"{context}.missing_data"),
        f"{context}.missing_data.missing_fields",
    )
    _text(_required(missing, "owner", f"{context}.missing_data"), f"{context}.missing_data.owner")
    next_fetch = _object(
        _required(missing, "next_fetch", f"{context}.missing_data"),
        f"{context}.missing_data.next_fetch",
    )
    _aware_datetime(
        _required(next_fetch, "at_bj", f"{context}.missing_data.next_fetch"),
        f"{context}.missing_data.next_fetch.at_bj",
    )
    _text(
        _required(next_fetch, "action", f"{context}.missing_data.next_fetch"),
        f"{context}.missing_data.next_fetch.action",
    )
    attempts = _array(
        _required(missing, "source_attempts", f"{context}.missing_data"),
        f"{context}.missing_data.source_attempts",
    )
    kinds: set[str] = set()
    for index, raw in enumerate(attempts):
        attempt = _object(raw, f"{context}.missing_data.source_attempts[{index}]")
        kind = _text(attempt.get("kind"), f"{context}.missing_data.source_attempts[{index}].kind")
        if kind not in {"PRIMARY", "FALLBACK"}:
            _fail(f"{context}.missing_data source attempt kind must be PRIMARY or FALLBACK")
        kinds.add(kind)
        _text(attempt.get("source"), f"{context}.missing_data.source_attempts[{index}].source")
        _aware_datetime(
            attempt.get("attempted_at_bj"),
            f"{context}.missing_data.source_attempts[{index}].attempted_at_bj",
        )
        _text(attempt.get("outcome"), f"{context}.missing_data.source_attempts[{index}].outcome")
    if kinds != {"PRIMARY", "FALLBACK"}:
        _fail(f"{context}.missing_data must record both PRIMARY and FALLBACK attempts")


def _validate_scenario_analysis(review: dict[str, Any], status: str, context: str) -> str:
    analysis = _object(
        _required(review, "scenario_analysis", context), f"{context}.scenario_analysis"
    )
    analysis_status = _text(
        _required(analysis, "status", f"{context}.scenario_analysis"),
        f"{context}.scenario_analysis.status",
    )
    if analysis_status not in {"KNOWN", "UNKNOWN"}:
        _fail(f"{context}.scenario_analysis.status must be KNOWN or UNKNOWN")
    scenarios = _array(
        _required(analysis, "scenarios", f"{context}.scenario_analysis"),
        f"{context}.scenario_analysis.scenarios",
    )
    if analysis_status == "UNKNOWN":
        _text(analysis.get("unknown_reason"), f"{context}.scenario_analysis.unknown_reason")
        if scenarios:
            _fail(f"{context}.scenario_analysis UNKNOWN must not contain numeric scenarios")
        for field in ("cost_return_pct", "expected_return_after_cost_pct"):
            if analysis.get(field) is not None:
                _fail(f"{context}.scenario_analysis UNKNOWN must keep {field} null")
        if status == "COMPLETE":
            _fail(f"{context} cannot be COMPLETE with UNKNOWN scenario analysis")
        return analysis_status

    if len(scenarios) < 2:
        _fail(f"{context}.scenario_analysis KNOWN requires at least two scenarios")
    probability_sum = 0.0
    weighted_return = 0.0
    names: set[str] = set()
    for index, raw in enumerate(scenarios):
        scenario = _object(raw, f"{context}.scenario_analysis.scenarios[{index}]")
        name = _text(scenario.get("name"), f"{context}.scenario_analysis.scenarios[{index}].name")
        if name in names:
            _fail(f"{context}.scenario_analysis has duplicate scenario name: {name}")
        names.add(name)
        probability = _number(
            scenario.get("probability"),
            f"{context}.scenario_analysis.scenarios[{index}].probability",
        )
        if probability < 0 or probability > 1:
            _fail(f"{context}.scenario probability must be between 0 and 1")
        total_return = _number(
            scenario.get("total_return_pct"),
            f"{context}.scenario_analysis.scenarios[{index}].total_return_pct",
        )
        probability_sum += probability
        weighted_return += probability * total_return
    if not math.isclose(probability_sum, 1.0, abs_tol=1e-6):
        _fail(f"{context}.scenario probabilities sum to {probability_sum}, not 1")
    cost = _number(analysis.get("cost_return_pct"), f"{context}.scenario_analysis.cost_return_pct")
    if cost < 0:
        _fail(f"{context}.scenario_analysis.cost_return_pct must be non-negative")
    claimed = _number(
        analysis.get("expected_return_after_cost_pct"),
        f"{context}.scenario_analysis.expected_return_after_cost_pct",
    )
    calculated = weighted_return - cost
    if not math.isclose(claimed, calculated, abs_tol=EV_TOLERANCE_PCT):
        _fail(
            f"{context}.scenario EV mismatch: claimed {claimed}, calculated {calculated} "
            "as sum(probability * total_return_pct) - cost_return_pct"
        )
    return analysis_status


def _validate_complete_content(review: dict[str, Any], context: str) -> None:
    _text(review.get("remaining_horizon"), f"{context}.remaining_horizon")

    risks = _array(review.get("risk_measurement"), f"{context}.risk_measurement")
    if not risks:
        _fail(f"{context}.risk_measurement must not be empty for COMPLETE")
    risk_kinds: set[str] = set()
    for index, raw in enumerate(risks):
        risk = _object(raw, f"{context}.risk_measurement[{index}]")
        kind = _text(risk.get("kind"), f"{context}.risk_measurement[{index}].kind")
        if kind not in {"NORMAL_PROTECTION", "STRESS"}:
            _fail(
                f"{context}.risk_measurement[{index}].kind must be "
                "NORMAL_PROTECTION or STRESS"
            )
        risk_kinds.add(kind)
        has_loss = risk.get("loss_pct") is not None
        has_reason = isinstance(risk.get("not_applicable_reason"), str) and bool(
            risk["not_applicable_reason"].strip()
        )
        if has_loss == has_reason:
            _fail(
                f"{context}.risk_measurement[{index}] requires exactly one of "
                "loss_pct or not_applicable_reason"
            )
        if has_loss and _number(
            risk.get("loss_pct"), f"{context}.risk_measurement[{index}].loss_pct"
        ) < 0:
            _fail(f"{context}.risk_measurement[{index}].loss_pct must be non-negative")
    if risk_kinds != {"NORMAL_PROTECTION", "STRESS"}:
        _fail(f"{context}.risk_measurement must separately cover normal protection and stress")

    comparators = _array(review.get("comparators"), f"{context}.comparators")
    if not comparators:
        _fail(f"{context}.comparators must not be empty for COMPLETE")
    for index, raw in enumerate(comparators):
        comparator = _object(raw, f"{context}.comparators[{index}]")
        not_applicable = comparator.get("not_applicable_reason")
        if isinstance(not_applicable, str) and not_applicable.strip():
            continue
        _text(comparator.get("name"), f"{context}.comparators[{index}].name")
        _text(comparator.get("horizon"), f"{context}.comparators[{index}].horizon")
        _aware_datetime(
            comparator.get("as_of_bj"), f"{context}.comparators[{index}].as_of_bj"
        )
        _number(
            comparator.get("net_return_pct"),
            f"{context}.comparators[{index}].net_return_pct",
        )


@dataclass(frozen=True)
class ReviewResult:
    symbol: str
    status: str
    price_complete: bool


def _validate_review(
    review_path: Path,
    markdown_path: Path,
    item: dict[str, Any],
    holding: dict[str, Any],
    ledger_as_of: str,
    review_date: date,
    calendar: dict[str, Any],
    manifest_started_at: datetime,
    manifest_completed_at: datetime | None,
    validation_now_bj: datetime,
) -> ReviewResult:
    symbol = holding["symbol"]
    context = f"review[{symbol}]"
    review = _json(review_path, context)
    if review.get("schema_version") != SCHEMA_VERSION:
        _fail(f"{context}.schema_version must be {SCHEMA_VERSION}")
    if _iso_date(review.get("review_date"), f"{context}.review_date") != review_date:
        _fail(f"{context}.review_date does not match manifest")
    if _text(review.get("symbol"), f"{context}.symbol") != symbol:
        _fail(f"{context}.symbol does not match directory/manifest")
    if _text(review.get("name"), f"{context}.name") != holding["name"]:
        _fail(f"{context}.name does not match ledger snapshot")
    if not _same_number(review.get("shares"), holding["shares"]):
        _fail(f"{context}.shares does not match ledger snapshot")
    if _text(review.get("ledger_as_of"), f"{context}.ledger_as_of") != ledger_as_of:
        _fail(f"{context}.ledger_as_of does not match manifest ledger snapshot")
    if _text(review.get("product_type"), f"{context}.product_type") != holding["product_type"]:
        _fail(f"{context}.product_type does not match ledger snapshot")
    task_id = _text(review.get("task_id"), f"{context}.task_id")
    agent_id = _text(review.get("agent_id"), f"{context}.agent_id")
    if task_id != item["task_id"] or agent_id != item["agent_id"]:
        _fail(f"{context} task_id/agent_id does not match manifest item")
    status = _text(review.get("status"), f"{context}.status")
    if status != item["status"]:
        _fail(f"{context}.status does not match manifest item")
    fact_cutoff = _aware_datetime(review.get("fact_cutoff_bj"), f"{context}.fact_cutoff_bj")
    completed_at = _aware_datetime(review.get("completed_at_bj"), f"{context}.completed_at_bj")
    if fact_cutoff < manifest_started_at or completed_at < fact_cutoff:
        _fail(f"{context} time order must be manifest start <= fact cutoff <= review completion")
    if manifest_completed_at is not None and completed_at > manifest_completed_at:
        _fail(f"{context}.completed_at_bj cannot be later than manifest.completed_at_bj")
    if fact_cutoff > validation_now_bj or completed_at > validation_now_bj:
        _fail(f"{context} fact cutoff and completion cannot be in the future")

    fact_date_bj = fact_cutoff.astimezone(BJ).date()
    completed_date_bj = completed_at.astimezone(BJ).date()
    next_date = review_date + timedelta(days=1)
    if fact_date_bj > next_date or completed_date_bj > next_date:
        _fail(f"{context} may cross midnight only into the next Beijing date")
    crossed_midnight = fact_date_bj != review_date or completed_date_bj != review_date
    if crossed_midnight:
        if review.get("late_completion") is not True:
            _fail(f"{context} cross-midnight review requires late_completion=true")
        note = _text(review.get("late_completion_note"), f"{context}.late_completion_note")
        if review_date.isoformat() not in note or completed_date_bj.isoformat() not in note:
            _fail(
                f"{context}.late_completion_note must state planned review date "
                "and actual completion date"
            )
    elif "late_completion" in review and not isinstance(review["late_completion"], bool):
        _fail(f"{context}.late_completion must be boolean when present")

    markdown_ref = _text(review.get("markdown_ref"), f"{context}.markdown_ref")
    if markdown_ref != "review.md":
        _fail(f"{context}.markdown_ref must be review.md in the same directory")
    if review_path.parent.resolve() != markdown_path.parent.resolve():
        _fail(f"{context} JSON and Markdown must be in the same security directory")
    if (review_path.parent / markdown_ref).resolve() != markdown_path.resolve():
        _fail(f"{context}.markdown_ref does not match manifest review_md")
    if not markdown_path.is_file():
        _fail(f"{context} Markdown does not exist: {markdown_path}")
    try:
        markdown = markdown_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        _fail(f"{context} Markdown is not UTF-8: {exc}")
    if not markdown.strip():
        _fail(f"{context} Markdown is empty")

    model = _object(review.get("model_lineage"), f"{context}.model_lineage")
    model_status = _text(model.get("status"), f"{context}.model_lineage.status")
    if model_status not in {"RESOLVED", "UNRESOLVED"}:
        _fail(f"{context}.model_lineage.status must be RESOLVED or UNRESOLVED")
    active_model_refs = _non_empty_strings(
        model.get("active_model_refs", []),
        f"{context}.model_lineage.active_model_refs",
        allow_empty=True,
    )
    if model_status == "RESOLVED" and not active_model_refs:
        _fail(f"{context}.model_lineage RESOLVED requires active_model_refs")
    if model_status == "UNRESOLVED" and status == "COMPLETE":
        _fail(f"{context} cannot be COMPLETE with unresolved model lineage")

    assessment = _object(review.get("compensation_assessment"), f"{context}.compensation_assessment")
    assessment_status = _text(assessment.get("status"), f"{context}.compensation_assessment.status")
    if assessment_status not in ASSESSMENTS:
        _fail(f"{context}.compensation_assessment.status is invalid")
    _text(assessment.get("rationale"), f"{context}.compensation_assessment.rationale")
    _array(review.get("risk_measurement"), f"{context}.risk_measurement")
    _array(review.get("comparators"), f"{context}.comparators")
    _non_empty_strings(review.get("evidence_refs"), f"{context}.evidence_refs")

    reunderwrite_required = review.get("reunderwrite_required")
    if not isinstance(reunderwrite_required, bool):
        _fail(f"{context}.reunderwrite_required must be boolean")
    reunderwrite_reasons = _non_empty_strings(
        review.get("reunderwrite_reasons", []),
        f"{context}.reunderwrite_reasons",
        allow_empty=True,
    )
    if status == "REUNDERWRITE_REQUIRED":
        if not reunderwrite_required or not reunderwrite_reasons:
            _fail(f"{context} REUNDERWRITE_REQUIRED needs true flag and reasons")
    elif reunderwrite_required:
        _fail(f"{context} true reunderwrite_required must use REUNDERWRITE_REQUIRED status")

    _validate_scenario_analysis(review, status, context)
    if status == "DATA_PENDING":
        _validate_missing_data(review, context)
    elif status == "FAILED":
        failure = _object(review.get("failure"), f"{context}.failure")
        _text(failure.get("message"), f"{context}.failure.message")
        _text(failure.get("owner"), f"{context}.failure.owner")
        _text(failure.get("next_step"), f"{context}.failure.next_step")
    elif status == "COMPLETE":
        if assessment_status == "INSUFFICIENT_EVIDENCE":
            _fail(f"{context} COMPLETE cannot use INSUFFICIENT_EVIDENCE assessment")
        _validate_complete_content(review, context)

    price = _object(review.get("price_anchor"), f"{context}.price_anchor")
    price_status = _text(price.get("status"), f"{context}.price_anchor.status")
    if price_status not in PRICE_STATUSES:
        _fail(f"{context}.price_anchor.status is invalid")
    calendar_status = calendar["status"]
    required_price_date = calendar.get("required_price_date")
    price_complete = False
    if price_status == "AVAILABLE":
        if _number(price.get("price"), f"{context}.price_anchor.price") <= 0:
            _fail(f"{context}.price_anchor.price must be positive")
        anchor_date = _iso_date(price.get("price_date"), f"{context}.price_anchor.price_date")
        price_as_of = _aware_datetime(
            price.get("as_of_bj"), f"{context}.price_anchor.as_of_bj"
        )
        if price_as_of.astimezone(BJ).date() != anchor_date:
            _fail(f"{context}.price_anchor.as_of_bj date must equal price_date")
        if price_as_of > fact_cutoff:
            _fail(f"{context}.price_anchor.as_of_bj cannot be later than fact_cutoff_bj")
        _text(price.get("source_ref"), f"{context}.price_anchor.source_ref")
        kind = _text(price.get("kind"), f"{context}.price_anchor.kind")
        if calendar_status == "TRADING_DAY":
            if anchor_date != review_date or kind != "FORMAL_CLOSE":
                _fail(f"{context} trading-day price must be same-day FORMAL_CLOSE")
            price_complete = True
        elif calendar_status == "NON_TRADING_DAY":
            if anchor_date != required_price_date or kind != "LAST_TRADING_DAY_CLOSE":
                _fail(f"{context} non-trading-day price must match required last trading day")
            price_complete = True
        else:
            price_complete = False
    else:
        if price.get("price") is not None:
            _fail(f"{context} {price_status} price anchor must keep price null")
        _text(price.get("reason"), f"{context}.price_anchor.reason")
        if status == "COMPLETE":
            _fail(f"{context} cannot be COMPLETE without an available price anchor")

    if status == "COMPLETE" and calendar_status == "UNKNOWN":
        _fail(f"{context} cannot be COMPLETE while calendar status is UNKNOWN")
    return ReviewResult(symbol=symbol, status=status, price_complete=price_complete)


def _validate_calendar(manifest: dict[str, Any], review_date: date) -> dict[str, Any]:
    calendar = _object(manifest.get("market_calendar"), "manifest.market_calendar")
    status = _text(calendar.get("status"), "manifest.market_calendar.status")
    if status not in CALENDAR_STATUSES:
        _fail("manifest.market_calendar.status is invalid")
    _text(calendar.get("source_ref"), "manifest.market_calendar.source_ref")
    _aware_datetime(calendar.get("checked_at_bj"), "manifest.market_calendar.checked_at_bj")
    required = calendar.get("required_price_date")
    if status == "UNKNOWN":
        if required is not None:
            _fail("UNKNOWN calendar must keep required_price_date null")
        parsed_required = None
    else:
        parsed_required = _iso_date(required, "manifest.market_calendar.required_price_date")
        if status == "TRADING_DAY" and parsed_required != review_date:
            _fail("TRADING_DAY required_price_date must equal review_date")
        if status == "NON_TRADING_DAY" and parsed_required >= review_date:
            _fail("NON_TRADING_DAY required_price_date must be before review_date")
    return {**calendar, "status": status, "required_price_date": parsed_required}


def _expected_overall_status(
    results: list[ReviewResult], calendar_status: str, holdings_changed: bool
) -> str:
    if holdings_changed:
        return "INCOMPLETE_HOLDINGS_CHANGED"
    if calendar_status == "UNKNOWN":
        return "INCOMPLETE_CALENDAR_UNKNOWN"
    if any(not item.price_complete for item in results):
        return "INCOMPLETE_PRICE_ANCHOR"
    statuses = {item.status for item in results if item.status != "COMPLETE"}
    if not statuses:
        return "FULLY_COMPLETE"
    if statuses == {"DATA_PENDING"}:
        return "INCOMPLETE_DATA_PENDING"
    if statuses == {"REUNDERWRITE_REQUIRED"}:
        return "INCOMPLETE_REUNDERWRITE_REQUIRED"
    if statuses == {"FAILED"}:
        return "INCOMPLETE_FAILED"
    return "INCOMPLETE_MULTIPLE"


def validate_review_dir(
    review_dir: Path,
    positions_path: Path,
    expected_date: date,
    *,
    now_bj: datetime | None = None,
) -> dict[str, Any]:
    review_dir = review_dir.resolve()
    positions_path = positions_path.resolve()
    manifest_path = review_dir / "manifest.json"
    manifest = _json(manifest_path, "manifest")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        _fail(f"manifest.schema_version must be {SCHEMA_VERSION}")
    manifest_date = _iso_date(manifest.get("review_date"), "manifest.review_date")
    if manifest_date != expected_date:
        _fail("manifest.review_date does not match --date")
    if review_dir.name != expected_date.isoformat():
        _fail("review directory name must equal review date")
    started = _aware_datetime(manifest.get("started_at_bj"), "manifest.started_at_bj")
    if started.astimezone(BJ).date() != expected_date:
        _fail("manifest.started_at_bj must fall on review date in Beijing time")
    validation_now = now_bj or datetime.now(BJ)
    if validation_now.tzinfo is None:
        _fail("validation now_bj must include timezone")
    validation_now = validation_now.astimezone(BJ)
    if started > validation_now:
        _fail("manifest.started_at_bj cannot be in the future")
    manifest_completed_raw = manifest.get("completed_at_bj")
    manifest_completed = (
        _aware_datetime(manifest_completed_raw, "manifest.completed_at_bj")
        if manifest_completed_raw is not None
        else None
    )
    if manifest_completed is not None:
        if manifest_completed < started:
            _fail("manifest.completed_at_bj precedes started_at_bj")
        if manifest_completed.astimezone(BJ).date() > expected_date + timedelta(days=1):
            _fail("manifest.completed_at_bj may cross only into the next Beijing date")
        if manifest_completed > validation_now:
            _fail("manifest.completed_at_bj cannot be in the future")
    calendar = _validate_calendar(manifest, expected_date)

    current = load_holdings_snapshot(positions_path)
    recorded = _object(manifest.get("ledger_snapshot"), "manifest.ledger_snapshot")
    recorded_as_of = _text(recorded.get("ledger_as_of"), "manifest.ledger_snapshot.ledger_as_of")
    recorded_file_hash = _text(recorded.get("file_sha256"), "manifest.ledger_snapshot.file_sha256")
    recorded_active_hash = _text(
        recorded.get("active_positions_sha256"),
        "manifest.ledger_snapshot.active_positions_sha256",
    )
    recorded_positions_raw = _array(recorded.get("positions"), "manifest.ledger_snapshot.positions")
    recorded_positions: list[dict[str, Any]] = []
    recorded_symbols: set[str] = set()
    for index, raw in enumerate(recorded_positions_raw):
        position = _object(raw, f"manifest.ledger_snapshot.positions[{index}]")
        symbol = _text(position.get("symbol"), f"manifest.ledger_snapshot.positions[{index}].symbol")
        if symbol in recorded_symbols:
            _fail(f"manifest ledger snapshot has duplicate symbol: {symbol}")
        recorded_symbols.add(symbol)
        recorded_positions.append(
            {
                "symbol": symbol,
                "name": _text(position.get("name"), f"manifest.ledger_snapshot.positions[{index}].name"),
                "shares": _shares(position.get("shares"), f"manifest.ledger_snapshot.positions[{index}].shares"),
                "product_type": _text(
                    position.get("product_type"),
                    f"manifest.ledger_snapshot.positions[{index}].product_type",
                ),
            }
        )
    recorded_positions.sort(key=lambda item: item["symbol"])
    recorded_count = recorded.get("active_position_count")
    if isinstance(recorded_count, bool) or not isinstance(recorded_count, int) or recorded_count < 0:
        _fail("manifest.ledger_snapshot.active_position_count must be a non-negative integer")
    if recorded_count != len(recorded_positions):
        _fail("manifest ledger snapshot count does not match positions array")
    if recorded_active_hash != _canonical_sha256(recorded_positions):
        _fail("manifest ledger snapshot active_positions_sha256 does not match its positions")

    items_raw = _array(manifest.get("items"), "manifest.items")
    items_by_symbol: dict[str, dict[str, Any]] = {}
    task_owners: dict[str, str] = {}
    for index, raw in enumerate(items_raw):
        item = _object(raw, f"manifest.items[{index}]")
        symbol = _text(item.get("symbol"), f"manifest.items[{index}].symbol")
        if symbol in items_by_symbol:
            _fail(f"duplicate manifest item symbol: {symbol}")
        status = _text(item.get("status"), f"manifest.items[{index}].status")
        if status not in ITEM_STATUSES:
            _fail(f"manifest.items[{index}].status is invalid")
        task_id = _text(item.get("task_id"), f"manifest.items[{index}].task_id")
        agent_id = _text(item.get("agent_id"), f"manifest.items[{index}].agent_id")
        if task_id in task_owners:
            _fail(f"task_id {task_id!r} is shared by {task_owners[task_id]} and {symbol}")
        task_owners[task_id] = symbol
        item["symbol"] = symbol
        item["status"] = status
        item["task_id"] = task_id
        item["agent_id"] = agent_id
        items_by_symbol[symbol] = item

    if set(items_by_symbol) != recorded_symbols:
        missing = sorted(recorded_symbols - set(items_by_symbol))
        extra = sorted(set(items_by_symbol) - recorded_symbols)
        _fail(f"manifest item coverage mismatch; missing={missing}, extra={extra}")

    results: list[ReviewResult] = []
    json_owners: dict[Path, str] = {}
    md_owners: dict[Path, str] = {}
    for holding in recorded_positions:
        symbol = holding["symbol"]
        item = items_by_symbol[symbol]
        if not _same_number(item.get("shares"), holding["shares"]):
            _fail(f"manifest item {symbol} shares do not match ledger snapshot")
        expected_json = f"{symbol}/review.json"
        expected_md = f"{symbol}/review.md"
        if item.get("review_json") != expected_json or item.get("review_md") != expected_md:
            _fail(f"manifest item {symbol} must use its dedicated {expected_json} and {expected_md}")
        review_path = _safe_child(review_dir, item["review_json"], f"manifest item {symbol}.review_json")
        markdown_path = _safe_child(review_dir, item["review_md"], f"manifest item {symbol}.review_md")
        if review_path in json_owners:
            _fail(f"review JSON is shared by {json_owners[review_path]} and {symbol}")
        if markdown_path in md_owners:
            _fail(f"review Markdown is shared by {md_owners[markdown_path]} and {symbol}")
        json_owners[review_path] = symbol
        md_owners[markdown_path] = symbol
        results.append(
            _validate_review(
                review_path,
                markdown_path,
                item,
                holding,
                recorded_as_of,
                expected_date,
                calendar,
                started,
                manifest_completed,
                validation_now,
            )
        )

    current_map = {item["symbol"]: item for item in current["positions"]}
    recorded_map = {item["symbol"]: item for item in recorded_positions}
    set_or_quantity_changed = set(current_map) != set(recorded_map) or any(
        not _same_number(current_map[symbol]["shares"], recorded_map[symbol]["shares"])
        for symbol in set(current_map) & set(recorded_map)
    )
    file_changed = current["file_sha256"] != recorded_file_hash
    active_changed = current["active_positions_sha256"] != recorded_active_hash
    holdings_changed = file_changed or active_changed
    if set_or_quantity_changed:
        drift_kind = "POSITION_SET_OR_QUANTITY_CHANGED"
    elif file_changed:
        drift_kind = "LEDGER_METADATA_CHANGED"
    else:
        drift_kind = "NONE"

    derived_status = _expected_overall_status(results, calendar["status"], holdings_changed)
    declared_status = _text(manifest.get("overall_status"), "manifest.overall_status")
    if declared_status not in OVERALL_STATUSES:
        _fail("manifest.overall_status is invalid")
    if not holdings_changed and declared_status != derived_status:
        _fail(
            f"manifest.overall_status {declared_status} does not match derived status {derived_status}"
        )
    if declared_status == "FULLY_COMPLETE":
        if manifest_completed is None:
            _fail("FULLY_COMPLETE manifest requires completed_at_bj")

    incomplete_reasons: list[str] = []
    if holdings_changed:
        incomplete_reasons.append(
            "内部持仓账本在manifest快照后发生变化，必须按当前集合、数量和元数据重新勾稽"
        )
    if calendar["status"] == "UNKNOWN":
        incomplete_reasons.append("交易日历状态未知，不能确认价格日期是否合格")
    if any(not result.price_complete for result in results):
        incomplete_reasons.append("至少一个证券缺少合格的正式收盘或最近交易日价格锚")
    status_reasons = {
        "DATA_PENDING": "至少一个证券仍为资料待补",
        "REUNDERWRITE_REQUIRED": "至少一个证券需要独立深度重估",
        "FAILED": "至少一个证券复核运行失败",
    }
    for status, reason in status_reasons.items():
        if any(result.status == status for result in results):
            incomplete_reasons.append(reason)

    closure_complete = derived_status == "FULLY_COMPLETE"
    return {
        "schema_version": SCHEMA_VERSION,
        "review_date": expected_date.isoformat(),
        "validation_status": "VALID_COMPLETE" if closure_complete else "VALID_INCOMPLETE",
        "closure_complete": closure_complete,
        "declared_overall_status": declared_status,
        "derived_overall_status": derived_status,
        "incomplete_reasons": incomplete_reasons,
        "counts": {
            "ledger_positions": len(recorded_positions),
            "review_items": len(results),
            "complete": sum(item.status == "COMPLETE" for item in results),
            "data_pending": sum(item.status == "DATA_PENDING" for item in results),
            "reunderwrite_required": sum(
                item.status == "REUNDERWRITE_REQUIRED" for item in results
            ),
            "failed": sum(item.status == "FAILED" for item in results),
        },
        "ledger_reconciliation": {
            "recorded_as_of": recorded_as_of,
            "current_as_of": current["ledger_as_of"],
            "recorded_file_sha256": recorded_file_hash,
            "current_file_sha256": current["file_sha256"],
            "recorded_active_positions_sha256": recorded_active_hash,
            "current_active_positions_sha256": current["active_positions_sha256"],
            "changed": holdings_changed,
            "change_kind": drift_kind,
            "recorded_symbols": sorted(recorded_map),
            "current_symbols": sorted(current_map),
        },
    }


def _parse_observed_at(value: str | None) -> datetime | None:
    if value is None:
        return None
    return _aware_datetime(value, "--as-of-bj")


def _invalid_payload(exc: Exception) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "validation_status": "INVALID",
        "closure_complete": False,
        "errors": [str(exc)],
    }


def main(argv: list[str] | None = None, *, now_bj: datetime | None = None) -> int:
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Read and validate KAT-Ashare daily holdings reviews"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="print non-zero holdings as JSON")
    list_parser.add_argument("--positions", type=Path, default=Path("state/positions.json"))
    list_parser.add_argument(
        "--as-of-bj",
        help="optional timezone-aware observation time; defaults to actual Beijing time",
    )

    validate_parser = subparsers.add_parser("validate", help="validate one daily review directory")
    validate_parser.add_argument("--review-dir", type=Path, required=True)
    validate_parser.add_argument("--positions", type=Path, default=Path("state/positions.json"))
    validate_parser.add_argument("--date", required=True, help="review date in YYYY-MM-DD")

    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            result = load_holdings_snapshot(
                args.positions, observed_at_bj=_parse_observed_at(args.as_of_bj)
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        review_date = _iso_date(args.date, "--date")
        result = validate_review_dir(
            args.review_dir, args.positions, review_date, now_bj=now_bj
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["closure_complete"] else 2
    except (ContractError, OSError) as exc:
        print(json.dumps(_invalid_payload(exc), ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
