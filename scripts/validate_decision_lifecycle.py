#!/usr/bin/env python
"""Read-only decision-event and position lifecycle consistency gate.

The validator never mutates canonical state.  It reconciles structured fills,
management position transfers and controlled decision-event sidecars against
canonical positions.  A quantity conflict blocks research replay.  A
KNOWN_UNIDENTIFIABLE exit price is reported but does not make boot unusable
when the position-closing quantity is supported by authoritative evidence.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import pathlib
import re
import sys
from collections import defaultdict
from typing import Any


ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY = pathlib.Path(
    "research/artifacts/2026-08-28_decision_event_lifecycle_audit/decision_events.json"
)
DEFAULT_SCHEMA = pathlib.Path("schemas/decision_event.schema.json")
REQUIRED_EVENT_FIELDS = {
    "event_id",
    "symbol",
    "action",
    "authorized_qty",
    "price_rule",
    "status",
    "supersedes",
    "order_ref",
    "fill_refs",
    "fact_as_of",
    "source_refs",
}
SYMBOL_RE = re.compile(r"^[0-9]{6}\.(?:SH|SZ|BJ)$")
ALLOWED_ACTIONS = {"BUY", "ADD", "HOLD", "SELL", "REDUCE", "CANCEL", "EXECUTION_INCIDENT"}
ALLOWED_LEDGER_EFFECTS = {"NONE", "SUPPLEMENT_MISSING_EDGE", "CLASSIFY_EXISTING_LEDGER_FILL"}


def _load_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_csv(path: pathlib.Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _int_qty(value: Any, label: str) -> int:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} is not numeric: {value!r}") from exc
    result = int(number)
    if result < 0 or abs(number - result) > 1e-9:
        raise ValueError(f"{label} must be a non-negative integer: {value!r}")
    return result


def _parse_fact_time(value: str) -> None:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("fact_as_of must include timezone")


def _ref_path(root: pathlib.Path, value: str) -> pathlib.Path | None:
    if not value or value.startswith(("ledger:", "event:")):
        return None
    clean = value.split("#", 1)[0].replace("\\", "/")
    if not clean or "://" in clean:
        return None
    return root / clean


def _ledger_key(row: dict[str, Any]) -> tuple[str, str, str, int, str]:
    return (
        str(row.get("ts") or ""),
        str(row.get("symbol") or ""),
        str(row.get("side") or "").upper(),
        _int_qty(row.get("shares"), "ledger shares"),
        str(row.get("order_ref") or "").replace("\\", "/"),
    )


def _match_key(match: dict[str, Any]) -> tuple[str, str, str, int, str]:
    return (
        str(match.get("ts") or ""),
        str(match.get("symbol") or ""),
        str(match.get("side") or "").upper(),
        _int_qty(match.get("shares"), "ledger_match shares"),
        str(match.get("order_ref") or "").replace("\\", "/"),
    )


def _error(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **details}


def validate_repository(
    root: pathlib.Path = ROOT,
    registry_rel: pathlib.Path = DEFAULT_REGISTRY,
    schema_rel: pathlib.Path = DEFAULT_SCHEMA,
) -> dict[str, Any]:
    root = root.resolve()
    registry_path = root / registry_rel
    schema_path = root / schema_rel
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    try:
        schema = _load_json(schema_path)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {
            "status": "FAIL",
            "errors": [_error("SCHEMA_PARSE_ERROR", f"cannot parse {schema_rel}: {type(exc).__name__}: {exc}")],
            "warnings": [],
        }
    schema_required = set(schema.get("required") or [])
    if schema_required != REQUIRED_EVENT_FIELDS:
        errors.append(
            _error(
                "SCHEMA_REQUIRED_FIELDS_MISMATCH",
                "decision-event schema required fields do not match the lifecycle contract",
                expected=sorted(REQUIRED_EVENT_FIELDS),
                actual=sorted(schema_required),
            )
        )

    try:
        registry = _load_json(registry_path)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {
            "status": "FAIL",
            "errors": [_error("REGISTRY_PARSE_ERROR", f"cannot parse {registry_rel}: {type(exc).__name__}: {exc}")],
            "warnings": [],
        }
    events = registry.get("events")
    if not isinstance(events, list):
        return {
            "status": "FAIL",
            "errors": [_error("REGISTRY_EVENTS_INVALID", "registry.events must be an array")],
            "warnings": [],
        }

    event_ids: set[str] = set()
    classified: dict[tuple[str, str, str, int, str], list[dict[str, Any]]] = defaultdict(list)
    supplemental: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        where = f"events[{index}]"
        if not isinstance(event, dict):
            errors.append(_error("EVENT_NOT_OBJECT", f"{where} must be an object"))
            continue
        missing = REQUIRED_EVENT_FIELDS - set(event)
        if missing:
            errors.append(_error("EVENT_REQUIRED_FIELDS_MISSING", f"{where} missing required fields", fields=sorted(missing)))
            continue
        event_id = str(event["event_id"])
        if event_id in event_ids:
            errors.append(_error("DUPLICATE_EVENT_ID", f"duplicate event_id {event_id}", event_id=event_id))
        event_ids.add(event_id)
        symbol = str(event["symbol"])
        action = str(event["action"])
        if not SYMBOL_RE.fullmatch(symbol):
            errors.append(_error("EVENT_SYMBOL_INVALID", f"invalid symbol in {event_id}", event_id=event_id, symbol=symbol))
        if action not in ALLOWED_ACTIONS:
            errors.append(_error("EVENT_ACTION_INVALID", f"invalid action in {event_id}", event_id=event_id, action=action))
        try:
            _parse_fact_time(str(event["fact_as_of"]))
            authorized = event["authorized_qty"]
            if authorized is not None:
                authorized = _int_qty(authorized, "authorized_qty")
            executed = _int_qty(event.get("executed_qty", 0), "executed_qty")
            quantity_effect = int(event.get("quantity_effect", 0))
        except (TypeError, ValueError) as exc:
            errors.append(_error("EVENT_VALUE_INVALID", f"invalid value in {event_id}: {exc}", event_id=event_id))
            continue
        if action == "HOLD" and any((authorized not in (None, 0), executed != 0, quantity_effect != 0)):
            errors.append(
                _error(
                    "HOLD_MUTATED_TO_ADD",
                    "HOLD must not authorize or execute a quantity change",
                    event_id=event_id,
                )
            )
        if action == "EXECUTION_INCIDENT" and authorized not in (None, 0):
            errors.append(
                _error(
                    "INCIDENT_RETROACTIVE_AUTHORIZATION",
                    "execution incident cannot carry positive authorized_qty",
                    event_id=event_id,
                    authorized_qty=authorized,
                )
            )
        if action in {"BUY", "ADD"} and quantity_effect < 0:
            errors.append(_error("EVENT_QUANTITY_SIGN_INVALID", "BUY/ADD quantity_effect cannot be negative", event_id=event_id))
        if action in {"SELL", "REDUCE"} and quantity_effect > 0:
            errors.append(_error("EVENT_QUANTITY_SIGN_INVALID", "SELL/REDUCE quantity_effect cannot be positive", event_id=event_id))
        if action == "EXECUTION_INCIDENT" and quantity_effect == 0 and executed:
            errors.append(_error("INCIDENT_EFFECT_MISSING", "executed incident must have quantity_effect", event_id=event_id))

        price_rule = event["price_rule"]
        if not isinstance(price_rule, dict) or not {"kind", "currency", "value"}.issubset(price_rule):
            errors.append(_error("PRICE_RULE_INVALID", "price_rule requires kind, currency and value", event_id=event_id))
        if not isinstance(event["supersedes"], list) or not isinstance(event["fill_refs"], list) or not isinstance(event["source_refs"], list):
            errors.append(_error("EVENT_REFS_INVALID", "supersedes, fill_refs and source_refs must be arrays", event_id=event_id))
            continue
        if not event["source_refs"]:
            errors.append(_error("SOURCE_REFS_EMPTY", "source_refs must not be empty", event_id=event_id))
        for ref in list(event["source_refs"]) + list(event["fill_refs"]) + ([event["order_ref"]] if event["order_ref"] else []):
            path = _ref_path(root, str(ref))
            if path is not None and not path.exists():
                errors.append(_error("SOURCE_REF_MISSING", f"referenced source does not exist: {ref}", event_id=event_id, source_ref=ref))

        ledger_effect = str(event.get("ledger_effect") or "NONE")
        if ledger_effect not in ALLOWED_LEDGER_EFFECTS:
            errors.append(_error("LEDGER_EFFECT_INVALID", "invalid ledger_effect", event_id=event_id, ledger_effect=ledger_effect))
        elif ledger_effect == "SUPPLEMENT_MISSING_EDGE":
            supplemental.append(event)
        elif ledger_effect == "CLASSIFY_EXISTING_LEDGER_FILL":
            if not isinstance(event.get("ledger_match"), dict):
                errors.append(_error("LEDGER_MATCH_MISSING", "classified event requires ledger_match", event_id=event_id))
            else:
                try:
                    classified[_match_key(event["ledger_match"])].append(event)
                except ValueError as exc:
                    errors.append(_error("LEDGER_MATCH_INVALID", str(exc), event_id=event_id))

        if event.get("fill_price_status") == "KNOWN_UNIDENTIFIABLE":
            if event.get("fill_price_cny") is not None:
                errors.append(_error("UNIDENTIFIABLE_PRICE_FABRICATED", "KNOWN_UNIDENTIFIABLE must keep fill_price_cny null", event_id=event_id))
            warnings.append(
                {
                    "code": "KNOWN_UNIDENTIFIABLE",
                    "event_id": event_id,
                    "symbol": symbol,
                    "message": "position-closing quantity is authoritative but exact fill price/fees remain unidentified",
                    "source_refs": event["source_refs"],
                }
            )

    for event in events:
        if not isinstance(event, dict) or "event_id" not in event or not isinstance(event.get("supersedes"), list):
            continue
        for superseded in event["supersedes"]:
            if superseded not in event_ids:
                errors.append(
                    _error(
                        "SUPERSEDES_TARGET_MISSING",
                        f"supersedes target is absent: {superseded}",
                        event_id=event["event_id"],
                        supersedes=superseded,
                    )
                )

    try:
        fills = _load_csv(root / "ledger/fills.csv")
        transfers = _load_csv(root / "ledger/position_transfers.csv")
        positions_obj = _load_json(root / "state/positions.json")
    except (OSError, UnicodeError, json.JSONDecodeError, csv.Error) as exc:
        errors.append(_error("CANONICAL_PARSE_ERROR", f"cannot parse canonical lifecycle inputs: {type(exc).__name__}: {exc}"))
        return {"status": "FAIL", "errors": errors, "warnings": warnings}

    ledger_by_key: dict[tuple[str, str, str, int, str], list[dict[str, str]]] = defaultdict(list)
    derived: dict[str, int] = defaultdict(int)
    for row in fills:
        try:
            key = _ledger_key(row)
            qty = key[3]
        except ValueError as exc:
            errors.append(_error("LEDGER_ROW_INVALID", str(exc), row=row))
            continue
        if key[2] not in {"BUY", "SELL"}:
            errors.append(_error("LEDGER_SIDE_INVALID", "ledger fill side must be BUY or SELL", row=row))
            continue
        ledger_by_key[key].append(row)
        derived[key[1]] += qty if key[2] == "BUY" else -qty

    for row in transfers:
        symbol = str(row.get("symbol") or "")
        try:
            derived[symbol] += _int_qty(row.get("shares"), "transfer shares")
        except ValueError as exc:
            errors.append(_error("TRANSFER_ROW_INVALID", str(exc), row=row))

    for key, grouped_events in classified.items():
        matches = ledger_by_key.get(key, [])
        if len(matches) != 1:
            errors.append(
                _error(
                    "CLASSIFIED_LEDGER_FILL_NOT_UNIQUE",
                    "classified lifecycle events must match exactly one ledger fill",
                    ledger_match={"ts": key[0], "symbol": key[1], "side": key[2], "shares": key[3], "order_ref": key[4]},
                    match_count=len(matches),
                    event_ids=[event["event_id"] for event in grouped_events],
                )
            )
            continue
        classified_effect = sum(int(event.get("quantity_effect", 0)) for event in grouped_events)
        ledger_effect = key[3] if key[2] == "BUY" else -key[3]
        if classified_effect != ledger_effect:
            errors.append(
                _error(
                    "CLASSIFIED_QUANTITY_MISMATCH",
                    "classified authorization/incident quantities do not equal the aggregate ledger fill",
                    symbol=key[1],
                    ledger_quantity_effect=ledger_effect,
                    classified_quantity_effect=classified_effect,
                    event_ids=[event["event_id"] for event in grouped_events],
                )
            )

    sidecar_adjustment: dict[str, int] = defaultdict(int)
    for event in supplemental:
        symbol = str(event["symbol"])
        effect = int(event.get("quantity_effect", 0))
        duplicate_candidates = [
            row
            for row in fills
            if str(row.get("symbol")) == symbol
            and str(row.get("side") or "").upper() in ({"BUY"} if effect > 0 else {"SELL"})
            and _int_qty(row.get("shares"), "ledger shares") == abs(effect)
            and (not event.get("order_ref") or str(row.get("order_ref") or "").replace("\\", "/") == str(event["order_ref"]).replace("\\", "/"))
        ]
        if duplicate_candidates:
            errors.append(
                _error(
                    "DUPLICATE_LIFECYCLE_EDGE",
                    "sidecar supplement duplicates a ledger fill; migrate it to CLASSIFY_EXISTING_LEDGER_FILL",
                    event_id=event["event_id"],
                    symbol=symbol,
                    repair_action="Change ledger_effect after the canonical ledger row is verified; do not count both edges.",
                )
            )
            continue
        sidecar_adjustment[symbol] += effect
        derived[symbol] += effect

    positions = positions_obj.get("positions", positions_obj if isinstance(positions_obj, list) else [])
    canonical: dict[str, int] = {}
    for row in positions:
        symbol = str(row.get("symbol") or "")
        try:
            canonical[symbol] = _int_qty(row.get("shares", 0), "canonical shares")
        except ValueError as exc:
            errors.append(_error("CANONICAL_POSITION_INVALID", str(exc), row=row))

    quantity_conflicts = []
    for symbol in sorted(set(derived) | set(canonical)):
        actual = canonical.get(symbol, 0)
        rebuilt = derived.get(symbol, 0)
        if rebuilt == actual:
            continue
        missing_edge = "MISSING_SELL_OR_TRANSFER_OUT" if rebuilt > actual else "MISSING_BUY_OR_TRANSFER_IN"
        conflict = {
            "code": "OPEN_QTY_CONFLICT",
            "message": "ledger-derived open quantity conflicts with canonical positions",
            "symbol": symbol,
            "ledger_plus_transfer_qty_before_sidecar": rebuilt - sidecar_adjustment.get(symbol, 0),
            "sidecar_adjustment": sidecar_adjustment.get(symbol, 0),
            "derived_open_qty": rebuilt,
            "canonical_open_qty": actual,
            "missing_lifecycle_edge": missing_edge,
            "sources": ["ledger/fills.csv", "ledger/position_transfers.csv", "state/positions.json", registry_rel.as_posix()],
            "repair_action": (
                "Locate authoritative broker/order evidence and add the missing canonical ledger edge, or add a controlled sidecar "
                "SUPPLEMENT_MISSING_EDGE with explicit data quality. Never assume a zero exit price."
            ),
        }
        errors.append(conflict)
        quantity_conflicts.append(conflict)

    status = "FAIL" if errors else ("WARN" if warnings else "PASS")
    registry_symbols = sorted(
        {
            str(event.get("symbol"))
            for event in events
            if isinstance(event, dict) and event.get("symbol")
        }
    )
    return {
        "schema": "kat_ashare.decision_lifecycle_validation.v1",
        "status": status,
        "research_replay_allowed": not errors,
        "registry_ref": registry_rel.as_posix(),
        "event_count": len(events),
        "supplemental_edge_count": len(supplemental),
        "classified_ledger_fill_group_count": len(classified),
        "canonical_nonzero_positions": sum(1 for qty in canonical.values() if qty > 0),
        "quantity_conflict_count": len(quantity_conflicts),
        "known_unidentifiable_count": sum(warning["code"] == "KNOWN_UNIDENTIFIABLE" for warning in warnings),
        "reconciled_symbols": [
            {
                "symbol": symbol,
                "ledger_plus_transfer_qty_before_sidecar": derived.get(symbol, 0) - sidecar_adjustment.get(symbol, 0),
                "sidecar_adjustment": sidecar_adjustment.get(symbol, 0),
                "derived_open_qty": derived.get(symbol, 0),
                "canonical_open_qty": canonical.get(symbol, 0),
            }
            for symbol in registry_symbols
        ],
        "errors": errors,
        "warnings": warnings,
    }


def print_report(report: dict[str, Any]) -> None:
    print(f"DECISION_LIFECYCLE_{report.get('status', 'FAIL')}")
    print(
        "events={event_count} supplements={supplemental_edge_count} classified_groups={classified_ledger_fill_group_count} "
        "positions={canonical_nonzero_positions} conflicts={quantity_conflict_count} known_unidentifiable={known_unidentifiable_count}".format(
            event_count=report.get("event_count", 0),
            supplemental_edge_count=report.get("supplemental_edge_count", 0),
            classified_ledger_fill_group_count=report.get("classified_ledger_fill_group_count", 0),
            canonical_nonzero_positions=report.get("canonical_nonzero_positions", 0),
            quantity_conflict_count=report.get("quantity_conflict_count", 0),
            known_unidentifiable_count=report.get("known_unidentifiable_count", 0),
        )
    )
    for item in report.get("errors", []):
        print("ERROR " + json.dumps(item, ensure_ascii=False, sort_keys=True))
    for item in report.get("warnings", []):
        print("WARN " + json.dumps(item, ensure_ascii=False, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=pathlib.Path, default=ROOT)
    parser.add_argument("--registry", type=pathlib.Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--schema", type=pathlib.Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = validate_repository(args.root, args.registry, args.schema)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    return 0 if report.get("research_replay_allowed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
