"""Validate, preview, and apply Colin-confirmed fills and CNY cash events.

The command never contacts a broker or bank. ``validate``, ``dry-run``, and
``cash-preview`` are read-only; mutating commands are intended for an explicit
CIO call.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

try:
    from .account_truth import internal_ledger_enabled, policy_for_state_dir
except ImportError:  # direct script execution
    from account_truth import internal_ledger_enabled, policy_for_state_dir


ROOT = Path(__file__).resolve().parent.parent
FILL_COLUMNS = [
    "ts", "symbol", "side", "shares", "price", "ccy", "venue", "order_ref", "notes",
    "fill_id", "event_type", "reported_at_bj", "name", "instrument_type",
    "settlement_cycle", "sellable_on", "source", "source_ref", "fee_status",
    "fee_cny", "correction_of", "event_schema_version",
]
FILL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{5,127}$")
SYMBOL_PATTERN = re.compile(r"^[0-9]{6}\.(SH|SZ|BJ)$")
CASH_EVENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{5,127}$")
BJ_SUFFIXES = ("+08:00", " BJ")
CENT = Decimal("0.01")


class LedgerError(ValueError):
    pass


class LedgerRecoveryRequired(LedgerError):
    """Raised when an interrupted commit may require manual recovery."""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LedgerError(f"cannot read JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise LedgerError(f"JSON root must be an object: {path}")
    return value


def _decimal(value: Any, field: str, *, zero_ok: bool = True) -> Decimal:
    if isinstance(value, bool):
        raise LedgerError(f"{field} must be numeric")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LedgerError(f"{field} must be numeric") from exc
    if not result.is_finite() or result < 0 or (not zero_ok and result == 0):
        comparator = ">= 0" if zero_ok else "> 0"
        raise LedgerError(f"{field} must be finite and {comparator}")
    return result


def _whole(value: Any, field: str) -> int:
    parsed = _decimal(value, field, zero_ok=False)
    if parsed != parsed.to_integral_value():
        raise LedgerError(f"{field} must be a positive whole number")
    return int(parsed)


def _decimal_text(value: Any, field: str) -> str:
    parsed = _decimal(value, field)
    text = format(parsed.normalize(), "f")
    return "0" if text in {"-0", ""} else text


def _money(value: Any, field: str, *, zero_ok: bool = True) -> Decimal:
    parsed = _decimal(value, field, zero_ok=zero_ok)
    if parsed.as_tuple().exponent < -2:
        raise LedgerError(f"{field} must have at most two decimal places")
    return parsed.quantize(CENT, rounding=ROUND_HALF_UP)


def _signed_money(value: Any, field: str) -> Decimal:
    if isinstance(value, bool):
        raise LedgerError(f"{field} must be numeric")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LedgerError(f"{field} must be numeric") from exc
    if not parsed.is_finite() or parsed.as_tuple().exponent < -2:
        raise LedgerError(f"{field} must be finite with at most two decimal places")
    return parsed.quantize(CENT, rounding=ROUND_HALF_UP)


def _parse_bj(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or len(value.strip()) < 16:
        raise LedgerError(f"{field} must be a non-empty Beijing timestamp")
    raw = value.strip()
    if raw.endswith(" BJ"):
        raw = raw[:-3].strip() + "+08:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise LedgerError(f"{field} must be an ISO timestamp with +08:00 or BJ") from exc
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 8 * 3600:
        raise LedgerError(f"{field} must use Beijing UTC+08:00")
    return parsed


def validate_event(event: dict[str, Any]) -> dict[str, Any]:
    required = {
        "schema_version", "event_type", "fill_id", "side", "filled_at_bj",
        "reported_at_bj", "symbol", "name", "instrument_type",
        "settlement_cycle", "qty", "price", "source", "source_ref",
        "fee_status", "fee_cny", "correction_of",
    }
    optional = {"sellable_on", "order_ref", "note"}
    missing = sorted(required - set(event))
    unknown = sorted(set(event) - required - optional)
    if missing:
        raise LedgerError("fill event missing fields: " + ", ".join(missing))
    if unknown:
        raise LedgerError("fill event has unsupported fields: " + ", ".join(unknown))
    if event.get("schema_version") != 1:
        raise LedgerError("schema_version must be 1")
    if event.get("event_type") not in {"FILL", "CORRECTION"}:
        raise LedgerError("event_type must be FILL or CORRECTION")
    fill_id = event.get("fill_id")
    if not isinstance(fill_id, str) or not FILL_ID_PATTERN.fullmatch(fill_id):
        raise LedgerError("fill_id has an invalid format")
    if event.get("side") not in {"BUY", "SELL"}:
        raise LedgerError("side must be BUY or SELL")
    symbol = event.get("symbol")
    if not isinstance(symbol, str) or not SYMBOL_PATTERN.fullmatch(symbol):
        raise LedgerError("symbol must be a six-digit .SH/.SZ/.BJ code")
    if not isinstance(event.get("name"), str) or not event["name"].strip():
        raise LedgerError("name must be non-empty")
    if event.get("instrument_type") not in {"STOCK", "ETF", "LOF", "BOND", "OTHER"}:
        raise LedgerError("instrument_type is unsupported")
    if event.get("settlement_cycle") not in {"T0", "T1"}:
        raise LedgerError("settlement_cycle must be T0 or T1")
    filled_at = _parse_bj(event.get("filled_at_bj"), "filled_at_bj")
    reported_at = _parse_bj(event.get("reported_at_bj"), "reported_at_bj")
    if reported_at < filled_at:
        raise LedgerError("reported_at_bj cannot precede filled_at_bj")
    _whole(event.get("qty"), "qty")
    _decimal(event.get("price"), "price", zero_ok=False)
    if event.get("source") != "COLIN_CONFIRMED":
        raise LedgerError("source must be COLIN_CONFIRMED")
    if not isinstance(event.get("source_ref"), str) or not event["source_ref"].strip():
        raise LedgerError("source_ref must be non-empty")
    fee_status = event.get("fee_status")
    if fee_status not in {"CONFIRMED", "PENDING_BROKER_STATEMENT"}:
        raise LedgerError("fee_status is unsupported")
    if fee_status == "CONFIRMED":
        if event.get("fee_cny") is None:
            raise LedgerError("CONFIRMED fee_status requires fee_cny")
        _decimal(event.get("fee_cny"), "fee_cny")
    elif event.get("fee_cny") is not None:
        raise LedgerError("pending fee must use fee_cny=null; zero is not confirmation")
    correction_of = event.get("correction_of")
    if event["event_type"] == "CORRECTION":
        if not isinstance(correction_of, str) or not FILL_ID_PATTERN.fullmatch(correction_of):
            raise LedgerError("CORRECTION requires a valid correction_of fill_id")
        if correction_of == fill_id:
            raise LedgerError("a correction cannot target itself")
    elif correction_of is not None:
        raise LedgerError("FILL requires correction_of=null")
    sellable_on = event.get("sellable_on")
    if event["side"] == "BUY" and event["settlement_cycle"] == "T1":
        if not isinstance(sellable_on, str):
            raise LedgerError("T1 BUY requires explicit sellable_on")
        try:
            unlock = date.fromisoformat(sellable_on)
        except ValueError as exc:
            raise LedgerError("sellable_on must be YYYY-MM-DD") from exc
        if unlock <= filled_at.date():
            raise LedgerError("T1 BUY sellable_on must be after the fill date")
    elif sellable_on is not None:
        raise LedgerError("sellable_on must be null except for T1 BUY")
    return copy.deepcopy(event)


def validate_cash_event(event: dict[str, Any]) -> dict[str, Any]:
    """Validate one independently confirmed, non-trade cash event."""
    required = {
        "event_id", "type", "symbol", "amount_cny", "effective_date",
        "received_at_bj", "reported_at_bj", "source", "source_ref",
        "status", "currency",
    }
    optional = {"note", "correction_of", "capital_flow_scope", "application_status"}
    missing = sorted(required - set(event))
    unknown = sorted(set(event) - required - optional)
    if missing:
        raise LedgerError("cash event missing fields: " + ", ".join(missing))
    if unknown:
        raise LedgerError("cash event has unsupported fields: " + ", ".join(unknown))
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not CASH_EVENT_ID_PATTERN.fullmatch(event_id):
        raise LedgerError("cash event_id has an invalid format")
    event_type = event.get("type")
    if event_type not in {"CASH_DIVIDEND", "DEPOSIT", "WITHDRAWAL", "CANCELLATION"}:
        raise LedgerError(
            "cash event type must be CASH_DIVIDEND, DEPOSIT, WITHDRAWAL, or CANCELLATION"
        )
    symbol = event.get("symbol")
    if event_type == "CASH_DIVIDEND":
        if not isinstance(symbol, str) or not SYMBOL_PATTERN.fullmatch(symbol):
            raise LedgerError("cash dividend symbol must be a six-digit .SH/.SZ/.BJ code")
    elif symbol is not None:
        raise LedgerError("non-dividend cash event symbol must be null")
    if event_type == "CANCELLATION":
        if event.get("amount_cny") is not None:
            raise LedgerError("CANCELLATION requires amount_cny=null")
    else:
        _money(event.get("amount_cny"), "cash event amount_cny", zero_ok=False)
    effective_raw = event.get("effective_date")
    effective_date = None
    if effective_raw is not None:
        try:
            effective_date = date.fromisoformat(str(effective_raw))
        except ValueError as exc:
            raise LedgerError("cash event effective_date must be YYYY-MM-DD or null") from exc
    reported_at = _parse_bj(event.get("reported_at_bj"), "cash event reported_at_bj")
    received_raw = event.get("received_at_bj")
    if received_raw is not None:
        received_at = _parse_bj(received_raw, "cash event received_at_bj")
        if received_at > reported_at:
            raise LedgerError("cash event received_at_bj cannot follow reported_at_bj")
    if effective_date is not None and effective_date > reported_at.date():
        raise LedgerError("cash event effective_date cannot follow reported_at_bj")
    if event.get("source") != "COLIN_CONFIRMED":
        raise LedgerError("cash event source must be COLIN_CONFIRMED")
    if not isinstance(event.get("source_ref"), str) or not event["source_ref"].strip():
        raise LedgerError("cash event source_ref must be non-empty")
    if event.get("status") != "CONFIRMED":
        raise LedgerError("cash event status must be CONFIRMED")
    if event.get("currency") != "CNY":
        raise LedgerError("cash event currency must be CNY")
    correction_of = event.get("correction_of")
    if event_type == "CANCELLATION" and not correction_of:
        raise LedgerError("CANCELLATION requires correction_of")
    if correction_of is not None:
        if not isinstance(correction_of, str) or not CASH_EVENT_ID_PATTERN.fullmatch(correction_of):
            raise LedgerError("cash event correction_of has an invalid format")
        if correction_of == event_id:
            raise LedgerError("cash event cannot correct itself")
    scope = event.get("capital_flow_scope")
    if event_type in {"DEPOSIT", "WITHDRAWAL"}:
        if scope != "EXTERNAL_MANAGED_CAPITAL":
            raise LedgerError(
                "DEPOSIT/WITHDRAWAL require capital_flow_scope=EXTERNAL_MANAGED_CAPITAL"
            )
    elif scope not in {None, ""}:
        raise LedgerError("capital_flow_scope is only valid for DEPOSIT/WITHDRAWAL")
    application_status = event.get("application_status", "APPLIED")
    if application_status not in {"APPLIED", "PENDING_RECONCILIATION"}:
        raise LedgerError("cash event application_status is unsupported")
    if "note" in event and event["note"] is not None and not isinstance(event["note"], str):
        raise LedgerError("cash event note must be a string or null")
    return copy.deepcopy(event)


def _cash_event_fingerprint(event: dict[str, Any]) -> dict[str, Any]:
    """Normalize numeric spelling so 240, 240.0, and "240" are idempotent."""
    value = copy.deepcopy(event)
    if value.get("amount_cny") is not None:
        value["amount_cny"] = _decimal_text(value["amount_cny"], "cash event amount_cny")
    value.pop("application_status", None)
    value.setdefault("correction_of", None)
    value.setdefault("capital_flow_scope", None)
    return value


def read_cash_events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    root = _read_json(path)
    if root.get("schema_version") != 1:
        raise LedgerError("cash events ledger schema_version must be 1")
    if set(root) != {"schema_version", "events"}:
        raise LedgerError("cash events ledger must contain exactly schema_version and events")
    raw_events = root.get("events")
    if not isinstance(raw_events, list):
        raise LedgerError("cash events ledger events must be an array")
    events = []
    for index, event in enumerate(raw_events):
        if not isinstance(event, dict):
            raise LedgerError(f"cash events[{index}] must be an object")
        try:
            events.append(validate_cash_event(event))
        except LedgerError as exc:
            raise LedgerError(f"invalid cash event at index {index}: {exc}") from exc
    return events


def _active_cash_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    replacement: dict[str, str] = {}
    for event in events:
        event_id = event["event_id"]
        if event_id in by_id:
            if _cash_event_fingerprint(by_id[event_id]) != _cash_event_fingerprint(event):
                raise LedgerError(f"duplicate cash event_id has conflicting payload: {event_id}")
            continue
        by_id[event_id] = event
        target = event.get("correction_of")
        if target and event.get("application_status", "APPLIED") == "APPLIED":
            if target not in by_id:
                raise LedgerError(f"cash correction target does not precede correction: {target}")
            if target in replacement:
                raise LedgerError(f"cash event already has a correction: {target}")
            replacement[target] = event_id
    active = [
        event for event_id, event in by_id.items()
        if event_id not in replacement
        and event.get("type") != "CANCELLATION"
        and event.get("application_status", "APPLIED") == "APPLIED"
    ]
    active.sort(
        key=lambda event: (
            _parse_bj(event["received_at_bj"], "cash event received_at_bj")
            if event.get("received_at_bj") is not None
            else _parse_bj(event["reported_at_bj"], "cash event reported_at_bj"),
            event["event_id"],
        )
    )
    return active


def _cash_event_signed_amount(event: dict[str, Any]) -> Decimal:
    amount = _money(event["amount_cny"], "cash event amount_cny", zero_ok=False)
    return -amount if event["type"] == "WITHDRAWAL" else amount


def _cash_metrics(events: list[dict[str, Any]]) -> dict[str, Any]:
    active = _active_cash_events(events)
    deposits = sum(
        (_money(e["amount_cny"], "deposit amount", zero_ok=False) for e in active if e["type"] == "DEPOSIT"),
        Decimal("0"),
    )
    withdrawals = sum(
        (_money(e["amount_cny"], "withdrawal amount", zero_ok=False) for e in active if e["type"] == "WITHDRAWAL"),
        Decimal("0"),
    )
    dividends = sum(
        (_money(e["amount_cny"], "dividend amount", zero_ok=False) for e in active if e["type"] == "CASH_DIVIDEND"),
        Decimal("0"),
    )
    pending_ids = [
        e["event_id"] for e in events
        if e.get("application_status") == "PENDING_RECONCILIATION"
        and e["event_id"] not in {
            item.get("correction_of") for item in events
            if item.get("correction_of")
            and item.get("application_status", "APPLIED") == "APPLIED"
        }
    ]
    return {
        "active": active,
        "deposits": deposits,
        "withdrawals": withdrawals,
        "dividends": dividends,
        "external_net": deposits - withdrawals,
        "cash_net": deposits - withdrawals + dividends,
        "pending_ids": pending_ids,
    }


def validate_baseline(baseline: dict[str, Any]) -> None:
    required = {
        "schema_version", "policy_ref", "captured_at_bj", "baseline_source_ref",
        "account", "positions", "ordinary_orders",
    }
    if baseline.get("schema_version") != 1 or not required.issubset(baseline):
        raise LedgerError("internal ledger baseline is missing required v1 fields")
    if baseline.get("policy_ref") != "state/account_truth_policy.json":
        raise LedgerError("baseline policy_ref must be state/account_truth_policy.json")
    _parse_bj(baseline.get("captured_at_bj"), "baseline.captured_at_bj")
    if not isinstance(baseline.get("account"), dict):
        raise LedgerError("baseline.account must be an object")
    positions = baseline.get("positions")
    if not isinstance(positions, dict) or not isinstance(positions.get("positions"), list):
        raise LedgerError("baseline.positions.positions must be an array")
    orders = baseline.get("ordinary_orders")
    if not isinstance(orders, dict):
        raise LedgerError("baseline.ordinary_orders must be an object")
    if orders.get("status") == "UNKNOWN":
        if orders.get("count") is not None:
            raise LedgerError("UNKNOWN ordinary orders require count=null")
    elif orders.get("status") == "COLIN_CONFIRMED":
        count = orders.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise LedgerError("COLIN_CONFIRMED ordinary orders require a nonnegative count")
    else:
        raise LedgerError("ordinary order status must be UNKNOWN or COLIN_CONFIRMED")


def _event_to_row(event: dict[str, Any]) -> dict[str, str]:
    fee = event.get("fee_cny")
    return {
        "ts": event["filled_at_bj"], "symbol": event["symbol"], "side": event["side"],
        "shares": str(_whole(event["qty"], "qty")),
        "price": _decimal_text(event["price"], "price"), "ccy": "CNY",
        "venue": "internal_ledger", "order_ref": event.get("order_ref") or "",
        "notes": event.get("note") or "", "fill_id": event["fill_id"],
        "event_type": event["event_type"], "reported_at_bj": event["reported_at_bj"],
        "name": event["name"], "instrument_type": event["instrument_type"],
        "settlement_cycle": event["settlement_cycle"],
        "sellable_on": event.get("sellable_on") or "", "source": event["source"],
        "source_ref": event["source_ref"], "fee_status": event["fee_status"],
        "fee_cny": "" if fee is None else _decimal_text(fee, "fee_cny"),
        "correction_of": event.get("correction_of") or "",
        "event_schema_version": str(event["schema_version"]),
    }


def _row_to_event(row: dict[str, str]) -> dict[str, Any] | None:
    if not str(row.get("fill_id") or "").strip():
        return None
    event = {
        "schema_version": int(row.get("event_schema_version") or 0),
        "event_type": row.get("event_type"), "fill_id": row.get("fill_id"),
        "side": row.get("side"), "filled_at_bj": row.get("ts"),
        "reported_at_bj": row.get("reported_at_bj"), "symbol": row.get("symbol"),
        "name": row.get("name"), "instrument_type": row.get("instrument_type"),
        "settlement_cycle": row.get("settlement_cycle"),
        "sellable_on": row.get("sellable_on") or None,
        "qty": int(row.get("shares") or 0), "price": row.get("price"),
        "source": row.get("source"), "source_ref": row.get("source_ref"),
        "order_ref": row.get("order_ref") or None, "fee_status": row.get("fee_status"),
        "fee_cny": row.get("fee_cny") if row.get("fee_cny") not in {None, ""} else None,
        "correction_of": row.get("correction_of") or None,
        "note": row.get("notes") or None,
    }
    return validate_event(event)


def read_fill_rows(path: Path) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    if not path.exists():
        return [], []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise LedgerError("fills ledger has no header")
            rows = [dict(row) for row in reader]
    except (OSError, UnicodeError, csv.Error) as exc:
        raise LedgerError(f"cannot read fills ledger: {exc}") from exc
    events = []
    for index, row in enumerate(rows, 2):
        try:
            parsed = _row_to_event(row)
        except (LedgerError, ValueError) as exc:
            raise LedgerError(f"invalid internal fill at ledger row {index}: {exc}") from exc
        if parsed is not None:
            events.append(parsed)
    return rows, events


def _active_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    replacement: dict[str, str] = {}
    for event in events:
        fill_id = event["fill_id"]
        if fill_id in by_id:
            if by_id[fill_id] != event:
                raise LedgerError(f"duplicate fill_id has conflicting payload: {fill_id}")
            continue
        by_id[fill_id] = event
        target = event.get("correction_of")
        if target:
            if target not in by_id:
                raise LedgerError(f"correction target does not precede correction: {target}")
            if target in replacement:
                raise LedgerError(f"fill already has a correction: {target}")
            replacement[target] = fill_id
    active = [event for event in by_id.values() if event["fill_id"] not in replacement]
    active.sort(key=lambda event: (_parse_bj(event["filled_at_bj"], "filled_at_bj"), event["fill_id"]))
    return active


def _release_unlocks(position: dict[str, Any], on_date: date) -> None:
    pending = position.get("internal_t1_unlocks") or []
    retained = []
    released = 0
    for item in pending:
        unlock_date = date.fromisoformat(str(item["sellable_on"]))
        if unlock_date <= on_date:
            released += _whole(item["qty"], "internal_t1_unlocks.qty")
        else:
            retained.append(item)
    if released:
        position["sellable_shares_today"] = int(position.get("sellable_shares_today") or 0) + released
    position["internal_t1_unlocks"] = retained


def _cash_event_accounting_time(event: dict[str, Any]) -> datetime:
    """Use actual receipt time when known, otherwise the conservative report time."""
    if event.get("received_at_bj") is not None:
        return _parse_bj(event["received_at_bj"], "cash event received_at_bj")
    return _parse_bj(event["reported_at_bj"], "cash event reported_at_bj")


def replay(
    baseline: dict[str, Any],
    events: list[dict[str, Any]],
    cash_events: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    validate_baseline(baseline)
    account = copy.deepcopy(baseline["account"])
    positions_root = copy.deepcopy(baseline["positions"])
    positions = positions_root["positions"]
    active_fills = _active_events(events)
    cash_metrics = _cash_metrics(cash_events or [])
    active_cash = cash_metrics["active"]
    baseline_time = _parse_bj(baseline["captured_at_bj"], "baseline.captured_at_bj")
    for cash_event in active_cash:
        reported_at = _parse_bj(
            cash_event["reported_at_bj"], "cash event reported_at_bj"
        )
        if reported_at <= baseline_time:
            raise LedgerError(
                f"cash event {cash_event['event_id']} was reported no later than the immutable "
                "baseline; CIO must audit whether it is already included"
            )

    # Audit cash availability in accounting order.  When actual receipt time is
    # unknown, the event becomes spendable only at Colin's report time; this
    # prevents a later-reported dividend from funding an earlier fill.
    cash_cursor = _decimal(account.get("available_capital"), "account.available_capital")
    cash_timeline: list[tuple[datetime, int, dict[str, Any]]] = []
    cash_timeline.extend(
        (_cash_event_accounting_time(event), 0, event) for event in active_cash
    )
    cash_timeline.extend(
        (_parse_bj(event["filled_at_bj"], "filled_at_bj"), 1, event)
        for event in active_fills
    )
    for _, kind, event in sorted(cash_timeline, key=lambda item: (item[0], item[1])):
        if kind == 0:
            cash_cursor += _cash_event_signed_amount(event)
            if cash_cursor < 0:
                raise LedgerError(
                    f"cash event {event['event_id']} would make internal cash negative"
                )
            continue
        qty = _whole(event["qty"], "qty")
        gross = _decimal(event["price"], "price", zero_ok=False) * qty
        fee = (
            _decimal(event["fee_cny"], "fee_cny")
            if event["fee_status"] == "CONFIRMED"
            else Decimal("0")
        )
        if event["side"] == "BUY":
            if cash_cursor < gross + fee:
                raise LedgerError(f"insufficient internal cash for {event['fill_id']}")
            cash_cursor -= gross + fee
        else:
            cash_cursor += gross - fee

    confirmed_cash_dividend = cash_metrics["dividends"]
    account["available_capital"] = float(
        _decimal(account.get("available_capital"), "account.available_capital")
        + cash_metrics["cash_net"]
    )
    pending_fees: list[str] = []
    historical_pending_fee_positions = sorted(
        str(row.get("symbol"))
        for row in positions
        if str(row.get("fees_status") or "").strip().lower()
        not in {"confirmed", "final", "settled"}
    )
    realized_before_fees = Decimal("0")
    confirmed_event_fees = Decimal("0")
    latest_reported = baseline["captured_at_bj"]
    internally_created_symbols: set[str] = set()

    for event in active_fills:
        event_date = _parse_bj(event["filled_at_bj"], "filled_at_bj").date()
        for row in positions:
            _release_unlocks(row, event_date)
        symbol = event["symbol"]
        qty = _whole(event["qty"], "qty")
        price = _decimal(event["price"], "price", zero_ok=False)
        gross = price * qty
        fee = _decimal(event["fee_cny"], "fee_cny") if event["fee_status"] == "CONFIRMED" else Decimal("0")
        confirmed_event_fees += fee
        row = next((item for item in positions if item.get("symbol") == symbol), None)
        cash = _decimal(account.get("available_capital"), "account.available_capital")

        if event["side"] == "BUY":
            cash_out = gross + fee
            if cash < cash_out:
                raise LedgerError(f"insufficient internal cash for {event['fill_id']}")
            account["available_capital"] = float(cash - cash_out)
            if row is None:
                row = {
                    "symbol": symbol, "name": event["name"], "side": "LONG",
                    "shares": 0, "entry_price": 0.0, "currency": "CNY",
                    "cost_basis_cny": 0.0,
                    "fees_cny": (
                        float(fee) if event["fee_status"] == "CONFIRMED" else None
                    ),
                    "fees_status": event["fee_status"],
                    "sellable_shares_today": 0,
                    "instrument_type": event["instrument_type"],
                    "settlement_cycle": event["settlement_cycle"],
                }
                positions.append(row)
                internally_created_symbols.add(symbol)
            elif symbol in internally_created_symbols:
                # Only positions created after the immutable baseline use this
                # normalized aggregate.  Baseline rows can carry richer legacy
                # fee provenance and must retain it unchanged.
                if (
                    row.get("fees_status") == "CONFIRMED"
                    and event["fee_status"] == "CONFIRMED"
                ):
                    row["fees_cny"] = float(
                        _decimal(row.get("fees_cny") or 0, f"{symbol}.fees_cny")
                        + fee
                    )
                else:
                    row["fees_cny"] = None
                    row["fees_status"] = "PENDING_BROKER_STATEMENT"
            if row.get("settlement_cycle") not in {None, event["settlement_cycle"]}:
                raise LedgerError(f"settlement cycle conflict for {symbol}")
            old_qty = _whole(row.get("shares"), f"{symbol}.shares") if row.get("shares") else 0
            old_cost = _decimal(row.get("cost_basis_cny") or 0, f"{symbol}.cost_basis_cny")
            # Canonical cost_basis_cny is gross execution cost.  Fees remain a
            # separate field because historical lots have pending statements.
            new_cost = old_cost + gross
            row["shares"] = old_qty + qty
            row["cost_basis_cny"] = float(new_cost)
            row["entry_price"] = float(new_cost / (old_qty + qty))
            if fee:
                row["internal_ledger_confirmed_fees_cny"] = float(
                    _decimal(row.get("internal_ledger_confirmed_fees_cny") or 0, "confirmed fees") + fee
                )
            row["instrument_type"] = event["instrument_type"]
            row["settlement_cycle"] = event["settlement_cycle"]
            if event["settlement_cycle"] == "T0":
                row["sellable_shares_today"] = int(row.get("sellable_shares_today") or 0) + qty
            else:
                unlocks = row.setdefault("internal_t1_unlocks", [])
                unlocks.append({"qty": qty, "sellable_on": event["sellable_on"], "fill_id": event["fill_id"]})
        else:
            if row is None:
                raise LedgerError(f"SELL has no internal position: {symbol}")
            held = _whole(row.get("shares"), f"{symbol}.shares")
            sellable = int(row.get("sellable_shares_today") or 0)
            if qty > held:
                raise LedgerError(f"oversell blocked for {symbol}: {qty} > held {held}")
            if qty > sellable:
                raise LedgerError(f"T+1/sellable block for {symbol}: {qty} > sellable {sellable}")
            avg_cost = _decimal(row.get("cost_basis_cny") or 0, f"{symbol}.cost_basis_cny") / held
            released_cost = avg_cost * qty
            account["available_capital"] = float(cash + gross - fee)
            realized_before_fees += gross - released_cost
            row["shares"] = held - qty
            row["sellable_shares_today"] = sellable - qty
            row["cost_basis_cny"] = float(_decimal(row.get("cost_basis_cny") or 0, "cost") - released_cost)
            if row["shares"] == 0:
                positions.remove(row)
            else:
                row["entry_price"] = float(_decimal(row["cost_basis_cny"], "cost") / row["shares"])

        if event["fee_status"] == "PENDING_BROKER_STATEMENT":
            pending_fees.append(event["fill_id"])
        latest_reported = max(latest_reported, event["reported_at_bj"])

    deployed_cost = sum((_decimal(row.get("cost_basis_cny") or 0, "cost_basis_cny") for row in positions), Decimal("0"))
    # ``account.deployed`` is the canonical open-position cost projection used
    # by desk boot and the dashboard.  It must be rebuilt from replayed lots,
    # just like the more explicit internal-ledger metric, rather than retaining
    # the immutable baseline value across later buys and sells.
    account["deployed"] = float(deployed_cost)
    account["account_truth_mode"] = "COLIN_CONFIRMED_INTERNAL_LEDGER"
    all_fees_confirmed = not pending_fees and not historical_pending_fee_positions
    account["internal_ledger"] = {
        "schema_version": 1,
        "baseline_ref": "state/internal_ledger_baseline.json",
        "last_fill_reported_at_bj": latest_reported if events else None,
        "effective_event_count": len(active_fills),
        "cash_events_ref": "ledger/cash_events.json",
        "applied_cash_event_ids": [event["event_id"] for event in active_cash],
        "confirmed_cash_dividend_cny": float(confirmed_cash_dividend),
        "post_baseline_external_deposits_cny": float(cash_metrics["deposits"]),
        "post_baseline_external_withdrawals_cny": float(cash_metrics["withdrawals"]),
        "post_baseline_net_external_flow_cny": float(cash_metrics["external_net"]),
        "pending_cash_event_ids": cash_metrics["pending_ids"],
        "last_cash_event_reported_at_bj": max(
            (event["reported_at_bj"] for event in active_cash), default=None
        ),
        "cash_event_timing_uncertain_ids": [
            event["event_id"] for event in active_cash
            if event.get("received_at_bj") is None
        ],
        "pending_fee_fill_ids": pending_fees,
        "historical_pending_fee_positions": historical_pending_fee_positions,
        "fees_status": "CONFIRMED" if all_fees_confirmed else "PENDING_BROKER_STATEMENT",
        "cash_basis": "NET_CONFIRMED_FEES" if all_fees_confirmed else "PROVISIONAL_BEFORE_PENDING_FEES",
        "ordinary_orders": copy.deepcopy(baseline["ordinary_orders"]),
        "realized_pnl_before_fees_cny": float(realized_before_fees),
        "confirmed_event_fees_cny": float(confirmed_event_fees),
        "deployed_cost_cny": float(deployed_cost),
    }
    positions_root["internal_ledger"] = {
        "baseline_ref": "state/internal_ledger_baseline.json",
        "effective_event_count": len(active_fills),
        "pending_fee_fill_ids": pending_fees,
    }
    summary = {
        "cash_cny": account["available_capital"], "deployed_cost_cny": float(deployed_cost),
        "positions": len(positions), "pending_fee_fill_ids": pending_fees,
        "historical_pending_fee_positions": historical_pending_fee_positions,
        "ordinary_orders": baseline["ordinary_orders"],
        "cash_event_count": len(active_cash),
        "cash_event_ids": [event["event_id"] for event in active_cash],
        "confirmed_cash_dividend_cny": float(confirmed_cash_dividend),
        "external_deposits_cny": float(cash_metrics["deposits"]),
        "external_withdrawals_cny": float(cash_metrics["withdrawals"]),
        "net_external_flow_cny": float(cash_metrics["external_net"]),
        "pending_cash_event_ids": cash_metrics["pending_ids"],
    }
    return account, positions_root, summary


def _projection(value: dict[str, Any], kind: str) -> Any:
    if kind == "account":
        ledger_meta = value.get("internal_ledger")
        deployed = value.get("deployed")
        return {
            "available_capital": value.get("available_capital"),
            "deployed": deployed,
            "deployed_cost_cny": (
                ledger_meta.get("deployed_cost_cny", deployed)
                if isinstance(ledger_meta, dict)
                else deployed
            ),
        }
    return sorted([
        {
            "symbol": row.get("symbol"), "shares": row.get("shares"),
            "sellable_shares_today": row.get("sellable_shares_today"),
            "cost_basis_cny": row.get("cost_basis_cny"),
            "fees_cny": row.get("fees_cny"),
            "fees_status": row.get("fees_status"),
            "internal_ledger_confirmed_fees_cny": row.get(
                "internal_ledger_confirmed_fees_cny"
            ),
            "internal_t1_unlocks": row.get("internal_t1_unlocks") or [],
        }
        for row in value.get("positions", [])
    ], key=lambda row: str(row.get("symbol") or ""))


def _merge_accounting_projection(
    current_account: dict[str, Any],
    current_positions: dict[str, Any],
    replayed_account: dict[str, Any],
    replayed_positions: dict[str, Any],
    event: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Merge only accounting fields, preserving later CIO-managed metadata."""
    account = copy.deepcopy(current_account)
    positions_root = copy.deepcopy(current_positions)
    account["available_capital"] = replayed_account["available_capital"]
    account["deployed"] = replayed_account["deployed"]
    account["account_truth_mode"] = "COLIN_CONFIRMED_INTERNAL_LEDGER"
    existing_ledger_meta = account.get("internal_ledger")
    merged_ledger_meta = copy.deepcopy(existing_ledger_meta) if isinstance(existing_ledger_meta, dict) else {}
    merged_ledger_meta.update(replayed_account["internal_ledger"])
    merged_ledger_meta["last_fill_id"] = event["fill_id"]
    merged_ledger_meta["last_fill_reported_at_bj"] = event["reported_at_bj"]
    account["internal_ledger"] = merged_ledger_meta

    current_by_symbol = {
        str(row.get("symbol")): row for row in positions_root.get("positions", [])
    }
    replayed_by_symbol = {
        str(row.get("symbol")): row for row in replayed_positions.get("positions", [])
    }
    accounting_fields = {
        "shares", "entry_price", "cost_basis_cny", "sellable_shares_today",
        "instrument_type", "settlement_cycle", "internal_t1_unlocks",
        "internal_ledger_confirmed_fees_cny", "fees_cny", "fees_status",
    }
    merged_rows = []
    for symbol, replayed in replayed_by_symbol.items():
        current = copy.deepcopy(current_by_symbol.get(symbol) or replayed)
        for field in accounting_fields:
            if field in replayed:
                current[field] = copy.deepcopy(replayed[field])
            elif field in current and field.startswith("internal_"):
                current.pop(field, None)
        merged_rows.append(current)
    positions_root["positions"] = sorted(merged_rows, key=lambda row: str(row.get("symbol") or ""))
    existing_positions_meta = positions_root.get("internal_ledger")
    merged_positions_meta = copy.deepcopy(existing_positions_meta) if isinstance(existing_positions_meta, dict) else {}
    merged_positions_meta.update(replayed_positions.get("internal_ledger") or {})
    merged_positions_meta["last_fill_id"] = event["fill_id"]
    positions_root["internal_ledger"] = merged_positions_meta
    return account, positions_root


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _cash_ledger_bytes(events: list[dict[str, Any]]) -> bytes:
    return _json_bytes({"schema_version": 1, "events": events})


