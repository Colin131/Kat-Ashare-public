#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Merge the immutable broad Scout baseline with additive specialist Scouts.

The merger is deliberately mechanical: it validates freshness and schemas,
unions candidates by TS_CODE, retains every independent thesis, and never
makes an investment decision or removes a broad-baseline candidate.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import sys
import tempfile
from typing import Any, Iterable, Sequence

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.workers.trading_day_gate import STATUS_OPEN, guard_worker  # noqa: E402


BJ = dt.timezone(dt.timedelta(hours=8))
SCHEMA_VERSION = 1
TS_CODE_RE = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
LEGACY_BSE_ALIAS_RE = re.compile(r"^(920\d{3})\.SH$")
PROVIDER_BSE_CODE_RE = re.compile(r"^(920\d{3})\.BJ$")
EVIDENCE_PENDING_STATUS = "EVIDENCE_PENDING_RETAIN_IN_UNION"

SPECIALISTS = {
    "resources_cycle": "资源与周期",
    "manufacturing": "制造与高端装备",
    "tmt": "TMT与科技",
    "consumer_health": "消费与医药",
    "finance_infra": "金融、地产、公用事业与交通",
}

MIDDAY_SLOT = "MIDDAY"
POST_CLOSE_SLOT = "POST_CLOSE"
OUTSIDE_SLOT = "OUTSIDE_SCHEDULE"


class MultiScoutMergeError(RuntimeError):
    pass


class BSESymbolMappingError(MultiScoutMergeError):
    """A legacy 920.SH alias cannot be safely emitted or silently ignored."""


def classify_run_slot(value: dt.datetime) -> str:
    local = value.astimezone(BJ)
    minute = local.hour * 60 + local.minute
    if 9 * 60 <= minute < 16 * 60:
        return MIDDAY_SLOT
    if 18 * 60 <= minute < 24 * 60:
        return POST_CLOSE_SLOT
    return OUTSIDE_SLOT


def _parse_run_at(value: str | None) -> dt.datetime:
    if not value:
        return dt.datetime.now(BJ)
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BJ)
    return parsed.astimezone(BJ)


