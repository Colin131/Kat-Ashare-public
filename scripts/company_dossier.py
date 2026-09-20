#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Build and inspect the KAT-Ashare company-dossier truth layer.

This module never fetches or persists market-price series and never creates orders.
"""
from __future__ import annotations

import argparse
import copy
import csv
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import tempfile
from collections import defaultdict
from typing import Any, Iterable, Sequence


ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA_VERSION = 1
BUILDER_REF = "scripts/company_dossier.py"

TS_CODE_RE = re.compile(r"(?<![0-9A-Z])(\d{6})\.(SH|SZ|BJ)(?![0-9A-Z])", re.I)
BARE_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
FILE_DATE_RE = re.compile(r"^(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)")
DATE_RE = re.compile(r"(20\d{2})[-/]([01]\d)[-/]([0-3]\d)")

FORBIDDEN_KEY_EXACT = {
    "ohlcv",
    "ohlc",
    "kline",
    "klines",
    "candles",
    "candlesticks",
    "bars",
    "price_history",
    "price_series",
    "daily_prices",
    "minute_prices",
}
FORBIDDEN_ROOT_NAMES = {"kkquant", "kk_agent_trader"}


class DossierError(RuntimeError):
    """Expected input or validation failure."""


def _display_path(path: pathlib.Path, root: pathlib.Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _assert_allowed_root(root: pathlib.Path) -> pathlib.Path:
    root = root.resolve()
    if root.name.lower() in FORBIDDEN_ROOT_NAMES:
        raise DossierError(f"拒绝在隔离项目中运行：{root}")
    return root


def _assert_write_under_root(path: pathlib.Path, root: pathlib.Path) -> None:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise DossierError(f"拒绝写出仓库根目录：{path}") from exc


def _load_json(path: pathlib.Path, *, required: bool = True) -> Any:
    if not path.exists():
        if required:
            raise DossierError(f"缺少 JSON：{path}")
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DossierError(f"无法按 UTF-8 JSON 解析 {path}: {exc}") from exc


def _load_universe(path: pathlib.Path) -> list[dict[str, str]]:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames or "ts_code" not in reader.fieldnames:
                raise DossierError(f"universe 缺少 ts_code 列：{path}")
            rows = [{key: value or "" for key, value in row.items()} for row in reader]
    except (OSError, UnicodeError, csv.Error) as exc:
        raise DossierError(f"无法按 UTF-8 CSV 解析 {path}: {exc}") from exc

    seen: set[str] = set()
    for row_number, row in enumerate(rows, start=2):
        ts_code = row.get("ts_code", "").upper()
        if not TS_CODE_RE.fullmatch(ts_code):
            raise DossierError(f"universe 第 {row_number} 行 ts_code 无效：{ts_code!r}")
        if ts_code in seen:
            raise DossierError(f"universe ts_code 重复：{ts_code}")
        seen.add(ts_code)
        row["ts_code"] = ts_code
    return rows


def _parse_bool(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y"}


def _identity_from_universe(row: dict[str, str]) -> dict[str, Any]:
    ts_code = row["ts_code"]
    code, exchange = ts_code.split(".", 1)
    return {
        "ts_code": ts_code,
        "code": row.get("code") or code,
        "exchange": row.get("exchange") or exchange,
        "name": row.get("name") or ts_code,
        "status": row.get("status") or None,
        "list_date": row.get("list_date") or None,
        "delist_date": row.get("delist_date") or None,
        "sw1_code": row.get("sw1_code") or None,
        "sw1_name": row.get("sw1_name") or None,
        "is_st_history": _parse_bool(row.get("is_st_history")),
        "is_active_st_by_blacklist": _parse_bool(
            row.get("is_active_st_by_blacklist")
        ),
        "universe_member": True,
        "source": "state/universe/ashare_universe.csv",
        "source_record": row.get("source") or None,
    }


def _normalise_ts_code(value: Any) -> str | None:
    raw = str(value or "").strip().upper()
    return raw if TS_CODE_RE.fullmatch(raw) else None


def _active_positions(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict) or not isinstance(data.get("positions", []), list):
        raise DossierError("state/positions.json 必须是含 positions 数组的对象")
    result: dict[str, dict[str, Any]] = {}
    for row in data.get("positions", []):
        if not isinstance(row, dict):
            continue
        symbol = _normalise_ts_code(row.get("symbol") or row.get("ts_code"))
        try:
            active = float(row.get("shares") or 0) != 0
        except (TypeError, ValueError):
            active = bool(row.get("shares"))
        if symbol and active:
            result[symbol] = row
    return result


def _watchlist_entries(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict) or not isinstance(data.get("watchlist", []), list):
        raise DossierError("state/news_watchlist.json 必须是含 watchlist 数组的对象")
    result: dict[str, dict[str, Any]] = {}
    for row in data.get("watchlist", []):
        if not isinstance(row, dict):
            continue
        symbol = _normalise_ts_code(row.get("symbol") or row.get("ts_code"))
        if symbol:
            result[symbol] = row
    return result


def _safe_date(year: str, month: str, day: str) -> str | None:
    try:
        return dt.date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def _reference_date(path: pathlib.Path, text: str) -> str | None:
    match = FILE_DATE_RE.match(path.name)
    if match:
        parsed = _safe_date(*match.groups())
        if parsed:
            return parsed
    match = DATE_RE.search(text[:4096])
    return _safe_date(*match.groups()) if match else None


def _research_symbols(
    path: pathlib.Path,
    text: str,
    universe_by_code: dict[str, list[str]],
    universe_symbols: set[str],
) -> set[str]:
    symbols = {
        f"{code}.{exchange.upper()}"
        for code, exchange in TS_CODE_RE.findall(text)
        if f"{code}.{exchange.upper()}" in universe_symbols
    }

    # Bare six-digit codes in formal top-level notes are associated only when the
    # code is unique in the identity table. No financial or valuation value is parsed.
    candidate_text = f"{path.stem}\n{text}"
    for code in BARE_CODE_RE.findall(candidate_text):
        candidates = universe_by_code.get(code, [])
        if len(candidates) == 1:
            symbols.add(candidates[0])
    return symbols


def _scan_research(
    notes_dir: pathlib.Path,
    universe_rows: list[dict[str, str]],
    root: pathlib.Path,
) -> dict[str, list[dict[str, str | None]]]:
    universe_by_code: dict[str, list[str]] = defaultdict(list)
    for row in universe_rows:
        universe_by_code[row["ts_code"].split(".", 1)[0]].append(row["ts_code"])
    universe_symbols = {row["ts_code"] for row in universe_rows}

    refs: dict[str, list[dict[str, str | None]]] = defaultdict(list)
    if not notes_dir.exists():
        return refs
    for path in sorted(notes_dir.glob("*.md"), key=lambda item: item.name.lower()):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise DossierError(f"无法按 UTF-8 读取正式研究 {path}: {exc}") from exc
        ref = _display_path(path, root)
        ref_date = _reference_date(path, text)
        for symbol in _research_symbols(path, text, universe_by_code, universe_symbols):
            refs[symbol].append({"ref": ref, "date": ref_date})

    for symbol in refs:
        refs[symbol].sort(key=lambda item: (item.get("date") or "", item["ref"] or ""))
    return refs


def _latest_research(items: list[dict[str, str | None]]) -> dict[str, Any]:
    if not items:
        return {"file_count": 0, "latest_ref": None, "latest_date": None}
    latest = max(items, key=lambda item: (item.get("date") or "", item["ref"] or ""))
    return {
        "file_count": len(items),
        "latest_ref": latest["ref"],
        "latest_date": latest.get("date"),
    }


def _coverage_status(
    symbol: str,
    positions: dict[str, dict[str, Any]],
    watchlist: dict[str, dict[str, Any]],
    research: dict[str, list[dict[str, str | None]]],
) -> str:
    if symbol in positions:
        return "POSITION"
    if symbol in watchlist:
        return "WATCHLIST"
    if research.get(symbol):
        return "RESEARCHED"
    return "UNCOVERED"


def _external_identity(
    symbol: str,
    position: dict[str, Any] | None,
    watch: dict[str, Any] | None,
) -> dict[str, Any]:
    code, exchange = symbol.split(".", 1)
    source = "state/positions.json" if position else "state/news_watchlist.json"
    row = position or watch or {}
    return {
        "ts_code": symbol,
        "code": code,
        "exchange": exchange,
        "name": row.get("name") or symbol,
        "status": "active_reference",
        "list_date": None,
        "delist_date": None,
        "sw1_code": None,
        "sw1_name": None,
        "universe_member": False,
        "source": source,
    }


def _valid_iso_date(value: Any) -> str | None:
    if value is None:
        return None
    match = re.search(r"(20\d{2})-([01]\d)-([0-3]\d)", str(value))
    return _safe_date(*match.groups()) if match else None


def _seed_review_schedule(
    position: dict[str, Any] | None,
    watch: dict[str, Any] | None,
) -> dict[str, Any]:
    candidates: list[tuple[str, str]] = []
    for field in ("catalyst_due_date", "next_catalyst_date", "mandatory_review_date"):
        parsed = _valid_iso_date((position or {}).get(field))
        if parsed:
            candidates.append((parsed, f"state/positions.json:{field}"))
    parsed_expiry = _valid_iso_date((watch or {}).get("expires_at"))
    if parsed_expiry:
        candidates.append((parsed_expiry, "state/news_watchlist.json:expires_at"))
    if candidates:
        next_date, reason = min(candidates)
        return {
            "next_review_date": next_date,
            "research_trigger": True,
            "order_instruction": False,
            "reason": reason,
        }
    return {
        "next_review_date": None,
        "research_trigger": False,
        "order_instruction": False,
        "reason": None,
    }


def _seed_valuation(
    position: dict[str, Any] | None,
    positions_data: dict[str, Any],
) -> dict[str, Any]:
    position = position or {}
    anchor = position.get("current_reference_price")
    if isinstance(anchor, bool) or not isinstance(anchor, (int, float)):
        anchor = None
    as_of = position.get("current_reference_date") or positions_data.get("as_of")
    return {
        "price_anchor": anchor,
        "as_of": str(as_of) if as_of else None,
        "source": "state/positions.json:current_reference_price" if anchor is not None else None,
    }


def _seed_catalysts(
    position: dict[str, Any] | None,
    watch: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if watch and watch.get("reason"):
        result.append(
            {
                "type": "watchlist_reason",
                "summary": watch["reason"],
                "as_of": watch.get("updated_at") or watch.get("added_at"),
                "source_ref": watch.get("decision_ref") or "state/news_watchlist.json",
            }
        )
    due = _valid_iso_date((position or {}).get("catalyst_due_date"))
    if due:
        result.append(
            {
                "type": "position_catalyst_review",
                "due_date": due,
                "source_ref": "state/positions.json:catalyst_due_date",
            }
        )
    return result


def _seed_invalidation(position: dict[str, Any] | None) -> list[dict[str, Any]]:
    text = (position or {}).get("invalidation")
    if not text:
        return []
    return [
        {
            "statement": text,
            "source_ref": "state/positions.json:invalidation",
        }
    ]


def _collect_structured_refs(row: dict[str, Any] | None) -> list[str]:
    refs: list[str] = []
    for key, value in (row or {}).items():
        if not (key.endswith("_ref") or key.endswith("_refs")):
            continue
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, str) and item.strip():
                refs.append(item.strip().replace("\\", "/"))
    return refs


def _source_fingerprint(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _generated_card(
    symbol: str,
    identity: dict[str, Any],
    positions_data: dict[str, Any],
    position: dict[str, Any] | None,
    watch: dict[str, Any] | None,
    research_items: list[dict[str, str | None]],
) -> dict[str, Any]:
    research_snapshot = _latest_research(research_items)
    status = (
        "POSITION"
        if position
        else "WATCHLIST"
        if watch
        else "RESEARCHED"
        if research_items
        else "UNCOVERED"
    )
    auto_refs = [item["ref"] for item in research_items if item.get("ref")]
    if position:
        auto_refs.append("state/positions.json")
        auto_refs.extend(_collect_structured_refs(position))
    if watch:
        auto_refs.append("state/news_watchlist.json")
        auto_refs.extend(_collect_structured_refs(watch))
    auto_refs = sorted(set(auto_refs))

    source_payload = {
        "identity": identity,
        "position": position,
        "watch": watch,
        "research": research_items,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "ts_code": symbol,
        "identity": identity,
        "coverage": {
            "status": status,
            "is_position": position is not None,
            "is_watchlist": watch is not None,
            "has_formal_research": bool(research_items),
            "research_trigger_is_order": False,
        },
        "research_snapshot": research_snapshot,
        "valuation_snapshot": _seed_valuation(position, positions_data),
        "catalysts": _seed_catalysts(position, watch),
        "invalidation": _seed_invalidation(position),
        "review_schedule": _seed_review_schedule(position, watch),
        "refs": {"auto": auto_refs, "manual": []},
        "audit": {
            "builder": BUILDER_REF,
            "source_fingerprint": _source_fingerprint(source_payload),
            "field_owners": {
                "system": [
                    "schema_version",
                    "ts_code",
                    "identity",
                    "coverage",
                    "research_snapshot",
                    "refs.auto",
                    "audit.builder",
                    "audit.source_fingerprint",
                ],
                "cio_or_manual_after_seed": [
                    "valuation_snapshot",
                    "catalysts",
                    "invalidation",
                    "review_schedule",
                    "refs.manual",
                    "extension_fields",
                ],
            },
        },
    }


def _merge_mapping(existing: Any, generated: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    result.update(generated)
    return result


def _merge_card(existing: Any, generated: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(existing, dict):
        return generated
    result = copy.deepcopy(existing)
    for key in ("schema_version", "ts_code", "identity"):
        result[key] = copy.deepcopy(generated[key])
    result["coverage"] = _merge_mapping(result.get("coverage"), generated["coverage"])
    result["research_snapshot"] = _merge_mapping(
        result.get("research_snapshot"), generated["research_snapshot"]
    )
    result["refs"] = _merge_mapping(result.get("refs"), {"auto": generated["refs"]["auto"]})
    if "manual" not in result["refs"]:
        result["refs"]["manual"] = []
    result["audit"] = _merge_mapping(result.get("audit"), generated["audit"])

    # These are seeded once and then owned by CIO/manual workflows.
    for key in ("valuation_snapshot", "catalysts", "invalidation", "review_schedule"):
        if key not in result:
            result[key] = copy.deepcopy(generated[key])
    return result


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _jsonl_text(rows: Iterable[dict[str, Any]]) -> str:
    return "".join(
        json.dumps(row, ensure_ascii=False, sort_keys=False, separators=(",", ":"))
        + "\n"
        for row in rows
    )


def _parse_jsonl_text(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DossierError(f"JSONL 第 {line_number} 行无效：{exc}") from exc
        if not isinstance(row, dict):
            raise DossierError(f"JSONL 第 {line_number} 行不是对象")
        rows.append(row)
    return rows


def _atomic_write_text(
    path: pathlib.Path,
    text: str,
    root: pathlib.Path,
    parser: Any,
) -> bool:
    _assert_write_under_root(path, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        current = path.read_text(encoding="utf-8")
        if current == text:
            parser(current)
            return False

    descriptor, temp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    temp_path = pathlib.Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        read_back = path.read_text(encoding="utf-8")
        if read_back != text:
            raise DossierError(f"写后字节校验失败：{path}")
        parser(read_back)
        return True
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _index_record(
    row: dict[str, str],
    research_items: list[dict[str, str | None]],
    is_position: bool,
    is_watchlist: bool,
    dossier_path: str | None,
) -> dict[str, Any]:
    symbol = row["ts_code"]
    snapshot = _latest_research(research_items)
    status = (
        "POSITION"
        if is_position
        else "WATCHLIST"
        if is_watchlist
        else "RESEARCHED"
        if research_items
        else "UNCOVERED"
    )
    return {
        "ts_code": symbol,
        "identity": _identity_from_universe(row),
        "research_file_count": snapshot["file_count"],
        "latest_research_ref": snapshot["latest_ref"],
        "latest_research_date": snapshot["latest_date"],
        "is_position": is_position,
        "is_watchlist": is_watchlist,
        "coverage_status": status,
        "dossier_path": dossier_path,
    }


def build_index(root: pathlib.Path = ROOT) -> dict[str, Any]:
    root = _assert_allowed_root(root)
    universe_path = root / "state" / "universe" / "ashare_universe.csv"
    positions_path = root / "state" / "positions.json"
    watchlist_path = root / "state" / "news_watchlist.json"
    notes_dir = root / "research" / "notes"
    dossier_root = root / "research" / "company_dossiers"
    current_dir = dossier_root / "current"
    index_path = dossier_root / "index.jsonl"

    universe_rows = _load_universe(universe_path)
    positions_data = _load_json(positions_path)
    watchlist_data = _load_json(watchlist_path)
    positions = _active_positions(positions_data)
    watchlist = _watchlist_entries(watchlist_data)
    research = _scan_research(notes_dir, universe_rows, root)
    universe_map = {row["ts_code"]: row for row in universe_rows}

    existing_symbols: set[str] = set()
    if current_dir.exists():
        for path in current_dir.glob("*.json"):
            symbol = _normalise_ts_code(path.stem)
            if symbol:
                existing_symbols.add(symbol)
    target_symbols = set(positions) | set(watchlist) | set(research) | existing_symbols

    cards_written = 0
    for symbol in sorted(target_symbols):
        row = universe_map.get(symbol)
        position = positions.get(symbol)
        watch = watchlist.get(symbol)
        if row:
            identity = _identity_from_universe(row)
        elif position or watch:
            identity = _external_identity(symbol, position, watch)
        else:
            # Preserve an existing external manual card without inventing identity.
            continue
        generated = _generated_card(
            symbol,
            identity,
            positions_data,
            position,
            watch,
            research.get(symbol, []),
        )
        card_path = current_dir / f"{symbol}.json"
        existing = _load_json(card_path, required=False) if card_path.exists() else None
        merged = _merge_card(existing, generated)
        cards_written += int(
            _atomic_write_text(card_path, _json_text(merged), root, json.loads)
        )

    index_rows: list[dict[str, Any]] = []
    for row in universe_rows:
        symbol = row["ts_code"]
        card_path = current_dir / f"{symbol}.json"
        dossier_ref = _display_path(card_path, root) if card_path.exists() else None
        index_rows.append(
            _index_record(
                row,
                research.get(symbol, []),
                symbol in positions,
                symbol in watchlist,
                dossier_ref,
            )
        )
    index_written = _atomic_write_text(
        index_path, _jsonl_text(index_rows), root, _parse_jsonl_text
    )

    return {
        "universe_rows": len(universe_rows),
        "research_files": len(list(notes_dir.glob("*.md"))) if notes_dir.exists() else 0,
        "researched_symbols": sum(bool(items) for items in research.values()),
        "position_symbols": len(positions),
        "watchlist_symbols": len(watchlist),
        "current_cards": len(list(current_dir.glob("*.json"))),
        "current_cards_written": cards_written,
        "index_written": index_written,
        "index_path": _display_path(index_path, root),
    }


def _load_index(root: pathlib.Path) -> list[dict[str, Any]]:
    path = root / "research" / "company_dossiers" / "index.jsonl"
    if not path.exists():
        raise DossierError("缺少 index.jsonl；请先运行 build-index")
    try:
        return _parse_jsonl_text(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise DossierError(f"无法按 UTF-8 读取 {path}: {exc}") from exc


def lookup(query: str, root: pathlib.Path = ROOT) -> dict[str, Any]:
    root = _assert_allowed_root(root)
    raw = query.strip()
    normalized = _normalise_ts_code(raw)
    rows = _load_index(root)
    matches = []
    for row in rows:
        identity = row.get("identity") if isinstance(row.get("identity"), dict) else {}
        if normalized and row.get("ts_code") == normalized:
            matches.append(row)
        elif not normalized and (
            str(identity.get("code", "")) == raw
            or str(identity.get("name", "")) == raw
        ):
            matches.append(row)

    current_dir = root / "research" / "company_dossiers" / "current"
    if normalized and not matches:
        direct = current_dir / f"{normalized}.json"
        if direct.exists():
            return {"index": None, "dossier": _load_json(direct)}
    if not matches:
        raise DossierError(f"未找到证券：{query}")
    if len(matches) > 1:
        raise DossierError(f"查询不唯一：{query}")
    row = matches[0]
    dossier = None
    if row.get("dossier_path"):
        dossier = _load_json(root / pathlib.PurePosixPath(row["dossier_path"]), required=False)
    return {"index": row, "dossier": dossier}


def due(as_of: dt.date, root: pathlib.Path = ROOT) -> list[dict[str, Any]]:
    root = _assert_allowed_root(root)
    current_dir = root / "research" / "company_dossiers" / "current"
    rows: list[dict[str, Any]] = []
    if not current_dir.exists():
        return rows
    for path in sorted(current_dir.glob("*.json"), key=lambda item: item.name):
        card = _load_json(path)
        schedule = card.get("review_schedule")
        if not isinstance(schedule, dict):
            continue
        next_date = _valid_iso_date(schedule.get("next_review_date"))
        if next_date and dt.date.fromisoformat(next_date) <= as_of:
            rows.append(
                {
                    "ts_code": card.get("ts_code"),
                    "name": (card.get("identity") or {}).get("name"),
                    "next_review_date": next_date,
                    "days_overdue": (as_of - dt.date.fromisoformat(next_date)).days,
                    "reason": schedule.get("reason"),
                    "research_trigger": True,
                    "order_instruction": False,
                    "dossier_path": _display_path(path, root),
                }
            )
    rows.sort(key=lambda row: (row["next_review_date"], row["ts_code"] or ""))
    return rows


def _candidate_values(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in (
            "candidates",
            "symbols",
            "results",
            "candidate_union",
            "dossier_reopen",
        ):
            if isinstance(payload.get(key), list):
                return payload[key]
        if payload.get("ts_code") or payload.get("symbol") or payload.get("code"):
            return [payload]
    raise DossierError("候选输入必须是数组、候选对象，或含 candidates/symbols/results 的对象")


def _resolve_candidate_symbol(
    value: Any,
    universe_by_code: dict[str, list[str]],
) -> str:
    if isinstance(value, dict):
        raw = value.get("ts_code") or value.get("symbol") or value.get("code")
    else:
        raw = value
    text = str(raw or "").strip().upper()
    normalized = _normalise_ts_code(text)
    if normalized:
        return normalized
    if re.fullmatch(r"\d{6}", text):
        candidates = universe_by_code.get(text, [])
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise DossierError(f"候选代码不在 universe 且缺少交易所后缀：{text}")
        raise DossierError(f"候选代码对应多个交易所，请提供 TS_CODE：{text}")
    raise DossierError(f"候选证券代码无效：{raw!r}")


def _load_candidate_file(
    path: pathlib.Path,
    universe_by_code: dict[str, list[str]],
) -> set[str]:
    if not path.exists():
        raise DossierError(f"候选输入不存在：{path}")
    suffix = path.suffix.lower()
    try:
        if suffix == ".csv":
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            values: list[Any] = rows
        elif suffix == ".jsonl":
            values = _parse_jsonl_text(path.read_text(encoding="utf-8"))
        elif suffix == ".json":
            values = _candidate_values(json.loads(path.read_text(encoding="utf-8")))
        else:
            raise DossierError("候选输入只支持 UTF-8 JSON、JSONL 或 CSV")
    except (OSError, UnicodeError, csv.Error, json.JSONDecodeError) as exc:
        raise DossierError(f"候选输入解析失败 {path}: {exc}") from exc
    return {_resolve_candidate_symbol(value, universe_by_code) for value in values}


def _parallel_validation_rows(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        return _parse_jsonl_text(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise DossierError(f"无法读取并行验证日志 {path}: {exc}") from exc


def recall_candidates(
    trade_date: dt.date,
    broad_market_path: pathlib.Path,
    root: pathlib.Path = ROOT,
    dossier_trigger_path: pathlib.Path | None = None,
    expected_path: pathlib.Path | None = None,
    *,
    fact_trigger_path: pathlib.Path | None = None,
    broad_market_baseline: Iterable[str] | None = None,
    write_record: bool = True,
) -> dict[str, Any]:
    """Union broad discovery, dossier due, and fact triggers without exclusions."""
    root = _assert_allowed_root(root)
    universe_rows = _load_universe(root / "state" / "universe" / "ashare_universe.csv")
    universe_by_code: dict[str, list[str]] = defaultdict(list)
    for row in universe_rows:
        universe_by_code[row["ts_code"].split(".", 1)[0]].append(row["ts_code"])

    # Broad-market discovery is loaded first and is the non-negotiable baseline.
    # Every optional dossier/fact-index surface degrades to an empty additive set.
    if broad_market_baseline is None:
        broad = _load_candidate_file(broad_market_path, universe_by_code)
    else:
        broad = set()
        for value in broad_market_baseline:
            symbol = _normalise_ts_code(value)
            if not symbol:
                raise DossierError(f"预读 broad baseline 含无效 TS_CODE：{value!r}")
            broad.add(symbol)
    dossier_errors: list[str] = []
    try:
        dossier_due = {
            str(row["ts_code"])
            for row in due(trade_date, root)
            if _normalise_ts_code(row.get("ts_code"))
        }
    except (DossierError, OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        dossier_due = set()
        dossier_errors.append(f"due: {type(exc).__name__}: {exc}")
    dossier_explicit: set[str] = set()
    if dossier_trigger_path:
        try:
            dossier_explicit = _load_candidate_file(dossier_trigger_path, universe_by_code)
        except (DossierError, OSError, UnicodeError, csv.Error, json.JSONDecodeError, ValueError) as exc:
            dossier_errors.append(
                f"explicit_triggers: {type(exc).__name__}: {exc}"
            )
    dossier = dossier_due | dossier_explicit

    fact_errors: list[str] = []
    fact: set[str] = set()
    if fact_trigger_path:
        try:
            fact = _load_candidate_file(fact_trigger_path, universe_by_code)
        except (DossierError, OSError, UnicodeError, csv.Error, json.JSONDecodeError, ValueError) as exc:
            fact_errors.append(f"fact_index_triggers: {type(exc).__name__}: {exc}")
    expected = (
        _load_candidate_file(expected_path, universe_by_code) if expected_path else set()
    )

    common = (broad & dossier) | (broad & fact) | (dossier & fact)
    broad_only = broad - dossier
    dossier_only = dossier - broad
    scout_only = broad - dossier - fact
    fact_only = fact - broad - dossier
    final_union = broad | dossier | fact
    missed = expected - final_union
    current_dir = root / "research" / "company_dossiers" / "current"
    no_dossier = {
        symbol
        for symbol in broad
        if not (current_dir / f"{symbol}.json").exists()
    }
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "trade_date": trade_date.isoformat(),
        "validation_day": None,
        "phase": None,
        "entry_policy": "BROAD_MARKET_UNION_DOSSIER_REOPEN",
        "union_policy": "BROAD_MARKET_UNION_DOSSIER_DUE_UNION_FACT_INDEX_TRIGGERS",
        "broad_market": sorted(broad),
        "dossier_due": sorted(dossier_due),
        "dossier_explicit_triggers": sorted(dossier_explicit),
        "dossier_reopen": sorted(dossier),
        "fact_index_triggers": sorted(fact),
        "broad_only": sorted(broad_only),
        "dossier_only": sorted(dossier_only),
        "scout_only": sorted(scout_only),
        "fact_only": sorted(fact_only),
        "common": sorted(common),
        "final_union": sorted(final_union),
        "candidate_union": sorted(final_union),
        "broad_market_baseline_preserved": broad <= final_union,
        "dossier_reopen_status": "OK" if not dossier_errors else "DEGRADED_BROAD_BASELINE_PRESERVED",
        "dossier_reopen_errors": dossier_errors,
        "fact_index_status": (
            "NOT_PROVIDED_EMPTY" if fact_trigger_path is None else
            "OK" if not fact_errors else
            "DEGRADED_BROAD_BASELINE_PRESERVED"
        ),
        "fact_index_errors": fact_errors,
        "no_dossier_but_retained": sorted(no_dossier),
        "expected_reference_provided": expected_path is not None,
        "expected_candidates": sorted(expected),
        "missed": sorted(missed),
        "stale_action": "REFRESH_RESEARCH_ONLY",
        "negative_prior_conclusion_is_exclusion": False,
        "research_trigger_is_order": False,
    }
    if not write_record:
        record["validation_day"] = 1
        record["phase"] = "PARALLEL_VALIDATION_1_OF_10"
        return record

    log_path = root / "research" / "company_dossiers" / "parallel_validation.jsonl"
    existing = _parallel_validation_rows(log_path)
    by_date = {
        str(row.get("trade_date")): row
        for row in existing
        if isinstance(row, dict) and row.get("trade_date")
    }
    by_date[trade_date.isoformat()] = record
    rows = [by_date[key] for key in sorted(by_date)]
    for index, row in enumerate(rows, start=1):
        row["validation_day"] = index
        row["phase"] = (
            f"PARALLEL_VALIDATION_{index}_OF_10"
            if index <= 10
            else "POST_PARALLEL_VALIDATION_UNION_DEFAULT"
        )
    _atomic_write_text(log_path, _jsonl_text(rows), root, _parse_jsonl_text)
    result = next(row for row in rows if row["trade_date"] == trade_date.isoformat())
    latest_path = root / "research" / "company_dossiers" / "latest_recall.json"
    _atomic_write_text(latest_path, _json_text(result), root, json.loads)
    return result


def _normalised_key(key: Any) -> str:
    return re.sub(r"[\s-]+", "_", str(key).strip().lower())


def _find_forbidden_market_series(value: Any, path: str = "$") -> list[str]:
    errors: list[str] = []
    if isinstance(value, dict):
        keys = {_normalised_key(key) for key in value}
        for key, child in value.items():
            normalized = _normalised_key(key)
            if (
                normalized in FORBIDDEN_KEY_EXACT
                or "ohlcv" in normalized
                or "kline" in normalized
                or "candlestick" in normalized
            ):
                errors.append(f"{path}.{key}: 禁止持久化 K线/OHLCV 字段")
            errors.extend(_find_forbidden_market_series(child, f"{path}.{key}"))
        if {"open", "high", "low", "close"}.issubset(keys):
            errors.append(f"{path}: 检测到 OHLC 对象")
    elif isinstance(value, list):
        if len(value) > 1 and all(isinstance(item, dict) for item in value):
            item_keys = [
                {_normalised_key(key) for key in item}
                for item in value
                if isinstance(item, dict)
            ]
            if item_keys and all(
                {"open", "high", "low", "close"}.issubset(keys)
                or {"o", "h", "l", "c"}.issubset(keys)
                for keys in item_keys
            ):
                errors.append(f"{path}: 检测到 OHLCV 形状序列")
        for index, child in enumerate(value):
            errors.extend(_find_forbidden_market_series(child, f"{path}[{index}]"))
    return errors


def _validate_card(card: Any, source: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(card, dict):
        return [f"{source}: current 卡不是 JSON 对象"]
    required = {
        "schema_version",
        "ts_code",
        "identity",
        "coverage",
        "research_snapshot",
        "valuation_snapshot",
        "catalysts",
        "invalidation",
        "review_schedule",
        "refs",
        "audit",
    }
    for key in sorted(required - set(card)):
        errors.append(f"{source}: 缺少字段 {key}")
    symbol = _normalise_ts_code(card.get("ts_code"))
    if not symbol:
        errors.append(f"{source}: ts_code 无效")
    if card.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"{source}: schema_version 必须为 {SCHEMA_VERSION}")

    identity = card.get("identity")
    if not isinstance(identity, dict) or identity.get("ts_code") != symbol:
        errors.append(f"{source}: identity.ts_code 不一致")
    coverage = card.get("coverage")
    if not isinstance(coverage, dict):
        errors.append(f"{source}: coverage 必须是对象")
    else:
        if coverage.get("status") not in {"POSITION", "WATCHLIST", "RESEARCHED", "UNCOVERED"}:
            errors.append(f"{source}: coverage.status 无效")
        if coverage.get("research_trigger_is_order") is not False:
            errors.append(f"{source}: research_trigger_is_order 必须为 false")
    snapshot = card.get("research_snapshot")
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("file_count"), int):
        errors.append(f"{source}: research_snapshot.file_count 必须为整数")
    valuation = card.get("valuation_snapshot")
    if not isinstance(valuation, dict) or not {"price_anchor", "as_of"}.issubset(valuation):
        errors.append(f"{source}: valuation_snapshot 必须含 price_anchor 和 as_of")
    for key in ("catalysts", "invalidation"):
        if not isinstance(card.get(key), list):
            errors.append(f"{source}: {key} 必须是数组")
    schedule = card.get("review_schedule")
    if not isinstance(schedule, dict):
        errors.append(f"{source}: review_schedule 必须是对象")
    else:
        if schedule.get("order_instruction") is not False:
            errors.append(f"{source}: review_schedule.order_instruction 必须为 false")
        date_value = schedule.get("next_review_date")
        if date_value is not None and _valid_iso_date(date_value) != date_value:
            errors.append(f"{source}: next_review_date 必须是 YYYY-MM-DD 或 null")
    refs = card.get("refs")
    if not isinstance(refs, dict) or not isinstance(refs.get("auto"), list) or not isinstance(refs.get("manual"), list):
        errors.append(f"{source}: refs.auto/manual 必须是数组")
    audit = card.get("audit")
    if not isinstance(audit, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(audit.get("source_fingerprint", ""))):
        errors.append(f"{source}: audit.source_fingerprint 无效")
    errors.extend(f"{source}: {item}" for item in _find_forbidden_market_series(card))
    return errors


def validate_repository(root: pathlib.Path = ROOT) -> list[str]:
    root = _assert_allowed_root(root)
    errors: list[str] = []
    schema_path = root / "research" / "company_dossiers" / "schema.json"
    index_path = root / "research" / "company_dossiers" / "index.jsonl"
    current_dir = root / "research" / "company_dossiers" / "current"
    universe_path = root / "state" / "universe" / "ashare_universe.csv"
    positions_path = root / "state" / "positions.json"
    watchlist_path = root / "state" / "news_watchlist.json"

    try:
        schema = _load_json(schema_path)
        if not isinstance(schema, dict) or schema.get("type") != "object":
            errors.append("schema.json: 根 schema 必须是 object")
    except DossierError as exc:
        errors.append(str(exc))

    try:
        universe_rows = _load_universe(universe_path)
        universe_map = {row["ts_code"]: row for row in universe_rows}
    except DossierError as exc:
        errors.append(str(exc))
        universe_rows = []
        universe_map = {}
    try:
        positions = _active_positions(_load_json(positions_path))
        watchlist = _watchlist_entries(_load_json(watchlist_path))
    except DossierError as exc:
        errors.append(str(exc))
        positions, watchlist = {}, {}

    try:
        index_rows = _load_index(root)
    except DossierError as exc:
        errors.append(str(exc))
        index_rows = []
    index_symbols: list[str] = []
    for line_number, row in enumerate(index_rows, start=1):
        source = f"index.jsonl:{line_number}"
        symbol = _normalise_ts_code(row.get("ts_code"))
        if not symbol:
            errors.append(f"{source}: ts_code 无效")
            continue
        index_symbols.append(symbol)
        if symbol not in universe_map:
            errors.append(f"{source}: 非 universe 证券不得进入 index")
        if row.get("identity", {}).get("ts_code") != symbol:
            errors.append(f"{source}: identity.ts_code 不一致")
        errors.extend(f"{source}: {item}" for item in _find_forbidden_market_series(row))
        dossier_ref = row.get("dossier_path")
        expected = f"research/company_dossiers/current/{symbol}.json"
        dossier_exists = (current_dir / f"{symbol}.json").exists()
        if dossier_exists and dossier_ref != expected:
            errors.append(f"{source}: dossier_path 应为 {expected}")
        if not dossier_exists and dossier_ref is not None:
            errors.append(f"{source}: dossier_path 指向不存在文件")
    if len(index_symbols) != len(set(index_symbols)):
        errors.append("index.jsonl: ts_code 重复")
    if set(index_symbols) != set(universe_map):
        missing = len(set(universe_map) - set(index_symbols))
        extra = len(set(index_symbols) - set(universe_map))
        errors.append(f"index.jsonl: 必须逐一覆盖 universe（缺 {missing}，多 {extra}）")

    current_symbols: set[str] = set()
    if current_dir.exists():
        for path in sorted(current_dir.glob("*.json"), key=lambda item: item.name):
            source = _display_path(path, root)
            try:
                card = _load_json(path)
            except DossierError as exc:
                errors.append(str(exc))
                continue
            errors.extend(_validate_card(card, source))
            symbol = _normalise_ts_code(card.get("ts_code")) if isinstance(card, dict) else None
            if symbol:
                current_symbols.add(symbol)
                if path.stem != symbol:
                    errors.append(f"{source}: 文件名必须等于 ts_code")
    active_missing = (set(positions) | set(watchlist)) - current_symbols
    for symbol in sorted(active_missing):
        errors.append(f"current: 活动证券缺少基础卡 {symbol}")

    validation_path = root / "research" / "company_dossiers" / "parallel_validation.jsonl"
    try:
        validation_rows = _parallel_validation_rows(validation_path)
    except DossierError as exc:
        errors.append(str(exc))
        validation_rows = []
    dates: list[str] = []
    for line_number, row in enumerate(validation_rows, start=1):
        source = f"parallel_validation.jsonl:{line_number}"
        broad = set(row.get("broad_market", []))
        dossier = set(row.get("dossier_reopen", []))
        fact = set(row.get("fact_index_triggers", []))
        union = broad | dossier | fact
        dates.append(str(row.get("trade_date", "")))
        if set(row.get("candidate_union", [])) != union:
            errors.append(f"{source}: 交易研究入口不是 broad UNION dossier UNION fact")
        if set(row.get("broad_only", [])) != broad - dossier:
            errors.append(f"{source}: broad_only 分类错误")
        if set(row.get("dossier_only", [])) != dossier - broad:
            errors.append(f"{source}: dossier_only 分类错误")
        common = (broad & dossier) | (broad & fact) | (dossier & fact)
        if set(row.get("common", [])) != common:
            errors.append(f"{source}: common 分类错误")
        if "final_union" in row and set(row.get("final_union", [])) != union:
            errors.append(f"{source}: final_union 分类错误")
        if "scout_only" in row and set(row.get("scout_only", [])) != broad - dossier - fact:
            errors.append(f"{source}: scout_only 分类错误")
        if "fact_only" in row and set(row.get("fact_only", [])) != fact - broad - dossier:
            errors.append(f"{source}: fact_only 分类错误")
        if row.get("entry_policy") != "BROAD_MARKET_UNION_DOSSIER_REOPEN":
            errors.append(f"{source}: entry_policy 必须固定为并集")
        if row.get("negative_prior_conclusion_is_exclusion") is not False:
            errors.append(f"{source}: 旧负面结论不得成为排除条件")
        if row.get("research_trigger_is_order") is not False:
            errors.append(f"{source}: research trigger 不是订单")
        errors.extend(f"{source}: {item}" for item in _find_forbidden_market_series(row))
    if dates != sorted(set(dates)):
        errors.append("parallel_validation.jsonl: trade_date 必须唯一并升序")
    for index, row in enumerate(validation_rows, start=1):
        expected_phase = (
            f"PARALLEL_VALIDATION_{index}_OF_10"
            if index <= 10
            else "POST_PARALLEL_VALIDATION_UNION_DEFAULT"
        )
        if row.get("validation_day") != index or row.get("phase") != expected_phase:
            errors.append(f"parallel_validation.jsonl:{index}: 前10交易日序号或阶段错误")
    return errors


def _add_root_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", type=pathlib.Path, default=ROOT, help="仓库根目录")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="KAT-Ashare 公司履历真相层")
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build-index", help="构建全市场索引并合并活动 current 卡")
    _add_root_argument(build)

    lookup_parser = sub.add_parser("lookup", help="按 TS_CODE、六位代码或精确名称查询")
    lookup_parser.add_argument("query")
    _add_root_argument(lookup_parser)

    due_parser = sub.add_parser("due", help="列出到期研究触发；不生成订单")
    due_parser.add_argument("--as-of", help="YYYY-MM-DD，默认今天")
    _add_root_argument(due_parser)

    recall_parser = sub.add_parser(
        "recall", help="将现有全市场发现与 dossier 重开触发取并集并记录并行验证"
    )
    recall_parser.add_argument("--trade-date", required=True, help="交易日 YYYY-MM-DD")
    recall_parser.add_argument(
        "--broad-market", type=pathlib.Path, required=True, help="现有 scout 的 JSON/JSONL/CSV 候选"
    )
    recall_parser.add_argument(
        "--dossier-triggers", type=pathlib.Path, help="可选显式 dossier 重开候选"
    )
    recall_parser.add_argument(
        "--fact-index-triggers", type=pathlib.Path,
        help="可选公司事实变化候选；读取或解析失败时按空增量降级",
    )
    recall_parser.add_argument(
        "--expected", type=pathlib.Path, help="可选独立候选集，用于记录漏检"
    )
    _add_root_argument(recall_parser)

    validate_parser = sub.add_parser("validate", help="校验 index、current、schema 与无K线约束")
    _add_root_argument(validate_parser)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "build-index":
            print(json.dumps(build_index(args.root), ensure_ascii=False, indent=2))
            return 0
        if args.command == "lookup":
            print(json.dumps(lookup(args.query, args.root), ensure_ascii=False, indent=2))
            return 0
        if args.command == "due":
            as_of = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
            print(json.dumps(due(as_of, args.root), ensure_ascii=False, indent=2))
            return 0
        if args.command == "recall":
            result = recall_candidates(
                dt.date.fromisoformat(args.trade_date),
                args.broad_market,
                args.root,
                args.dossier_triggers,
                args.expected,
                fact_trigger_path=args.fact_index_triggers,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        errors = validate_repository(args.root)
        if errors:
            print(json.dumps({"ok": False, "errors": errors}, ensure_ascii=False, indent=2))
            return 1
        print(json.dumps({"ok": True, "errors": []}, ensure_ascii=False, indent=2))
        return 0
    except (DossierError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