def _csv_bytes(rows: list[dict[str, str]]) -> bytes:
    import io
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FILL_COLUMNS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({field: row.get(field, "") for field in FILL_COLUMNS})
    return output.getvalue().encode("utf-8")


def _hash(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def _replace_all(payloads: dict[Path, bytes], expected_hashes: dict[Path, str | None]) -> None:
    for path, expected in expected_hashes.items():
        if _hash(path) != expected:
            raise LedgerError(f"concurrent modification detected: {path}")
    originals = {path: path.read_bytes() if path.exists() else None for path in payloads}
    staged: dict[Path, Path] = {}
    replaced: list[Path] = []
    try:
        for path, data in payloads.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f"{path.name}.tmp.{os.getpid()}")
            temporary.write_bytes(data)
            staged[path] = temporary
        for path, temporary in staged.items():
            os.replace(temporary, path)
            replaced.append(path)
        for path, data in payloads.items():
            if path.read_bytes() != data:
                raise LedgerError(f"write verification failed: {path}")
    except BaseException as commit_exc:
        rollback_errors = []
        for path in reversed(replaced):
            try:
                original = originals[path]
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    recovery = path.with_name(f"{path.name}.rollback.{os.getpid()}")
                    recovery.write_bytes(original)
                    os.replace(recovery, path)
            except BaseException as rollback_exc:
                rollback_errors.append(f"{path}: {rollback_exc}")
        if rollback_errors:
            raise LedgerRecoveryRequired(
                "commit failed and rollback is incomplete; keep apply lock and inspect: "
                + "; ".join(rollback_errors)
            ) from commit_exc
        raise
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


