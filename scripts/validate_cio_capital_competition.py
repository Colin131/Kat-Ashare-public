#!/usr/bin/env python
"""Fail-closed validator for CIO-only capital competition decisions.

This gate does not constrain analyst DD or inquiry-team methods.  It verifies
that the CIO preserves those independent research outputs, explicitly
normalizes incomparable return/risk measures at the decision layer, and applies
the active capital-allocation style consistently before a final decision is
published or an order reaches risk_gate.py.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import pathlib
import sys
from typing import Any


ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_STYLE = pathlib.Path("state/cio_decision_style.json")
RISKY_ASSET_CLASSES = {"SINGLE_NAME", "EQUITY_ETF", "EXISTING_POSITION"}
REFERENCE_ASSET_CLASSES = {"CASH", "SHORT_DURATION"}
ALLOWED_DISPOSITIONS = {"SELECT", "REJECT", "HOLD", "REFERENCE", "REOPEN"}
REQUIRED_ASSERTIONS = {
    "research_outputs_remain_independent",
    "normalization_performed_only_by_cio",
    "center_and_error_lower_bound_not_conflated",
    "stress_treatment_explicit_for_every_risky_candidate",
    "positive_expected_return_not_mechanically_deleted_by_error_band",
    "capital_competition_completed",
    "post_decision_risk_capacity_reported",
}
STRUCTURED_NORMALIZATION_START_DATE = dt.date(2026, 8, 31)
ALLOWED_NORMALIZATION_ADJUSTMENT_KINDS = {
    "EXPECTED_SCENARIO",
    "INCREMENTAL_COST",
}
NORMALIZATION_TOLERANCE_PCT = 1e-4
BJ_OFFSET = dt.timedelta(hours=8)
NIGHTLY_CLOSE_TIME = dt.time(15, 0)
NEXT_A_SHARE_OPEN_TIME = dt.time(9, 30)
NIGHTLY_TIME_CONTRACT_FIELDS = {
    "market_date",
    "closure_date",
    "as_of_bj",
    "next_a_share_open_bj",
    "trade_calendar",
}
RUN_TYPES = {"MIDDAY", "NIGHTLY"}


def _load_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _error(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **details}


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be numeric")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be numeric") from exc


def _parse_time(value: Any, label: str) -> dt.datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty ISO timestamp")
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include timezone")
    return parsed


def _ref_path(root: pathlib.Path, value: str) -> pathlib.Path | None:
    clean = value.split("#", 1)[0].replace("\\", "/")
    if not clean or "://" in clean:
        return None
    return root / clean


def _close(left: float, right: float) -> bool:
    return math.isclose(
        left,
        right,
        rel_tol=0.0,
        abs_tol=NORMALIZATION_TOLERANCE_PCT,
    )


def _parse_date(value: Any, label: str) -> dt.date:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be an ISO date string")
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO date string") from exc


def _is_bj_time(value: dt.datetime) -> bool:
    return value.utcoffset() == BJ_OFFSET


def _competition_run_type(
    payload: dict[str, Any],
) -> tuple[str | None, list[dict[str, Any]]]:
    """Resolve the decision window without treating common fields as nightly markers."""

    errors: list[dict[str, Any]] = []
    explicit = payload.get("run_type")
    explicit_type: str | None = None
    if explicit is not None:
        if not isinstance(explicit, str) or explicit.strip().upper() not in RUN_TYPES:
            errors.append(
                _error(
                    "RUN_TYPE_INVALID",
                    "run_type must be MIDDAY or NIGHTLY when provided",
                )
            )
        else:
            explicit_type = explicit.strip().upper()

    run_key = payload.get("run_key")
    run_key_type: str | None = None
    if isinstance(run_key, str):
        slot = run_key.rsplit("/", 1)[-1]
        run_key_type = {"12:00": "MIDDAY", "21:00": "NIGHTLY"}.get(slot)
    if explicit_type and run_key_type and explicit_type != run_key_type:
        errors.append(
            _error(
                "RUN_TYPE_RUN_KEY_MISMATCH",
                "run_type conflicts with the scheduled slot encoded in run_key",
                run_type=explicit_type,
                run_key=run_key,
            )
        )
    return explicit_type or run_key_type, errors


def validate_nightly_time_contract(
    payload: dict[str, Any],
    *,
    required: bool,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Validate market-day versus real completion-time semantics.

    The contract is optional for non-nightly capital decisions.  A nightly
    closure invokes it with ``required=True`` and requires the linked capital
    competition to carry the same independently checked window.
    """

    errors: list[dict[str, Any]] = []
    marker_fields = NIGHTLY_TIME_CONTRACT_FIELDS - {"as_of_bj", "market_date"}
    present = marker_fields & set(payload)
    if not present and not required:
        return None, errors
    missing = sorted(NIGHTLY_TIME_CONTRACT_FIELDS - set(payload))
    if missing:
        errors.append(
            _error(
                "MARKET_TIME_CONTRACT_MISSING",
                "nightly time contract is incomplete",
                missing_fields=missing,
            )
        )
        return None, errors

    try:
        market_date = _parse_date(payload.get("market_date"), "market_date")
        decision_date = _parse_date(
            payload.get("decision_date", payload.get("market_date")),
            "decision_date",
        )
        price_anchor_market_date = _parse_date(
            payload.get("price_anchor_market_date", payload.get("market_date")),
            "price_anchor_market_date",
        )
        closure_date = _parse_date(payload.get("closure_date"), "closure_date")
        as_of_bj = _parse_time(payload.get("as_of_bj"), "as_of_bj")
        next_open_bj = _parse_time(
            payload.get("next_a_share_open_bj"), "next_a_share_open_bj"
        )
    except ValueError as exc:
        errors.append(_error("MARKET_TIME_CONTRACT_INVALID", str(exc)))
        return None, errors

    if not _is_bj_time(as_of_bj) or not _is_bj_time(next_open_bj):
        errors.append(
            _error(
                "BJ_TIMEZONE_INVALID",
                "as_of_bj and next_a_share_open_bj must use UTC+08:00",
            )
        )
    if closure_date != as_of_bj.date():
        errors.append(
            _error(
                "CLOSURE_DATE_AS_OF_MISMATCH",
                "closure_date must equal the real Beijing calendar date of as_of_bj",
                closure_date=closure_date.isoformat(),
                as_of_date=as_of_bj.date().isoformat(),
            )
        )
    if decision_date != price_anchor_market_date and not {
        "decision_date",
        "price_anchor_market_date",
    }.issubset(payload):
        errors.append(
            _error(
                "NON_TRADING_DATE_FIELDS_MISSING",
                "a non-trading attribution date requires explicit decision_date and price_anchor_market_date",
            )
        )
    if "decision_date" in payload and market_date != decision_date:
        errors.append(
            _error(
                "MARKET_DECISION_DATE_MISMATCH",
                "market_date must equal explicit decision_date; use price_anchor_market_date for the prior open-session price anchor",
                market_date=market_date.isoformat(),
                decision_date=decision_date.isoformat(),
            )
        )
    if closure_date < decision_date:
        errors.append(
            _error(
                "CLOSURE_BEFORE_DECISION_DATE",
                "closure_date cannot precede decision_date",
            )
        )
    run_key = payload.get("run_key")
    if isinstance(run_key, str):
        parts = run_key.rstrip("/").split("/")
        if len(parts) >= 2 and parts[-1] in {"12:00", "21:00"}:
            try:
                run_key_date = dt.date.fromisoformat(parts[-2])
            except ValueError:
                run_key_date = None
            if run_key_date is not None and run_key_date != decision_date:
                errors.append(
                    _error(
                        "RUN_KEY_DECISION_DATE_MISMATCH",
                        "the scheduled run-key date must equal decision_date",
                        run_key_date=run_key_date.isoformat(),
                        decision_date=decision_date.isoformat(),
                    )
                )
    market_close_bj = dt.datetime.combine(
        price_anchor_market_date,
        NIGHTLY_CLOSE_TIME,
        tzinfo=dt.timezone(BJ_OFFSET),
    )
    if as_of_bj < market_close_bj:
        errors.append(
            _error(
                "MARKET_TIME_WINDOW_NOT_POST_CLOSE",
                "nightly completion must not precede the market-date close",
            )
        )
    if next_open_bj.time().replace(tzinfo=None) != NEXT_A_SHARE_OPEN_TIME:
        errors.append(
            _error(
                "NEXT_MARKET_OPEN_TIME_INVALID",
                "next_a_share_open_bj must use the 09:30 A-share open",
            )
        )
    if as_of_bj >= next_open_bj:
        errors.append(
            _error(
                "MARKET_TIME_WINDOW_CLOSED",
                "nightly closure window closes at the next A-share open",
                as_of_bj=as_of_bj.isoformat(),
                next_a_share_open_bj=next_open_bj.isoformat(),
            )
        )

    calendar = payload.get("trade_calendar")
    session_by_date: dict[dt.date, bool] = {}
    verified_at_bj: dt.datetime | None = None
    if not isinstance(calendar, dict):
        errors.append(
            _error("TRADE_CALENDAR_INVALID", "trade_calendar must be an object")
        )
    else:
        source = calendar.get("source")
        if not isinstance(source, str) or not source.strip():
            errors.append(
                _error(
                    "TRADE_CALENDAR_SOURCE_MISSING",
                    "trade_calendar.source is required",
                )
            )
        try:
            verified_at_bj = _parse_time(
                calendar.get("verified_at_bj"), "trade_calendar.verified_at_bj"
            )
        except ValueError as exc:
            errors.append(_error("TRADE_CALENDAR_TIME_INVALID", str(exc)))
        else:
            if not _is_bj_time(verified_at_bj):
                errors.append(
                    _error(
                        "BJ_TIMEZONE_INVALID",
                        "trade_calendar.verified_at_bj must use UTC+08:00",
                    )
                )
            if verified_at_bj > as_of_bj:
                errors.append(
                    _error(
                        "TRADE_CALENDAR_AFTER_AS_OF",
                        "trade calendar cannot be verified after as_of_bj",
                    )
                )
        sessions = calendar.get("sessions")
        if not isinstance(sessions, list) or not sessions:
            errors.append(
                _error(
                    "TRADE_CALENDAR_SESSIONS_MISSING",
                    "trade_calendar.sessions must be a non-empty array",
                )
            )
        else:
            for index, session in enumerate(sessions):
                if not isinstance(session, dict):
                    errors.append(
                        _error(
                            "TRADE_CALENDAR_SESSION_INVALID",
                            f"trade_calendar.sessions[{index}] must be an object",
                        )
                    )
                    continue
                try:
                    cal_date = _parse_date(
                        session.get("cal_date"),
                        f"trade_calendar.sessions[{index}].cal_date",
                    )
                except ValueError as exc:
                    errors.append(_error("TRADE_CALENDAR_SESSION_INVALID", str(exc)))
                    continue
                is_open = session.get("is_open")
                if not isinstance(is_open, bool):
                    errors.append(
                        _error(
                            "TRADE_CALENDAR_SESSION_INVALID",
                            f"trade_calendar.sessions[{index}].is_open must be boolean",
                        )
                    )
                    continue
                if cal_date in session_by_date:
                    errors.append(
                        _error(
                            "TRADE_CALENDAR_DUPLICATE_DATE",
                            f"duplicate trade calendar date: {cal_date.isoformat()}",
                        )
                    )
                    continue
                session_by_date[cal_date] = is_open

    if session_by_date:
        expected_dates: list[dt.date] = []
        cursor = price_anchor_market_date
        while cursor <= next_open_bj.date():
            expected_dates.append(cursor)
            cursor += dt.timedelta(days=1)
        if set(session_by_date) != set(expected_dates):
            errors.append(
                _error(
                    "TRADE_CALENDAR_COVERAGE_MISMATCH",
                    "trade calendar must cover every calendar date from price_anchor_market_date through next open",
                    expected=[item.isoformat() for item in expected_dates],
                    actual=sorted(item.isoformat() for item in session_by_date),
                )
            )
        if session_by_date.get(price_anchor_market_date) is not True:
            errors.append(
                _error(
                    "PRICE_ANCHOR_MARKET_DATE_NOT_OPEN",
                    "price_anchor_market_date must be an open A-share session",
                )
            )
        if not (price_anchor_market_date <= decision_date < next_open_bj.date()):
            errors.append(
                _error(
                    "DECISION_DATE_OUTSIDE_ANCHOR_WINDOW",
                    "decision_date must fall on or after the price anchor and before the next A-share open",
                    decision_date=decision_date.isoformat(),
                    price_anchor_market_date=price_anchor_market_date.isoformat(),
                    next_open_date=next_open_bj.date().isoformat(),
                )
            )
        elif (
            decision_date != price_anchor_market_date
            and session_by_date.get(decision_date) is not False
        ):
            errors.append(
                _error(
                    "NON_TRADING_DECISION_DATE_NOT_CLOSED",
                    "decision_date may differ from the price anchor only when it is a closed A-share session",
                    decision_date=decision_date.isoformat(),
                )
            )
        later_open_dates = sorted(
            item
            for item, is_open in session_by_date.items()
            if item > price_anchor_market_date and is_open
        )
        actual_next_open_date = later_open_dates[0] if later_open_dates else None
        if actual_next_open_date != next_open_bj.date():
            errors.append(
                _error(
                    "NEXT_MARKET_OPEN_CALENDAR_MISMATCH",
                    "next_a_share_open_bj must be the first open session after market_date",
                    expected=(
                        actual_next_open_date.isoformat()
                        if actual_next_open_date is not None
                        else None
                    ),
                    actual=next_open_bj.date().isoformat(),
                )
            )

    summary = {
        "market_date": market_date.isoformat(),
        "decision_date": decision_date.isoformat(),
        "price_anchor_market_date": price_anchor_market_date.isoformat(),
        "closure_date": closure_date.isoformat(),
        "as_of_bj": as_of_bj.isoformat(),
        "next_a_share_open_bj": next_open_bj.isoformat(),
        "calendar_source": (
            calendar.get("source") if isinstance(calendar, dict) else None
        ),
    }
    return summary, errors