def _atomic_write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _load_json(path: pathlib.Path) -> tuple[dict[str, Any], bytes]:
    raw = path.read_bytes()
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise MultiScoutMergeError(f"无法解析 {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise MultiScoutMergeError(f"{path} 顶层必须是JSON对象")
    return value, raw


def _candidate_code(value: Any) -> str | None:
    if isinstance(value, str):
        code = value.strip().upper()
    elif isinstance(value, dict):
        code = str(value.get("ts_code") or "").strip().upper()
    else:
        return None
    return code if TS_CODE_RE.fullmatch(code) else None


def _load_bse_symbol_map(
    root: pathlib.Path,
) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    """Load stock_basic-backed BSE aliases from the company fact index.

    The local company universe historically represents BSE 920-series symbols
    with a synthetic ``.SH`` suffix.  The fact index preserves the real
    Tushare ``.BJ`` identity alongside that compatibility alias.  The union is
    a provider-facing candidate artifact, so it must restore the proven BSE
    identity instead of leaking the synthetic suffix.
    """
    path = root / "research" / "company_fact_index" / "index.jsonl"
    audit: dict[str, Any] = {
        "status": "MISSING",
        "path": str(path.relative_to(root)),
        "evidence": "Tushare stock_basic-derived provider identity",
        "verified_alias_count": 0,
    }
    if not path.exists():
        return {}, audit

    raw = path.read_bytes()
    aliases: dict[str, dict[str, str]] = {}
    try:
        for line_number, raw_line in enumerate(raw.splitlines(), start=1):
            if not raw_line.strip():
                continue
            row = json.loads(raw_line.decode("utf-8"))
            if not isinstance(row, dict):
                raise ValueError("row must be a JSON object")
            legacy_code = str(row.get("ts_code") or "").strip().upper()
            if not LEGACY_BSE_ALIAS_RE.fullmatch(legacy_code):
                continue
            facts = row.get("facts") or {}
            identity = facts.get("identity") or {}
            provider_code = str(identity.get("provider_ts_code") or "").strip().upper()
            provider_exchange = str(identity.get("provider_exchange") or "").strip().upper()
            provider_market = str(identity.get("provider_market") or "").strip()
            provider_listed = identity.get("provider_listed_member") is True
            legacy_match = LEGACY_BSE_ALIAS_RE.fullmatch(legacy_code)
            provider_match = PROVIDER_BSE_CODE_RE.fullmatch(provider_code)
            if not (
                legacy_match
                and provider_match
                and legacy_match.group(1) == provider_match.group(1)
                and provider_exchange == "BSE"
                and provider_market == "北交所"
                and provider_listed
            ):
                continue
            aliases[legacy_code] = {
                "ts_code": provider_code,
                "name": str(identity.get("name") or "").strip(),
            }
    except (UnicodeError, json.JSONDecodeError, ValueError, AttributeError) as exc:
        raise MultiScoutMergeError(
            f"无法解析北交所stock_basic身份映射 {path} 第{line_number}行: {exc}"
        ) from exc

    audit.update(
        {
            "status": "AVAILABLE",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "verified_alias_count": len(aliases),
        }
    )
    return aliases, audit


def _candidate_objects(
    values: Iterable[Any],
    source: str,
    *,
    bse_symbol_map: dict[str, dict[str, str]] | None = None,
    normalization_events: list[dict[str, str]] | None = None,
    identity_merge_events: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen_source_codes: set[str] = set()
    canonical_origins: dict[str, set[str]] = {}
    for index, value in enumerate(values, start=1):
        source_code = _candidate_code(value)
        if not source_code:
            raise MultiScoutMergeError(f"{source} candidates[{index}] 缺少合法TS_CODE")
        if source_code in seen_source_codes:
            raise MultiScoutMergeError(f"{source} 内重复原始候选 {source_code}")
        seen_source_codes.add(source_code)
        code = source_code
        mapped = (bse_symbol_map or {}).get(source_code)
        if mapped:
            code = mapped["ts_code"]
            if normalization_events is not None:
                normalization_events.append(
                    {
                        "source": source,
                        "ts_code": code,
                        "source_ts_code": source_code,
                        "rule": "VERIFIED_920_ALIAS_TO_BJ",
                    }
                )
        elif LEGACY_BSE_ALIAS_RE.fullmatch(source_code):
            raise BSESymbolMappingError(
                f"{source} candidates[{index}] 的 {source_code} 疑似北交所兼容别名，"
                "但company fact index缺少同号.BJ/BSE stock_basic证明"
            )
        origins = canonical_origins.setdefault(code, set())
        if origins:
            prior_has_provider_code = code in origins
            prior_has_verified_alias = any(
                (bse_symbol_map or {}).get(origin, {}).get("ts_code") == code
                for origin in origins
            )
            current_is_provider_code = (
                source_code == code and PROVIDER_BSE_CODE_RE.fullmatch(code) is not None
            )
            current_is_verified_alias = bool(mapped and mapped.get("ts_code") == code)
            verified_alias_pair = (
                current_is_verified_alias and prior_has_provider_code
            ) or (current_is_provider_code and prior_has_verified_alias)
            if not verified_alias_pair:
                raise MultiScoutMergeError(f"{source} 内重复候选 {code}")
            if identity_merge_events is not None:
                identity_merge_events.append(
                    {
                        "source": source,
                        "ts_code": code,
                        "source_ts_codes": sorted(origins | {source_code}),
                        "rule": "VERIFIED_PROVIDER_AND_LEGACY_ALIAS_IDENTITY_MERGE",
                    }
                )
        origins.add(source_code)
        record = dict(value) if isinstance(value, dict) else {"ts_code": code}
        record["ts_code"] = code
        if code != source_code:
            record["source_ts_code"] = source_code
            if not record.get("name") and mapped and mapped.get("name"):
                record["name"] = mapped["name"]
        result.append(record)
    return result


def _nonempty_text(value: Any) -> str:
    return str(value or "").strip()


def _evidence_pending_objects(
    values: Iterable[Any],
    source: str,
    *,
    bse_symbol_map: dict[str, dict[str, str]] | None = None,
    normalization_events: list[dict[str, str]] | None = None,
    identity_merge_events: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Validate additive candidates whose fact anchor exists but body is pending.

    Pending evidence is a recall-preservation state, not an economic conclusion.
    The strict shape prevents a vague error count from being promoted into the
    union without a per-security audit trail.
    """
    raw_values = list(values)
    candidates = _candidate_objects(
        raw_values,
        f"{source}.evidence_pending",
        bse_symbol_map=bse_symbol_map,
        normalization_events=normalization_events,
        identity_merge_events=identity_merge_events,
    )
    for index, (raw, candidate) in enumerate(zip(raw_values, candidates), start=1):
        if not isinstance(raw, dict):
            raise MultiScoutMergeError(
                f"{source} evidence_pending[{index}] 必须是JSON对象"
            )
        required_text = ("name", "pending_reason", "owner")
        missing_text = [key for key in required_text if not _nonempty_text(raw.get(key))]
        fact_anchor = raw.get("fact_anchor")
        if not isinstance(fact_anchor, dict):
            missing_text.append("fact_anchor")
        else:
            for key in ("title", "published_at_bj", "url"):
                if not _nonempty_text(fact_anchor.get(key)):
                    missing_text.append(f"fact_anchor.{key}")
        missing_fields = raw.get("missing_fields")
        if not (
            isinstance(missing_fields, list)
            and missing_fields
            and all(_nonempty_text(item) for item in missing_fields)
        ):
            missing_text.append("missing_fields")
        next_fetch = raw.get("next_fetch")
        if not isinstance(next_fetch, dict):
            missing_text.append("next_fetch")
        else:
            for key in ("at_bj", "action"):
                if not _nonempty_text(next_fetch.get(key)):
                    missing_text.append(f"next_fetch.{key}")
        execution_friction = raw.get("execution_friction")
        if not isinstance(execution_friction, dict):
            missing_text.append("execution_friction")
        else:
            for key in ("turnover_amount_cny", "liquidity_status", "as_of_bj"):
                if key not in execution_friction:
                    missing_text.append(f"execution_friction.{key}")
        if missing_text:
            raise MultiScoutMergeError(
                f"{source} evidence_pending[{index}] 缺少逐码审计字段: "
                + ", ".join(sorted(set(missing_text)))
            )
        candidate["retention_status"] = EVIDENCE_PENDING_STATUS
        candidate["_union_source_type"] = "sector_evidence_pending"
        if not candidate.get("thesis"):
            candidate["thesis"] = candidate.get("pending_reason")
    return candidates


def _coverage_loss_codes(
    errors: Any,
    bse_symbol_map: dict[str, dict[str, str]] | None = None,
) -> set[str]:
    result: set[str] = set()
    if not isinstance(errors, list):
        return result
    for error in errors:
        if not isinstance(error, dict):
            continue
        coverage_loss = error.get("coverage_loss")
        truncation = error.get("candidate_truncation") is True
        if not truncation:
            try:
                truncation = float(coverage_loss or 0) > 0
            except (TypeError, ValueError):
                truncation = False
        if not truncation:
            continue
        for value in error.get("affected_codes") or []:
            code = _candidate_code(value)
            if code:
                code = (bse_symbol_map or {}).get(code, {}).get("ts_code", code)
                result.add(code)
    return result


def _as_date(value: Any) -> dt.date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def _baseline_date(value: dict[str, Any]) -> dt.date | None:
    date_value = _as_date(value.get("trade_date"))
    if date_value:
        return date_value
    text = str(value.get("as_of_bj") or "")
    match = re.search(r"\d{4}-\d{2}-\d{2}", text)
    return _as_date(match.group(0)) if match else None


def _source_entry(
    candidate: dict[str, Any],
    source_id: str,
    source_name: str,
    source_type: str,
) -> dict[str, Any]:
    entry = {
        "source_id": source_id,
        "source_name": source_name,
        "source_type": source_type,
        "rank": candidate.get("rank"),
        "thesis": candidate.get("thesis"),
        "catalyst": candidate.get("catalyst"),
        "catalyst_date": candidate.get("catalyst_date"),
        "current_price": candidate.get("current_price"),
        "price_as_of": candidate.get("price_as_of"),
        "next_step": candidate.get("next_step"),
    }
    if candidate.get("source_ts_code"):
        entry["source_ts_code"] = candidate["source_ts_code"]
    for key in (
        "retention_status",
        "pending_reason",
        "fact_anchor",
        "missing_fields",
        "owner",
        "next_fetch",
        "execution_constraints",
        "execution_friction",
    ):
        if key in candidate:
            entry[key] = candidate[key]
    return entry


def _add_candidate(
    merged: dict[str, dict[str, Any]],
    candidate: dict[str, Any],
    source_id: str,
    source_name: str,
    source_type: str,
) -> None:
    code = candidate["ts_code"]
    item = merged.setdefault(
        code,
        {
            "ts_code": code,
            "name": candidate.get("name"),
            "sources": [],
            "evidence_records": [],
        },
    )
    if not item.get("name") and candidate.get("name"):
        item["name"] = candidate.get("name")
    if source_id not in item["sources"]:
        item["sources"].append(source_id)
    item["evidence_records"].append(
        _source_entry(candidate, source_id, source_name, source_type)
    )


def _load_dossier_increment(
    root: pathlib.Path,
    trade_date: dt.date,
    *,
    bse_symbol_map: dict[str, dict[str, str]],
    normalization_events: list[dict[str, str]],
    identity_merge_events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    path = root / "research" / "company_dossiers" / "latest_recall.json"
    if not path.exists():
        return [], {"status": "MISSING", "path": str(path.relative_to(root))}
    try:
        value, raw = _load_json(path)
        recall_date = _as_date(value.get("trade_date"))
        if recall_date != trade_date:
            return [], {
                "status": "STALE_IGNORED",
                "path": str(path.relative_to(root)),
                "trade_date": str(value.get("trade_date") or ""),
            }
        # New artifacts expose the maintenance-only layers directly.  Do not
        # count the embedded broad-market baseline as a dossier recall.
        if "dossier_reopen" in value or "fact_only" in value:
            raw_candidates = [
                *(value.get("dossier_reopen") or []),
                *(value.get("fact_only") or []),
            ]
        else:
            # Backward-compatible audit for old fixtures/artifacts. These
            # records remain maintenance-only and never enter the opportunity
            # union below.
            raw_candidates = value.get("final_union")
            if raw_candidates is None:
                raw_candidates = value.get("candidate_union") or []
        candidates = _candidate_objects(
            raw_candidates,
            "dossier_fact_union",
            bse_symbol_map=bse_symbol_map,
            normalization_events=normalization_events,
            identity_merge_events=identity_merge_events,
        )
        return candidates, {
            "status": "FRESH",
            "path": str(path.relative_to(root)),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "candidate_count": len(candidates),
            "unique_candidate_count": len(
                {candidate["ts_code"] for candidate in candidates}
            ),
        }
    except BSESymbolMappingError:
        raise
    except (OSError, MultiScoutMergeError) as exc:
        return [], {
            "status": "INVALID_IGNORED",
            "path": str(path.relative_to(root)),
            "error": str(exc),
        }


def _load_specialist(
    root: pathlib.Path,
    scout_id: str,
    trade_date: dt.date,
    slot: str,
    *,
    bse_symbol_map: dict[str, dict[str, str]],
    normalization_events: list[dict[str, str]],
    identity_merge_events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    path = root / "state" / "scout_specialists" / scout_id / "latest.json"
    audit: dict[str, Any] = {
        "scout_id": scout_id,
        "scout_name": SPECIALISTS[scout_id],
        "path": str(path.relative_to(root)),
    }
    if not path.exists():
        audit["status"] = "MISSING"
        return [], audit
    try:
        value, raw = _load_json(path)
        audit.update(
            {
                "reported_status": value.get("status"),
                "trade_date": value.get("trade_date"),
                "run_slot": value.get("run_slot"),
                "as_of_bj": value.get("as_of_bj"),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
        if value.get("scout_id") != scout_id:
            raise MultiScoutMergeError(
                f"scout_id={value.get('scout_id')!r} 与目录 {scout_id!r} 不一致"
            )
        if _as_date(value.get("trade_date")) != trade_date or value.get("run_slot") != slot:
            audit["status"] = "STALE_OR_SLOT_MISMATCH_IGNORED"
            return [], audit
        if value.get("status") not in {"SUCCESS", "EMPTY_SUCCESS", "DEGRADED"}:
            raise MultiScoutMergeError(f"不接受status={value.get('status')!r}")
        candidates = _candidate_objects(
            value.get("candidates") or [],
            scout_id,
            bse_symbol_map=bse_symbol_map,
            normalization_events=normalization_events,
            identity_merge_events=identity_merge_events,
        )
        pending_error: str | None = None
        try:
            pending_candidates = _evidence_pending_objects(
                value.get("evidence_pending") or [],
                scout_id,
                bse_symbol_map=bse_symbol_map,
                normalization_events=normalization_events,
                identity_merge_events=identity_merge_events,
            )
        except MultiScoutMergeError as exc:
            pending_candidates = []
            pending_error = str(exc)
        retained_codes = {
            candidate["ts_code"] for candidate in candidates + pending_candidates
        }
        affected_codes = _coverage_loss_codes(value.get("errors"), bse_symbol_map)
        retention_gap_codes = sorted(affected_codes - retained_codes)
        audit["status"] = "FRESH"
        audit["candidate_count"] = len(candidates)
        audit["evidence_pending_count"] = len(pending_candidates)
        audit["retained_union_input_count"] = len(retained_codes)
        audit["coverage_loss_affected_codes"] = sorted(affected_codes)
        audit["retention_gap_codes"] = retention_gap_codes
        if pending_error:
            audit["retention_contract_status"] = "INVALID_EVIDENCE_PENDING"
            audit["retention_contract_error"] = pending_error
        elif retention_gap_codes:
            audit["retention_contract_status"] = "DEGRADED_UNRETAINED_COVERAGE_LOSS"
        elif affected_codes or pending_candidates:
            audit["retention_contract_status"] = "PASS"
        else:
            audit["retention_contract_status"] = "NOT_APPLICABLE"
        audit["coverage"] = value.get("coverage") or {}
        return candidates + pending_candidates, audit
    except BSESymbolMappingError:
        raise
    except (OSError, MultiScoutMergeError) as exc:
        audit["status"] = "INVALID_IGNORED"
        audit["error"] = str(exc)
        return [], audit


def _render_markdown(result: dict[str, Any]) -> str:
    baseline_count = result["baseline"]["candidate_count"]
    fresh_count = result["metrics"]["fresh_specialist_count"]
    union_count = result["metrics"]["union_candidate_count"]
    lines = [
        f"UNION_ASOF: {result['as_of_bj']}",
        (
            "TOP: 六Scout纯并集已生成；"
            f"baseline={baseline_count}，行业Scout新鲜={fresh_count}/5，"
            f"最终候选={union_count}。本文件只提供证据召回，不是交易决定。"
        ),
        "",
        "# 六 Scout 合并候选队列",
        "",
        "## 运行状态",
        "",
        f"- 时段：`{result['run_slot']}`",
        f"- 基线完整保留：`{str(result['baseline_preserved']).lower()}`",
        (
            f"- 公司履历/事实维护层：`{result['dossier_fact']['status']}`；"
            f"维护召回 `{result['dossier_fact'].get('maintenance_candidate_count', 0)}`；"
            "机会增量 `0`"
        ),
    ]
    for item in result["specialists"]:
        reported = item.get("reported_status")
        reported_suffix = f"，worker自报 `{reported}`" if reported else ""
        lines.append(
            f"- `{item['scout_id']}`：文件 `{item['status']}`{reported_suffix}，"
            f"候选 `{item.get('candidate_count', 0)}`，"
            f"待补证保留 `{item.get('evidence_pending_count', 0)}`，"
            f"并集仍未保留覆盖损失 "
            f"`{len(item.get('union_retention_gap_codes') or [])}`"
        )
    lines.extend(["", "## Merged Evidence Queue", ""])
    if not result["candidates"]:
        lines.append("本轮合并候选为空。")
    else:
        for index, item in enumerate(result["candidates"], start=1):
            name = f" {item['name']}" if item.get("name") else ""
            sources = "、".join(item["sources"])
            lines.append(f"{index}. `{item['ts_code']}`{name}；来源：{sources}")
            for evidence in item["evidence_records"]:
                thesis = evidence.get("thesis") or evidence.get("catalyst")
                if thesis:
                    lines.append(f"   - {evidence['source_name']}：{thesis}")
    lines.extend(
        [
            "",
            "## 审计说明",
            "",
            "- `baseline` 候选无条件保留；五个行业 Scout 只能增加机会召回。",
            "- 公司履历到期、重开和原始事实索引只进入维护队列；除非被 Scout 独立选中，否则不得进入机会并集。",
            "- 有逐码事实锚但正文待补的 `evidence_pending` 进入并集；这只保留召回，不代表经济方向或交易判断。",
            "- 成交额、盘口与价差是执行摩擦字段，不能由合并器作为经济候选删除条件。",
            "- 合并器不比较不同 Scout 的主观分数，不作交易排序、仓位或买卖决定。",
            "- 同一证券的不同 thesis 分别保留，供 CIO 横向比较。",
            "",
        ]
    )
    return "\n".join(lines)


def merge(
    *,
    root: pathlib.Path = ROOT,
    run_at_bj: dt.datetime | None = None,
) -> dict[str, Any]:
    root = root.resolve()
    run_at = (run_at_bj or dt.datetime.now(BJ)).astimezone(BJ)
    trade_date = run_at.date()
    slot = classify_run_slot(run_at)
    if slot == OUTSIDE_SLOT:
        raise MultiScoutMergeError("合并仅允许在午间或盘后调度时段运行")

    baseline_path = root / "state" / "discovery_candidates.json"
    if not baseline_path.exists():
        raise MultiScoutMergeError("缺少不可退化基线 state/discovery_candidates.json")
    baseline_value, baseline_raw = _load_json(baseline_path)
    bse_symbol_map, bse_mapping_audit = _load_bse_symbol_map(root)
    normalization_events: list[dict[str, str]] = []
    identity_merge_events: list[dict[str, Any]] = []
    baseline_candidates = _candidate_objects(
        baseline_value.get("candidates") or [],
        "broad_market_baseline",
        bse_symbol_map=bse_symbol_map,
        normalization_events=normalization_events,
        identity_merge_events=identity_merge_events,
    )
    baseline_codes = {item["ts_code"] for item in baseline_candidates}
    baseline_trade_date = _baseline_date(baseline_value)

    merged: dict[str, dict[str, Any]] = {}
    for candidate in baseline_candidates:
        _add_candidate(merged, candidate, "baseline", "现有全市场Scout", "baseline")

    dossier_candidates, dossier_audit = _load_dossier_increment(
        root,
        trade_date,
        bse_symbol_map=bse_symbol_map,
        normalization_events=normalization_events,
        identity_merge_events=identity_merge_events,
    )
    # Dossier due/reopen and raw fact-index hits are maintenance inputs, not
    # opportunity nominations. Keep the audit trail visible, but do not add a
    # security to the CIO opportunity union solely because a dossier is stale
    # or a mechanical trigger fired. Scout 0 or a sector Scout must select it.
    dossier_audit["maintenance_candidate_count"] = len(dossier_candidates)
    dossier_audit["opportunity_contribution_count"] = 0
    dossier_audit["opportunity_policy"] = (
        "MAINTENANCE_ONLY_REQUIRES_SCOUT_SELECTION_FOR_OPPORTUNITY"
    )

    specialist_audits: list[dict[str, Any]] = []
    for scout_id, scout_name in SPECIALISTS.items():
        candidates, audit = _load_specialist(
            root,
            scout_id,
            trade_date,
            slot,
            bse_symbol_map=bse_symbol_map,
            normalization_events=normalization_events,
            identity_merge_events=identity_merge_events,
        )
        specialist_audits.append(audit)
        for candidate in candidates:
            _add_candidate(
                merged,
                candidate,
                scout_id,
                scout_name,
                str(candidate.get("_union_source_type") or "sector_specialist"),
            )

    candidates = list(merged.values())
    for item in candidates:
        item["source_count"] = len(item["sources"])
        item["specialist_source_count"] = sum(
            source in SPECIALISTS for source in item["sources"]
        )
        item["baseline_candidate"] = "baseline" in item["sources"]
    candidates.sort(
        key=lambda item: (
            -item["source_count"],
            -int(item["baseline_candidate"]),
            item["ts_code"],
        )
    )
    union_codes = {item["ts_code"] for item in candidates}
    if not baseline_codes <= union_codes:
        raise MultiScoutMergeError("合并结果删除了现有Scout基线候选")

    unretained_coverage_loss_codes: set[str] = set()
    for audit in specialist_audits:
        affected_codes = set(audit.get("coverage_loss_affected_codes") or [])
        union_retention_gap_codes = sorted(affected_codes - union_codes)
        audit["union_retention_gap_codes"] = union_retention_gap_codes
        audit["union_retention_contract_status"] = (
            "DEGRADED_UNRETAINED_COVERAGE_LOSS"
            if union_retention_gap_codes
            else "PASS"
        )
        unretained_coverage_loss_codes.update(union_retention_gap_codes)

    fresh_specialists = [
        item for item in specialist_audits if item.get("status") == "FRESH"
    ]
    reported_degraded_specialists = [
        item
        for item in fresh_specialists
        if item.get("reported_status") == "DEGRADED"
    ]
    retention_degraded_specialists = [
        item
        for item in fresh_specialists
        if item.get("retention_contract_status")
        not in {"PASS", "NOT_APPLICABLE"}
    ]
    pending_evidence_specialists = [
        item
        for item in fresh_specialists
        if int(item.get("evidence_pending_count") or 0) > 0
    ]
    coverage_degraded = len(fresh_specialists) < len(SPECIALISTS)
    # A maintenance-layer outage remains observable, but does not degrade or
    # block the independent opportunity-discovery union.
    dossier_fact_degraded = dossier_audit.get("status") != "FRESH"
    evidence_degraded = (
        bool(reported_degraded_specialists)
        or bool(retention_degraded_specialists)
        or bool(pending_evidence_specialists)
    )
    result = {
        "schema_version": SCHEMA_VERSION,
        "as_of_bj": run_at.isoformat(timespec="seconds"),
        "trade_date": trade_date.isoformat(),
        "run_slot": slot,
        "policy": "BASELINE_UNION_FIVE_SECTOR_SCOUTS_DOSSIER_MAINTENANCE_ONLY",
        "decision_authority": "CIO_ONLY",
        "baseline": {
            "path": str(baseline_path.relative_to(root)),
            "sha256": hashlib.sha256(baseline_raw).hexdigest(),
            "as_of_bj": baseline_value.get("as_of_bj"),
            "trade_date": baseline_trade_date.isoformat() if baseline_trade_date else None,
            "fresh_for_trade_date": baseline_trade_date == trade_date,
            "candidate_count": len(baseline_candidates),
            "candidates": sorted(baseline_codes),
        },
        "dossier_fact": dossier_audit,
        "symbol_normalization": {
            **bse_mapping_audit,
            "policy": "VERIFIED_STOCK_BASIC_BSE_ALIAS_TO_BJ_FAIL_CLOSED",
            "normalized_record_count": len(normalization_events),
            "normalized_unique_symbol_count": len(
                {item["ts_code"] for item in normalization_events}
            ),
            "events": normalization_events,
            "identity_merge_count": len(identity_merge_events),
            "identity_merges": identity_merge_events,
        },
        "specialists": specialist_audits,
        "candidates": candidates,
        "candidate_union": sorted(union_codes),
        "baseline_preserved": baseline_codes <= union_codes,
        "metrics": {
            "baseline_candidate_count": len(baseline_codes),
            "fresh_specialist_count": len(fresh_specialists),
            "missing_or_invalid_specialist_count": len(SPECIALISTS) - len(fresh_specialists),
            "reported_degraded_specialist_count": len(reported_degraded_specialists),
            "retention_degraded_specialist_count": len(retention_degraded_specialists),
            "pending_evidence_specialist_count": len(pending_evidence_specialists),
            "specialist_raw_candidate_count": sum(
                int(item.get("candidate_count") or 0) for item in fresh_specialists
            ),
            "specialist_evidence_pending_count": sum(
                int(item.get("evidence_pending_count") or 0)
                for item in fresh_specialists
            ),
            "unretained_coverage_loss_count": len(unretained_coverage_loss_codes),
            "unretained_coverage_loss_codes": sorted(
                unretained_coverage_loss_codes
            ),
            "union_candidate_count": len(union_codes),
            "incremental_candidate_count_vs_baseline": len(union_codes - baseline_codes),
            "multi_source_candidate_count": sum(
                item["source_count"] > 1 for item in candidates
            ),
        },
        "coverage_degraded": coverage_degraded,
        "dossier_fact_degraded": dossier_fact_degraded,
        "evidence_degraded": evidence_degraded,
        "degraded": coverage_degraded or evidence_degraded,
    }

    latest_json = root / "state" / "scout_union" / "latest.json"
    latest_md = root / "state" / "discovery_union_queue.md"
    archive_json = (
        root / "research" / "scout_union" / f"{trade_date.isoformat()}_{slot.lower()}.json"
    )
    archive_md = (
        root / "research" / "scout_union" / f"{trade_date.isoformat()}_{slot.lower()}.md"
    )
    json_text = _json_text(result)
    markdown_text = _render_markdown(result)
    _atomic_write(latest_json, json_text)
    _atomic_write(latest_md, markdown_text)
    _atomic_write(archive_json, json_text)
    _atomic_write(archive_md, markdown_text)

    readback, _ = _load_json(latest_json)
    if readback.get("candidate_union") != result["candidate_union"]:
        raise MultiScoutMergeError("latest.json 写后读回不一致")
    if not latest_md.read_text(encoding="utf-8").startswith("UNION_ASOF:"):
        raise MultiScoutMergeError("discovery_union_queue.md 写后读回失败")
    return result


def restore_latest(
    *,
    root: pathlib.Path,
    trade_date: dt.date,
    slot: str,
    expected_overwritten_date: dt.date,
) -> dict[str, Any]:
    """Restore an exact archived union after a proven non-trading overwrite."""
    root = root.resolve()
    if slot not in {MIDDAY_SLOT, POST_CLOSE_SLOT}:
        raise MultiScoutMergeError("恢复时段必须是 MIDDAY 或 POST_CLOSE")
    latest_json = root / "state" / "scout_union" / "latest.json"
    latest_md = root / "state" / "discovery_union_queue.md"
    current, _ = _load_json(latest_json)
    if _as_date(current.get("trade_date")) != expected_overwritten_date:
        raise MultiScoutMergeError(
            "当前latest trade_date与预期污染日期不一致，拒绝覆盖并发新结果"
        )
    archive_stem = f"{trade_date.isoformat()}_{slot.lower()}"
    archive_json = root / "research" / "scout_union" / f"{archive_stem}.json"
    archive_md = root / "research" / "scout_union" / f"{archive_stem}.md"
    archived, archived_raw = _load_json(archive_json)
    markdown_raw = archive_md.read_bytes()
    markdown_text = markdown_raw.decode("utf-8")
    if _as_date(archived.get("trade_date")) != trade_date:
        raise MultiScoutMergeError("归档JSON trade_date与恢复目标不一致")
    if archived.get("run_slot") != slot:
        raise MultiScoutMergeError("归档JSON run_slot与恢复目标不一致")
    if archived.get("baseline_preserved") is not True:
        raise MultiScoutMergeError("拒绝恢复未证明baseline_preserved的归档")
    if not markdown_text.startswith("UNION_ASOF:"):
        raise MultiScoutMergeError("归档Markdown缺少UNION_ASOF头")
    _atomic_write(latest_json, archived_raw.decode("utf-8"))
    _atomic_write(latest_md, markdown_text)
    readback, readback_raw = _load_json(latest_json)
    if readback.get("candidate_union") != archived.get("candidate_union"):
        raise MultiScoutMergeError("恢复后candidate_union读回不一致")
    if hashlib.sha256(readback_raw).hexdigest() != hashlib.sha256(archived_raw).hexdigest():
        raise MultiScoutMergeError("恢复后JSON哈希与归档不一致")
    latest_md_raw = latest_md.read_bytes()
    if hashlib.sha256(latest_md_raw).hexdigest() != hashlib.sha256(markdown_raw).hexdigest():
        raise MultiScoutMergeError("恢复后Markdown哈希与归档不一致")
    return {
        "ok": True,
        "status": "RESTORED_ARCHIVED_UNION_AFTER_NON_TRADING_OVERWRITE",
        "restored_trade_date": trade_date.isoformat(),
        "restored_slot": slot,
        "replaced_trade_date": expected_overwritten_date.isoformat(),
        "json_sha256": hashlib.sha256(archived_raw).hexdigest(),
        "markdown_sha256": hashlib.sha256(markdown_raw).hexdigest(),
        "candidate_count": len(archived.get("candidate_union") or []),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="六Scout候选纯并集合并器")
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("merge")
    command.add_argument("--root", type=pathlib.Path, default=ROOT)
    command.add_argument("--run-at-bj")
    restore = sub.add_parser("restore-latest")
    restore.add_argument("--root", type=pathlib.Path, default=ROOT)
    restore.add_argument("--trade-date", type=dt.date.fromisoformat, required=True)
    restore.add_argument("--slot", choices=[MIDDAY_SLOT, POST_CLOSE_SLOT], required=True)
    restore.add_argument("--expected-overwritten-date", type=dt.date.fromisoformat, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "restore-latest":
            result = restore_latest(
                root=args.root,
                trade_date=args.trade_date,
                slot=args.slot,
                expected_overwritten_date=args.expected_overwritten_date,
            )
            print(_json_text(result))
            return 0
        run_at = _parse_run_at(args.run_at_bj)
        gate = guard_worker(
            "ashare-scout-merge",
            root=args.root.resolve(),
            at_bj=run_at,
        )
        if gate["status"] != STATUS_OPEN:
            print(_json_text({
                "ok": True,
                "worker": "ashare-scout-merge",
                "status": gate["status"],
                "calendar_gate": gate,
                "union_write_suppressed": True,
            }))
            return 0
        result = merge(root=args.root, run_at_bj=run_at)
        print(_json_text(result))
        return 0
    except (MultiScoutMergeError, OSError, ValueError) as exc:
        print(_json_text({"ok": False, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