def _run_unlocked(
    command: str,
    fill_path: Path,
    state_dir: Path,
    fills_path: Path,
    cash_events_path: Path,
) -> dict[str, Any]:
    policy = policy_for_state_dir(state_dir)
    if not internal_ledger_enabled(policy):
        raise LedgerError("COLIN_CONFIRMED_INTERNAL_LEDGER policy is not active")
    baseline_path = ROOT / str(policy["baseline_ref"])
    baseline = _read_json(baseline_path)
    validate_baseline(baseline)
    event = validate_event(_read_json(fill_path))
    if _parse_bj(event["filled_at_bj"], "filled_at_bj") <= _parse_bj(
        baseline["captured_at_bj"], "baseline.captured_at_bj"
    ):
        raise LedgerError(
            "fill time is not after the immutable baseline; CIO must first audit "
            "whether it is already included or create a baseline-adjustment record"
        )
    # Capture the exact source hashes before parsing.  Apply must compare these
    # hashes immediately before replacement so a concurrent non-ledger writer
    # cannot be silently overwritten.
    account_path = state_dir / "account.json"
    positions_path = state_dir / "positions.json"
    source_hashes = {
        account_path: _hash(account_path),
        positions_path: _hash(positions_path),
        fills_path: _hash(fills_path),
        cash_events_path: _hash(cash_events_path),
    }
    rows, existing_events = read_fill_rows(fills_path)
    cash_events = read_cash_events(cash_events_path)
    same_id = next((item for item in existing_events if item["fill_id"] == event["fill_id"]), None)
    if same_id is not None:
        if _event_to_row(same_id) != _event_to_row(event):
            raise LedgerError(f"fill_id already exists with different payload: {event['fill_id']}")
        _, _, summary = replay(baseline, existing_events, cash_events)
        return {"status": "ALREADY_APPLIED", "fill_id": event["fill_id"], "summary": summary}

    account_before, positions_before, _ = replay(baseline, existing_events, cash_events)
    current_account = _read_json(account_path)
    current_positions = _read_json(positions_path)
    if _projection(current_account, "account") != _projection(account_before, "account"):
        raise LedgerError("current account does not reconcile to baseline plus existing internal fills")
    current_positions_for_reconciliation = copy.deepcopy(current_positions)
    event_date = _parse_bj(event["filled_at_bj"], "filled_at_bj").date()
    for position in positions_before.get("positions", []):
        _release_unlocks(position, event_date)
    for position in current_positions_for_reconciliation.get("positions", []):
        _release_unlocks(position, event_date)
    if _projection(current_positions_for_reconciliation, "positions") != _projection(positions_before, "positions"):
        raise LedgerError("current positions do not reconcile to baseline plus existing internal fills")

    new_events = existing_events + [event]
    replayed_account_after, replayed_positions_after, summary = replay(
        baseline, new_events, cash_events
    )
    account_after, positions_after = _merge_accounting_projection(
        current_account,
        current_positions,
        replayed_account_after,
        replayed_positions_after,
        event,
    )
    result = {"status": "VALID" if command == "validate" else "DRY_RUN", "fill_id": event["fill_id"], "summary": summary}
    if command != "apply":
        return result

    new_rows = rows + [_event_to_row(event)]
    payloads = {
        account_path: _json_bytes(account_after),
        positions_path: _json_bytes(positions_after),
        fills_path: _csv_bytes(new_rows),
    }
    _replace_all(payloads, source_hashes)
    reread_rows, reread_events = read_fill_rows(fills_path)
    if not reread_rows or not any(item["fill_id"] == event["fill_id"] for item in reread_events):
        raise LedgerError("fill read-back verification failed")
    if _projection(_read_json(account_path), "account") != _projection(account_after, "account"):
        raise LedgerError("account read-back verification failed")
    if _projection(_read_json(positions_path), "positions") != _projection(positions_after, "positions"):
        raise LedgerError("positions read-back verification failed")
    result["status"] = "APPLIED"
    return result