def validate_competition(
    competition_path: pathlib.Path,
    *,
    root: pathlib.Path = ROOT,
    style_path: pathlib.Path = DEFAULT_STYLE,
) -> dict[str, Any]:
    root = root.resolve()
    errors: list[dict[str, Any]] = []
    try:
        style = _load_json(root / style_path)
        competition = _load_json(competition_path if competition_path.is_absolute() else root / competition_path)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {
            "schema": "kat_ashare.cio_capital_competition_validation.v1",
            "status": "FAIL",
            "errors": [_error("PARSE_ERROR", f"cannot parse input: {type(exc).__name__}: {exc}")],
        }

    if style.get("status") != "ACTIVE" or style.get("scope") != "CIO_DECISION_ONLY":
        errors.append(_error("STYLE_NOT_ACTIVE_CIO_ONLY", "active style must apply only to CIO decisions"))
    if competition.get("schema") != "kat_ashare.cio_capital_competition.v1":
        errors.append(_error("COMPETITION_SCHEMA_INVALID", "unexpected competition schema"))
    if competition.get("style_id") != style.get("style_id"):
        errors.append(
            _error(
                "STYLE_ID_MISMATCH",
                "competition does not use the active CIO style",
                expected=style.get("style_id"),
                actual=competition.get("style_id"),
            )
        )
    if competition.get("style_ref") != style_path.as_posix():
        errors.append(_error("STYLE_REF_INVALID", "competition must reference the canonical active style"))

    competition_as_of: dt.datetime | None = None
    try:
        competition_as_of = _parse_time(competition.get("as_of_bj"), "as_of_bj")
    except ValueError as exc:
        errors.append(_error("TIME_INVALID", str(exc)))
    structured_normalization_required = (
        competition_as_of is not None
        and competition_as_of.date() >= STRUCTURED_NORMALIZATION_START_DATE
    )
    run_type, run_type_errors = _competition_run_type(competition)
    errors.extend(run_type_errors)
    time_contract, time_errors = validate_nightly_time_contract(
        competition,
        required=run_type == "NIGHTLY",
    )
    errors.extend(time_errors)

    scope = competition.get("research_scope")
    if not isinstance(scope, dict) or scope.get("dd_and_inquiry_remain_independent") is not True or scope.get("cio_normalization_only") is not True:
        errors.append(
            _error(
                "RESEARCH_ROLE_BOUNDARY_VIOLATION",
                "competition must preserve independent DD/inquiry and normalize only at the CIO layer",
            )
        )

    for ref in [competition.get("decision_ref"), competition.get("style_ref")]:
        if not isinstance(ref, str) or not ref:
            errors.append(_error("TOP_LEVEL_REF_MISSING", "decision_ref and style_ref are required"))
            continue
        path = _ref_path(root, ref)
        if path is not None and not path.exists():
            errors.append(_error("TOP_LEVEL_REF_NOT_FOUND", f"referenced file does not exist: {ref}"))

    alternatives = competition.get("alternatives")
    if not isinstance(alternatives, list) or not alternatives:
        errors.append(_error("ALTERNATIVES_MISSING", "alternatives must be a non-empty array"))
        alternatives = []

    ids: set[str] = set()
    by_id: dict[str, dict[str, Any]] = {}
    asset_classes: set[str] = set()
    positive_ids: set[str] = set()
    for index, item in enumerate(alternatives):
        where = f"alternatives[{index}]"
        if not isinstance(item, dict):
            errors.append(_error("ALTERNATIVE_NOT_OBJECT", f"{where} must be an object"))
            continue
        candidate_id = item.get("candidate_id")
        asset_class = item.get("asset_class")
        if not isinstance(candidate_id, str) or not candidate_id:
            errors.append(_error("CANDIDATE_ID_INVALID", f"{where}.candidate_id is required"))
            continue
        if candidate_id in ids:
            errors.append(_error("DUPLICATE_CANDIDATE_ID", f"duplicate candidate_id: {candidate_id}"))
        ids.add(candidate_id)
        by_id[candidate_id] = item
        if asset_class not in RISKY_ASSET_CLASSES | REFERENCE_ASSET_CLASSES:
            errors.append(_error("ASSET_CLASS_INVALID", f"invalid asset_class for {candidate_id}"))
            continue
        asset_classes.add(asset_class)
        if item.get("decision_disposition") not in ALLOWED_DISPOSITIONS:
            errors.append(_error("DISPOSITION_INVALID", f"invalid decision_disposition for {candidate_id}"))
        try:
            research_return = _number(item.get("research_central_after_cost_return_pct"), f"{where}.research return")
            normalized_return = _number(item.get("cio_normalized_expected_return_pct"), f"{where}.normalized return")
            _number(item.get("horizon_months"), f"{where}.horizon_months")
        except ValueError as exc:
            errors.append(_error("ALTERNATIVE_NUMBER_INVALID", str(exc), candidate_id=candidate_id))
            continue
        if research_return > 0 and asset_class in RISKY_ASSET_CLASSES:
            positive_ids.add(candidate_id)
        if not isinstance(item.get("research_center_definition"), str) or not item.get("research_center_definition"):
            errors.append(_error("CENTER_DEFINITION_MISSING", f"research center definition missing for {candidate_id}"))
        if not isinstance(item.get("model_uncertainty"), dict):
            errors.append(_error("MODEL_UNCERTAINTY_MISSING", f"model_uncertainty missing for {candidate_id}"))
        stress = item.get("cio_stress_treatment")
        if asset_class in RISKY_ASSET_CLASSES:
            if not isinstance(stress, dict) or not {
                "method",
                "included_in_research_center",
                "included_in_cio_normalized_return",
                "notes",
            }.issubset(stress):
                errors.append(_error("STRESS_TREATMENT_MISSING", f"explicit CIO stress treatment missing for {candidate_id}"))
            price_anchor = item.get("price_anchor")
            if not isinstance(price_anchor, dict) or not {"price", "currency", "as_of", "source"}.issubset(price_anchor):
                errors.append(_error("PRICE_ANCHOR_MISSING", f"price anchor missing for {candidate_id}"))
            else:
                try:
                    _number(price_anchor.get("price"), f"{where}.price")
                    price_anchor_as_of = _parse_time(
                        price_anchor.get("as_of"), f"{where}.price_as_of"
                    )
                except ValueError as exc:
                    errors.append(_error("PRICE_ANCHOR_INVALID", str(exc), candidate_id=candidate_id))
                else:
                    if (
                        "price_anchor_market_date" in competition
                        and (
                            not _is_bj_time(price_anchor_as_of)
                            or price_anchor_as_of.date().isoformat()
                            != competition.get("price_anchor_market_date")
                        )
                    ):
                        errors.append(
                            _error(
                                "PRICE_ANCHOR_DATE_MISMATCH",
                                "every risky price anchor must use the explicit price_anchor_market_date in Beijing time",
                                candidate_id=candidate_id,
                                price_anchor_as_of=price_anchor_as_of.isoformat(),
                                price_anchor_market_date=competition.get(
                                    "price_anchor_market_date"
                                ),
                            )
                        )
            refs = item.get("evidence_refs")
            if not isinstance(refs, list) or not refs:
                errors.append(_error("EVIDENCE_REFS_MISSING", f"evidence_refs missing for {candidate_id}"))
            else:
                for ref in refs:
                    path = _ref_path(root, str(ref))
                    if path is not None and not path.exists():
                        errors.append(_error("EVIDENCE_REF_NOT_FOUND", f"missing evidence ref: {ref}", candidate_id=candidate_id))

            if structured_normalization_required:
                bridge = item.get("normalization_bridge")
                if not isinstance(bridge, dict):
                    errors.append(
                        _error(
                            "NORMALIZATION_BRIDGE_MISSING",
                            f"structured normalization bridge missing for {candidate_id}",
                        )
                    )
                else:
                    try:
                        bridge_center = _number(
                            bridge.get("research_center_pct"),
                            f"{where}.normalization_bridge.research_center_pct",
                        )
                    except ValueError as exc:
                        errors.append(
                            _error(
                                "NORMALIZATION_BRIDGE_NUMBER_INVALID",
                                str(exc),
                                candidate_id=candidate_id,
                            )
                        )
                        bridge_center = None
                    if bridge_center is not None and not _close(
                        bridge_center, research_return
                    ):
                        errors.append(
                            _error(
                                "NORMALIZATION_BRIDGE_CENTER_MISMATCH",
                                "bridge research center must equal the preserved research center",
                                candidate_id=candidate_id,
                                research_center=research_return,
                                bridge_center=bridge_center,
                            )
                        )
                    adjustments = bridge.get("adjustments")
                    if not isinstance(adjustments, list):
                        errors.append(
                            _error(
                                "NORMALIZATION_ADJUSTMENTS_INVALID",
                                f"normalization adjustments must be an array for {candidate_id}",
                            )
                        )
                        adjustments = []
                    adjustment_total = 0.0
                    adjustment_ids: set[str] = set()
                    for adjustment_index, adjustment in enumerate(adjustments):
                        adjustment_where = (
                            f"{where}.normalization_bridge.adjustments[{adjustment_index}]"
                        )
                        if not isinstance(adjustment, dict):
                            errors.append(
                                _error(
                                    "NORMALIZATION_ADJUSTMENT_INVALID",
                                    f"{adjustment_where} must be an object",
                                    candidate_id=candidate_id,
                                )
                            )
                            continue
                        adjustment_id = adjustment.get("adjustment_id")
                        if not isinstance(adjustment_id, str) or not adjustment_id:
                            errors.append(
                                _error(
                                    "NORMALIZATION_ADJUSTMENT_ID_INVALID",
                                    f"{adjustment_where}.adjustment_id is required",
                                    candidate_id=candidate_id,
                                )
                            )
                        elif adjustment_id in adjustment_ids:
                            errors.append(
                                _error(
                                    "NORMALIZATION_ADJUSTMENT_ID_DUPLICATE",
                                    f"duplicate normalization adjustment_id: {adjustment_id}",
                                    candidate_id=candidate_id,
                                )
                            )
                        else:
                            adjustment_ids.add(adjustment_id)
                        kind = adjustment.get("kind")
                        if kind not in ALLOWED_NORMALIZATION_ADJUSTMENT_KINDS:
                            errors.append(
                                _error(
                                    "NORMALIZATION_ADJUSTMENT_KIND_INVALID",
                                    "normalization adjustment must be a recomputable expected-value scenario or incremental cost",
                                    candidate_id=candidate_id,
                                    kind=kind,
                                )
                            )
                            continue
                        try:
                            declared_impact = _number(
                                adjustment.get("expected_return_impact_pct"),
                                f"{adjustment_where}.expected_return_impact_pct",
                            )
                            if kind == "EXPECTED_SCENARIO":
                                probability = _number(
                                    adjustment.get("probability"),
                                    f"{adjustment_where}.probability",
                                )
                                conditional_impact = _number(
                                    adjustment.get("conditional_return_impact_pct"),
                                    f"{adjustment_where}.conditional_return_impact_pct",
                                )
                                if not 0 <= probability <= 1:
                                    raise ValueError(
                                        f"{adjustment_where}.probability must be between 0 and 1"
                                    )
                                recomputed_impact = probability * conditional_impact
                            else:
                                cost_pct = _number(
                                    adjustment.get("cost_pct"),
                                    f"{adjustment_where}.cost_pct",
                                )
                                if cost_pct < 0:
                                    raise ValueError(
                                        f"{adjustment_where}.cost_pct must be non-negative"
                                    )
                                recomputed_impact = -cost_pct
                        except ValueError as exc:
                            errors.append(
                                _error(
                                    "NORMALIZATION_ADJUSTMENT_NUMBER_INVALID",
                                    str(exc),
                                    candidate_id=candidate_id,
                                )
                            )
                            continue
                        source = adjustment.get("source")
                        if not isinstance(source, str) or not source:
                            errors.append(
                                _error(
                                    "NORMALIZATION_ADJUSTMENT_SOURCE_MISSING",
                                    f"{adjustment_where}.source is required",
                                    candidate_id=candidate_id,
                                )
                            )
                        else:
                            source_path = _ref_path(root, source)
                            if source_path is not None and not source_path.exists():
                                errors.append(
                                    _error(
                                        "NORMALIZATION_ADJUSTMENT_SOURCE_NOT_FOUND",
                                        f"normalization adjustment source does not exist: {source}",
                                        candidate_id=candidate_id,
                                    )
                                )
                        if not _close(declared_impact, recomputed_impact):
                            errors.append(
                                _error(
                                    "NORMALIZATION_ADJUSTMENT_RECOMPUTE_MISMATCH",
                                    "declared normalization impact is not recomputable from structured inputs",
                                    candidate_id=candidate_id,
                                    declared=declared_impact,
                                    recomputed=recomputed_impact,
                                )
                            )
                        adjustment_total += recomputed_impact
                    if bridge_center is not None:
                        recomputed_normalized = bridge_center + adjustment_total
                        if not _close(normalized_return, recomputed_normalized):
                            errors.append(
                                _error(
                                    "NORMALIZATION_BRIDGE_RECOMPUTE_MISMATCH",
                                    "CIO normalized return does not equal research center plus structured adjustments",
                                    candidate_id=candidate_id,
                                    declared=normalized_return,
                                    recomputed=recomputed_normalized,
                                )
                            )
                    if research_return > 0 and normalized_return <= 0 and not adjustments:
                        errors.append(
                            _error(
                                "NONPOSITIVE_NORMALIZATION_ADJUSTMENT_MISSING",
                                "positive research center can become nonpositive only through explicit recomputable adjustments",
                                candidate_id=candidate_id,
                            )
                        )
        reason = item.get("non_mechanical_reason")
        if item.get("decision_disposition") in {"REJECT", "HOLD", "REOPEN"} and research_return > 0:
            if not isinstance(reason, str) or len(reason.strip()) < 20:
                errors.append(
                    _error(
                        "POSITIVE_CANDIDATE_REASON_MISSING",
                        f"positive-return candidate {candidate_id} needs a substantive non-mechanical disposition reason",
                    )
                )

    if "CASH" not in asset_classes or "SHORT_DURATION" not in asset_classes:
        errors.append(_error("LIQUID_ALTERNATIVES_MISSING", "cash and short-duration alternatives are both required"))
    if not (asset_classes & RISKY_ASSET_CLASSES):
        errors.append(_error("RISKY_ALTERNATIVE_MISSING", "at least one risky alternative is required"))

    if structured_normalization_required and not positive_ids:
        positions_path = root / "state/positions.json"
        try:
            positions_data = _load_json(positions_path)
            positions = positions_data.get("positions")
            if not isinstance(positions, list):
                raise ValueError("state/positions.json positions must be an array")
            short_duration_symbols = {
                item.get("symbol")
                for item in alternatives
                if isinstance(item, dict)
                and item.get("asset_class") == "SHORT_DURATION"
                and isinstance(item.get("symbol"), str)
            }
            expected_existing_symbols = {
                item.get("symbol")
                for item in positions
                if isinstance(item, dict)
                and isinstance(item.get("symbol"), str)
                and not isinstance(item.get("shares"), bool)
                and isinstance(item.get("shares"), (int, float))
                and item.get("shares") > 0
                and item.get("symbol") not in short_duration_symbols
            }
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            errors.append(
                _error(
                    "POSITIONS_PARSE_ERROR",
                    f"cannot verify existing risk assets: {type(exc).__name__}: {exc}",
                )
            )
        else:
            covered_existing_symbols = {
                item.get("symbol")
                for item in alternatives
                if isinstance(item, dict)
                and item.get("asset_class") == "EXISTING_POSITION"
                and isinstance(item.get("symbol"), str)
            }
            if covered_existing_symbols != expected_existing_symbols:
                errors.append(
                    _error(
                        "EXISTING_RISK_ASSET_COVERAGE_MISMATCH",
                        "when there is no positive research center, every live existing risk asset must be treated explicitly",
                        expected_symbols=sorted(expected_existing_symbols),
                        actual_symbols=sorted(covered_existing_symbols),
                    )
                )

    capital = competition.get("capital_competition")
    if not isinstance(capital, dict):
        errors.append(_error("CAPITAL_COMPETITION_MISSING", "capital_competition object is required"))
        capital = {}
    selected = set(capital.get("selected_candidate_ids") or [])
    declared_positive = set(capital.get("positive_center_candidate_ids") or [])
    rejected_positive = set(capital.get("rejected_positive_candidate_ids") or [])
    for label, values in (("selected", selected), ("positive", declared_positive), ("rejected_positive", rejected_positive)):
        missing = values - ids
        if missing:
            errors.append(_error("CAPITAL_LIST_UNKNOWN_ID", f"{label} list references unknown candidates", ids=sorted(missing)))
    if declared_positive != positive_ids:
        errors.append(
            _error(
                "POSITIVE_CANDIDATE_LIST_MISMATCH",
                "positive_center_candidate_ids must equal positive research-center risky candidates",
                expected=sorted(positive_ids),
                actual=sorted(declared_positive),
            )
        )
    if rejected_positive != positive_ids - selected:
        errors.append(
            _error(
                "REJECTED_POSITIVE_LIST_MISMATCH",
                "every positive risky candidate not selected must remain explicit",
                expected=sorted(positive_ids - selected),
                actual=sorted(rejected_positive),
            )
        )
    for candidate_id in selected:
        if by_id.get(candidate_id, {}).get("decision_disposition") != "SELECT":
            errors.append(_error("SELECTED_DISPOSITION_MISMATCH", f"selected candidate {candidate_id} must use SELECT"))

    assertions = competition.get("cio_assertions")
    if not isinstance(assertions, dict):
        assertions = {}
    missing_assertions = sorted(REQUIRED_ASSERTIONS - set(assertions))
    false_assertions = sorted(key for key in REQUIRED_ASSERTIONS if assertions.get(key) is not True)
    if missing_assertions:
        errors.append(_error("CIO_ASSERTIONS_MISSING", "required CIO assertions are missing", keys=missing_assertions))
    if false_assertions:
        errors.append(_error("CIO_ASSERTIONS_FALSE", "required CIO assertions must be true", keys=false_assertions))

    portfolio_after = competition.get("portfolio_after")
    required_portfolio_fields = {
        "equity_cny",
        "risky_equity_cny",
        "risky_equity_pct_nav",
        "normal_protection_risk_pct_nav",
        "stress_loss_pct_nav",
        "cash_and_short_duration_pct_nav",
    }
    if not isinstance(portfolio_after, dict) or not required_portfolio_fields.issubset(portfolio_after):
        errors.append(_error("PORTFOLIO_AFTER_INCOMPLETE", "post-decision risk-capacity report is incomplete"))
    else:
        try:
            for key in required_portfolio_fields:
                _number(portfolio_after.get(key), f"portfolio_after.{key}")
            capacities = style.get("risk_capacity") or {}
            normal = _number(portfolio_after.get("normal_protection_risk_pct_nav"), "normal risk")
            stress = _number(portfolio_after.get("stress_loss_pct_nav"), "stress loss")
            if normal > _number(capacities.get("normal_protection_risk_capacity_pct_nav"), "normal capacity"):
                errors.append(_error("NORMAL_RISK_CAPACITY_EXCEEDED", "normal protection risk exceeds active capacity"))
            if stress > _number(capacities.get("stress_loss_capacity_pct_nav"), "stress capacity"):
                errors.append(_error("STRESS_CAPACITY_EXCEEDED", "stress loss exceeds active capacity"))
        except ValueError as exc:
            errors.append(_error("PORTFOLIO_AFTER_NUMBER_INVALID", str(exc)))

    report = {
        "schema": "kat_ashare.cio_capital_competition_validation.v1",
        "status": "FAIL" if errors else "PASS",
        "style_id": style.get("style_id"),
        "alternative_count": len(alternatives),
        "positive_risky_candidate_count": len(positive_ids),
        "selected_candidate_count": len(selected),
        "errors": errors,
    }
    if time_contract is not None:
        report.update(time_contract)
    return report


def print_report(report: dict[str, Any]) -> None:
    print(f"CIO_CAPITAL_COMPETITION_{report.get('status', 'FAIL')}")
    print(
        "style={style_id} alternatives={alternative_count} positive={positive_risky_candidate_count} selected={selected_candidate_count}".format(
            **report
        )
    )
    for item in report.get("errors", []):
        print("ERROR " + json.dumps(item, ensure_ascii=False, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("competition", type=pathlib.Path)
    parser.add_argument("--root", type=pathlib.Path, default=ROOT)
    parser.add_argument("--style", type=pathlib.Path, default=DEFAULT_STYLE)
    args = parser.parse_args(argv)
    report = validate_competition(args.competition, root=args.root, style_path=args.style)
    print_report(report)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