def run(
    command: str,
    fill_path: Path,
    state_dir: Path,
    fills_path: Path,
    cash_events_path: Path | None = None,
) -> dict[str, Any]:
    cash_path = cash_events_path or fills_path.parent / "cash_events.json"
    if command != "apply":
        return _run_unlocked(command, fill_path, state_dir, fills_path, cash_path)
    lock_path = state_dir / "internal_ledger.apply.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise LedgerRecoveryRequired(
            f"apply lock exists; another writer or crash recovery is pending: {lock_path}"
        ) from exc
    clear_lock = True
    try:
        os.write(
            descriptor,
            json.dumps(
                {"pid": os.getpid(), "fill": str(fill_path), "status": "IN_PROGRESS"},
                ensure_ascii=True,
            ).encode("ascii"),
        )
        os.close(descriptor)
        descriptor = -1
        return _run_unlocked(command, fill_path, state_dir, fills_path, cash_path)
    except LedgerRecoveryRequired:
        clear_lock = False
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if clear_lock:
            lock_path.unlink(missing_ok=True)


def validate_baseline_command(state_dir: Path) -> dict[str, Any]:
    policy = policy_for_state_dir(state_dir)
    if not internal_ledger_enabled(policy):
        raise LedgerError("COLIN_CONFIRMED_INTERNAL_LEDGER policy is not active")
    baseline_path = ROOT / str(policy["baseline_ref"])
    baseline = _read_json(baseline_path)
    validate_baseline(baseline)
    account = baseline["account"]
    positions = baseline["positions"]["positions"]
    return {
        "status": "BASELINE_VALID",
        "baseline_ref": policy["baseline_ref"],
        "captured_at_bj": baseline["captured_at_bj"],
        "cash_cny": float(_decimal(account.get("available_capital"), "baseline.account.available_capital")),
        "positions": len([row for row in positions if _decimal(row.get("shares") or 0, "shares") > 0]),
        "ordinary_orders": baseline["ordinary_orders"],
    }


def reconcile_command(
    state_dir: Path,
    fills_path: Path,
    cash_events_path: Path,
) -> dict[str, Any]:
    """Verify canonical accounting fields against baseline plus all ledgers."""
    policy = policy_for_state_dir(state_dir)
    if not internal_ledger_enabled(policy):
        raise LedgerError("COLIN_CONFIRMED_INTERNAL_LEDGER policy is not active")
    baseline = _read_json(ROOT / str(policy["baseline_ref"]))
    validate_baseline(baseline)
    _, fill_events = read_fill_rows(fills_path)
    cash_events = read_cash_events(cash_events_path)
    expected_account, expected_positions, summary = replay(
        baseline, fill_events, cash_events
    )
    current_account = _read_json(state_dir / "account.json")
    current_positions = _read_json(state_dir / "positions.json")
    if _projection(current_account, "account") != _projection(expected_account, "account"):
        raise LedgerError(
            "current account does not reconcile to baseline plus internal fills and cash events"
        )
    if _projection(current_positions, "positions") != _projection(
        expected_positions, "positions"
    ):
        raise LedgerError(
            "current positions do not reconcile to baseline plus internal fills and cash events"
        )
    return {"status": "LEDGER_RECONCILED", "summary": summary}


def _cash_result(
    status: str,
    event: dict[str, Any],
    account_before: dict[str, Any],
    account_after: dict[str, Any],
    external_flow_delta: Decimal,
    *,
    risk_reset_required: bool = False,
    reason: str | None = None,
) -> dict[str, Any]:
    principal_before = _signed_money(
        account_before.get("principal_cny"), "account.principal_cny"
    )
    principal_after = _signed_money(
        account_after.get("principal_cny"), "account.principal_cny"
    )
    equity_after = _signed_money(account_after.get("equity_cny"), "account.equity_cny")
    simple_return = None
    if principal_after > 0:
        simple_return = float(
            ((equity_after - principal_after) / principal_after * Decimal("100"))
            .quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        )
    result = {
        "status": status,
        "event_id": event["event_id"],
        "event_type": event["type"],
        "cash_before_cny": float(
            _money(account_before.get("available_capital"), "account.available_capital")
        ),
        "cash_after_cny": float(
            _money(account_after.get("available_capital"), "account.available_capital")
        ),
        "net_principal_before_cny": float(principal_before),
        "net_principal_after_cny": float(principal_after),
        "external_flow_delta_cny": float(external_flow_delta),
        "simple_return_pct": simple_return,
        "risk_reset_required": risk_reset_required,
    }
    if reason:
        result["reason"] = reason
    return result


def _cash_account_after(
    current: dict[str, Any],
    replayed: dict[str, Any],
    event: dict[str, Any],
    external_flow_delta: Decimal,
) -> tuple[dict[str, Any], bool]:
    account = copy.deepcopy(current)
    account["available_capital"] = replayed["available_capital"]
    account["deployed"] = replayed["deployed"]
    account["account_truth_mode"] = "COLIN_CONFIRMED_INTERNAL_LEDGER"

    principal = _signed_money(account.get("principal_cny"), "account.principal_cny")
    contributed = _signed_money(
        account.get("contributed_capital_cny"), "account.contributed_capital_cny"
    )
    equity = _signed_money(account.get("equity_cny"), "account.equity_cny")
    hwm = _signed_money(account.get("hwm_cny"), "account.hwm_cny")
    hard_floor = _signed_money(
        account.get("hard_floor_cny"), "account.hard_floor_cny"
    )
    soft_floor = _signed_money(
        account.get("soft_floor_cny"), "account.soft_floor_cny"
    )
    principal_after = principal + external_flow_delta
    contributed_after = contributed + external_flow_delta
    equity_after = equity + external_flow_delta
    hwm_candidate = hwm + external_flow_delta
    external_after = _signed_money(
        replayed["internal_ledger"]["post_baseline_net_external_flow_cny"],
        "post_baseline_net_external_flow_cny",
    )
    external_before = external_after - external_flow_delta
    floor_delta = (
        (external_after * Decimal("0.5")).quantize(CENT, rounding=ROUND_HALF_UP)
        - (external_before * Decimal("0.5")).quantize(CENT, rounding=ROUND_HALF_UP)
    )
    hard_floor_candidate = hard_floor + floor_delta
    soft_floor_candidate = soft_floor + floor_delta
    risk_reset_required = any(
        value <= 0
        for value in (hwm_candidate, hard_floor_candidate, soft_floor_candidate)
    )

    account["principal_cny"] = float(principal_after)
    account["contributed_capital_cny"] = float(contributed_after)
    account["equity_cny"] = float(equity_after)
    if not risk_reset_required:
        account["hwm_cny"] = float(hwm_candidate)
        account["hard_floor_cny"] = float(hard_floor_candidate)
        account["soft_floor_cny"] = float(soft_floor_candidate)

    existing_meta = account.get("internal_ledger")
    ledger_meta = copy.deepcopy(existing_meta) if isinstance(existing_meta, dict) else {}
    ledger_meta.update(replayed.get("internal_ledger") or {})
    ledger_meta.update({
        "last_cash_event_id": event["event_id"],
        "last_cash_event_reported_at_bj": event["reported_at_bj"],
        "last_cash_event_ref": event["source_ref"],
        "cash_flow_as_of_bj": event["reported_at_bj"],
        "last_external_flow_delta_cny": float(external_flow_delta),
        "net_principal_cny": float(principal_after),
        "simple_return_pct": (
            None
            if principal_after <= 0
            else float(
                ((equity_after - principal_after) / principal_after * Decimal("100"))
                .quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            )
        ),
    })
    if risk_reset_required:
        ledger_meta["risk_reset_required"] = {
            "status": "PENDING_CIO_EXPLICIT_RISK_RESET",
            "cash_event_id": event["event_id"],
            "hwm_candidate_cny": float(hwm_candidate),
            "hard_floor_candidate_cny": float(hard_floor_candidate),
            "soft_floor_candidate_cny": float(soft_floor_candidate),
            "preserved_hwm_cny": float(hwm),
            "preserved_hard_floor_cny": float(hard_floor),
            "preserved_soft_floor_cny": float(soft_floor),
        }
    account["internal_ledger"] = ledger_meta

    if external_flow_delta:
        capital_events = account.get("capital_events")
        if not isinstance(capital_events, list):
            raise LedgerError("account.capital_events must be an array")
        derived = {
            "type": (
                "external_deposit" if external_flow_delta > 0 else "external_withdrawal"
            ),
            "cash_event_id": event["event_id"],
            "date": _cash_event_accounting_time(event).isoformat(),
            "effective_date": event.get("effective_date"),
            "amount_cny": float(abs(external_flow_delta)),
            "signed_amount_cny": float(external_flow_delta),
            "principal_after_cny": float(principal_after),
            "performance_treatment": "external_flow_not_pnl",
            "source": "COLIN_CONFIRMED",
            "source_ref": event["source_ref"],
            "source_cash_event_type": event["type"],
            "correction_of": event.get("correction_of"),
            "actual_time_unknown": event.get("received_at_bj") is None,
        }
        capital_events.append(derived)
    return account, risk_reset_required


def _cash_run_unlocked(
    command: str,
    event_path: Path,
    state_dir: Path,
    fills_path: Path,
    cash_events_path: Path,
) -> dict[str, Any]:
    policy = policy_for_state_dir(state_dir)
    if not internal_ledger_enabled(policy):
        raise LedgerError("COLIN_CONFIRMED_INTERNAL_LEDGER policy is not active")
    baseline = _read_json(ROOT / str(policy["baseline_ref"]))
    validate_baseline(baseline)
    event = validate_cash_event(_read_json(event_path))
    if _parse_bj(event["reported_at_bj"], "cash event reported_at_bj") <= _parse_bj(
        baseline["captured_at_bj"], "baseline.captured_at_bj"
    ):
        raise LedgerError(
            "cash event report is not after the immutable baseline; CIO must audit "
            "whether it is already included"
        )

    account_path = state_dir / "account.json"
    positions_path = state_dir / "positions.json"
    source_hashes = {
        account_path: _hash(account_path),
        positions_path: _hash(positions_path),
        fills_path: _hash(fills_path),
        cash_events_path: _hash(cash_events_path),
    }
    current_account = _read_json(account_path)
    current_positions = _read_json(positions_path)
    _, fill_events = read_fill_rows(fills_path)
    existing_events = read_cash_events(cash_events_path)
    replayed_before, positions_before, _ = replay(
        baseline, fill_events, existing_events
    )
    if _projection(current_account, "account") != _projection(replayed_before, "account"):
        raise LedgerError(
            "current account does not reconcile before cash event application"
        )
    if _projection(current_positions, "positions") != _projection(
        positions_before, "positions"
    ):
        raise LedgerError(
            "current positions do not reconcile before cash event application"
        )

    same_id = next(
        (item for item in existing_events if item["event_id"] == event["event_id"]),
        None,
    )
    if same_id is not None:
        if _cash_event_fingerprint(same_id) != _cash_event_fingerprint(event):
            raise LedgerError(
                f"cash event_id already exists with different payload: {event['event_id']}"
            )
        status = same_id.get("application_status", "APPLIED")
        return _cash_result(
            "ALREADY_APPLIED" if status == "APPLIED" else "PENDING_RECONCILIATION",
            event,
            current_account,
            current_account,
            Decimal("0"),
            reason=("event is recorded but awaits reconciliation" if status != "APPLIED" else None),
        )

    applied_event = copy.deepcopy(event)
    applied_event["application_status"] = "APPLIED"
    new_events = existing_events + [applied_event]
    before_metrics = _cash_metrics(existing_events)
    after_metrics = _cash_metrics(new_events)
    external_flow_delta = after_metrics["external_net"] - before_metrics["external_net"]
    try:
        replayed_after, _, _ = replay(baseline, fill_events, new_events)
    except LedgerError as exc:
        if "would make internal cash negative" not in str(exc):
            raise
        if command == "cash-preview":
            return _cash_result(
                "PREVIEW_BLOCKED",
                event,
                current_account,
                current_account,
                Decimal("0"),
                reason=str(exc),
            )
        pending_event = copy.deepcopy(event)
        pending_event["application_status"] = "PENDING_RECONCILIATION"
        _replace_all(
            {cash_events_path: _cash_ledger_bytes(existing_events + [pending_event])},
            source_hashes,
        )
        reread = read_cash_events(cash_events_path)
        if not any(
            item["event_id"] == event["event_id"]
            and item.get("application_status") == "PENDING_RECONCILIATION"
            for item in reread
        ):
            raise LedgerError("pending cash event read-back verification failed")
        return _cash_result(
            "PENDING_RECONCILIATION",
            event,
            current_account,
            current_account,
            Decimal("0"),
            reason=str(exc),
        )

    account_after, risk_reset_required = _cash_account_after(
        current_account, replayed_after, applied_event, external_flow_delta
    )
    preview_status = "PREVIEW_RISK_RESET_REQUIRED" if risk_reset_required else "PREVIEW_VALID"
    result = _cash_result(
        preview_status if command == "cash-preview" else "APPLIED",
        event,
        current_account,
        account_after,
        external_flow_delta,
        risk_reset_required=risk_reset_required,
    )
    if command == "cash-preview":
        return result

    _replace_all(
        {
            account_path: _json_bytes(account_after),
            cash_events_path: _cash_ledger_bytes(new_events),
        },
        source_hashes,
    )
    reread_account = _read_json(account_path)
    reread_events = read_cash_events(cash_events_path)
    if _projection(reread_account, "account") != _projection(account_after, "account"):
        raise LedgerError("cash account read-back verification failed")
    if not any(item["event_id"] == event["event_id"] for item in reread_events):
        raise LedgerError("cash event read-back verification failed")
    for field in (
        "principal_cny", "contributed_capital_cny", "equity_cny", "hwm_cny",
        "hard_floor_cny", "soft_floor_cny",
    ):
        if reread_account.get(field) != account_after.get(field):
            raise LedgerError(f"cash account read-back verification failed for {field}")
    return result


def cash_run(
    command: str,
    event_path: Path,
    state_dir: Path,
    fills_path: Path,
    cash_events_path: Path,
) -> dict[str, Any]:
    if command == "cash-preview":
        return _cash_run_unlocked(
            command, event_path, state_dir, fills_path, cash_events_path
        )
    lock_path = state_dir / "internal_ledger.apply.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise LedgerRecoveryRequired(
            f"apply lock exists; another writer or crash recovery is pending: {lock_path}"
        ) from exc
    clear_lock = True
    try:
        os.write(
            descriptor,
            json.dumps(
                {"pid": os.getpid(), "cash_event": str(event_path), "status": "IN_PROGRESS"},
                ensure_ascii=True,
            ).encode("ascii"),
        )
        os.close(descriptor)
        descriptor = -1
        return _cash_run_unlocked(
            command, event_path, state_dir, fills_path, cash_events_path
        )
    except LedgerRecoveryRequired:
        clear_lock = False
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if clear_lock:
            lock_path.unlink(missing_ok=True)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "validate-baseline", "reconcile", "validate", "dry-run", "apply",
            "cash-preview", "cash-apply",
        ),
    )
    parser.add_argument("--fill", type=Path)
    parser.add_argument("--cash-event", type=Path)
    parser.add_argument("--state-dir", type=Path, default=ROOT / "state")
    parser.add_argument("--fills", type=Path, default=ROOT / "ledger/fills.csv")
    parser.add_argument(
        "--cash-events", type=Path, default=ROOT / "ledger/cash_events.json"
    )
    args = parser.parse_args()
    try:
        if args.command == "validate-baseline":
            if args.fill is not None or args.cash_event is not None:
                raise LedgerError("validate-baseline does not accept an event")
            result = validate_baseline_command(args.state_dir.resolve())
        elif args.command == "reconcile":
            if args.fill is not None or args.cash_event is not None:
                raise LedgerError("reconcile does not accept an event")
            result = reconcile_command(
                args.state_dir.resolve(), args.fills.resolve(), args.cash_events.resolve()
            )
        elif args.command in {"cash-preview", "cash-apply"}:
            if args.cash_event is None:
                raise LedgerError(f"{args.command} requires --cash-event")
            if args.fill is not None:
                raise LedgerError(f"{args.command} does not accept --fill")
            result = cash_run(
                args.command,
                args.cash_event.resolve(),
                args.state_dir.resolve(),
                args.fills.resolve(),
                args.cash_events.resolve(),
            )
        else:
            if args.fill is None:
                raise LedgerError(f"{args.command} requires --fill")
            if args.cash_event is not None:
                raise LedgerError(f"{args.command} does not accept --cash-event")
            result = run(
                args.command,
                args.fill.resolve(),
                args.state_dir.resolve(),
                args.fills.resolve(),
                args.cash_events.resolve(),
            )
    except LedgerError as exc:
        print(f"INTERNAL_LEDGER_ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
