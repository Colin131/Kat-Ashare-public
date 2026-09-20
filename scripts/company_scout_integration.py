#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把公司事实变化作为现有 A 股 Scout 的可失败纯增量层。

本脚本不执行 broad-market discovery，也不创建 worker、计划任务或订单。
它只读取已由 Scout 独立落盘并读回的 baseline，机械决定午间/盘后行为，
然后记录 broad、dossier due、fact triggers 的维护审计与10交易日平行验证。
履历到期、重开和机械事实触发不再默认构成投资机会；机会并集由Scout系统独立产生。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import pathlib
import sys
from typing import Any, Sequence


ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import company_dossier as dossier  # noqa: E402
from scripts import company_fact_index as fact_index  # noqa: E402


BJ = dt.timezone(dt.timedelta(hours=8))
ROLLOUT_START = dt.date(2026, 8, 12)
ROLLOUT_TRADE_DAYS = 10
MIDDAY_SLOT = "MIDDAY_NO_FACT_REFRESH"
POST_CLOSE_SLOT = "POST_CLOSE_FACT_REFRESH"
OUTSIDE_SLOT = "OUTSIDE_SCHEDULE_NO_FACT_REFRESH"


class ScoutIntegrationError(RuntimeError):
    pass


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def _path(root: pathlib.Path, value: pathlib.Path) -> pathlib.Path:
    return value if value.is_absolute() else root / value


def _parse_run_at(value: str | None) -> dt.datetime:
    if not value:
        return dt.datetime.now(BJ)
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BJ)
    return parsed.astimezone(BJ)


def classify_run_slot(run_at_bj: dt.datetime) -> str:
    """机械时段：09:00-15:59为午间层；18:00后为盘后层；其余不刷新。"""
    local = run_at_bj.astimezone(BJ)
    minute = local.hour * 60 + local.minute
    if 9 * 60 <= minute < 16 * 60:
        return MIDDAY_SLOT
    if 18 * 60 <= minute < 24 * 60:
        return POST_CLOSE_SLOT
    return OUTSIDE_SLOT


def _load_broad_baseline(
    root: pathlib.Path,
    broad_market_path: pathlib.Path,
) -> tuple[set[str], dict[str, Any], bytes]:
    path = _path(root, broad_market_path)
    raw = path.read_bytes()
    universe_rows = dossier._load_universe(
        root / "state" / "universe" / "ashare_universe.csv"
    )
    universe_by_code: dict[str, list[str]] = {}
    for row in universe_rows:
        code = row["ts_code"].split(".", 1)[0]
        universe_by_code.setdefault(code, []).append(row["ts_code"])
    broad = dossier._load_candidate_file(path, universe_by_code)
    audit = {
        "path": dossier._display_path(path, root),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "candidate_count": len(broad),
        "candidates": sorted(broad),
        "read_back_before_optional_layers": True,
    }
    return broad, audit, raw


def _calendar_snapshot(
    client: Any,
    current_date: dt.date,
) -> dict[str, Any]:
    if not getattr(client, "available", True):
        raise ScoutIntegrationError("TUSHARE_TOKEN 未设置，无法证明交易日")
    end = max(ROLLOUT_START + dt.timedelta(days=60), current_date)
    frame = client.query(
        "trade_cal",
        exchange="SSE",
        start_date=ROLLOUT_START.strftime("%Y%m%d"),
        end_date=end.strftime("%Y%m%d"),
        fields="exchange,cal_date,is_open,pretrade_date",
    )
    rows = fact_index._records(frame)
    open_dates = sorted(
        {
            dt.datetime.strptime(str(row.get("cal_date")), "%Y%m%d").date()
            for row in rows
            if str(row.get("is_open")) in {"1", "1.0", "True", "true"}
        }
    )
    if len(open_dates) < ROLLOUT_TRADE_DAYS:
        raise ScoutIntegrationError(
            f"Tushare trade_cal 从 {ROLLOUT_START} 起仅返回 {len(open_dates)} 个开市日"
        )
    scheduled = open_dates[:ROLLOUT_TRADE_DAYS]
    return {
        "source": "Tushare.trade_cal",
        "query_start": ROLLOUT_START.isoformat(),
        "query_end": end.isoformat(),
        "scheduled_trade_dates": [item.isoformat() for item in scheduled],
        "current_date_is_open": current_date in open_dates and current_date >= ROLLOUT_START,
    }


def _refresh_fact_increment(
    *,
    root: pathlib.Path,
    trade_date: dt.date,
    slot: str,
    current_date_is_open: bool,
    client: Any,
) -> tuple[pathlib.Path | None, dict[str, Any]]:
    if slot == MIDDAY_SLOT:
        return None, {
            "status": "MIDDAY_EMPTY_BY_POLICY",
            "refresh_attempted": False,
            "prior_trigger_reused": False,
            "reason": "午间运行不获取尚未形成的当日daily_basic；事实增量固定为空",
        }
    if slot != POST_CLOSE_SLOT:
        return None, {
            "status": "OUTSIDE_SCHEDULE_EMPTY_BY_POLICY",
            "refresh_attempted": False,
            "prior_trigger_reused": False,
        }
    if not current_date_is_open:
        return None, {
            "status": "NON_TRADING_DAY_EMPTY_BY_POLICY",
            "refresh_attempted": False,
            "prior_trigger_reused": False,
        }

    output_root = root / "research" / "company_fact_index"
    trigger_path = output_root / "latest_triggers.json"
    try:
        refresh = fact_index.refresh_index(
            root=root,
            as_of=trade_date,
            output_root=output_root,
            cache_dir=output_root / "cache",
            cache_policy="incremental",
            client=client,
        )
        if refresh.get("status") not in {"SUCCESS", "PARTIAL_SUCCESS"}:
            return None, {
                "status": "REFRESH_FAILED_EMPTY",
                "refresh_attempted": True,
                "prior_trigger_reused": False,
                "refresh_status": refresh.get("status"),
                "refresh_error_count": len(refresh.get("errors") or []),
            }
        triggers = fact_index.build_triggers(output_root, trade_date, trigger_path)
        if triggers.get("as_of") != trade_date.isoformat():
            raise ScoutIntegrationError("事实触发文件 as_of 与本次交易日不一致")
        return trigger_path, {
            "status": (
                "REFRESHED_TRIGGERS_BUILT" if refresh.get("status") == "SUCCESS"
                else "PARTIAL_REFRESH_TRIGGERS_BUILT"
            ),
            "refresh_attempted": True,
            "prior_trigger_reused": False,
            "refresh_status": refresh.get("status"),
            "refresh_error_count": len(refresh.get("errors") or []),
            "refresh_index_path": refresh.get("index_path"),
            "trigger_as_of": triggers.get("as_of"),
            "trigger_count": triggers.get("candidate_count"),
            "trigger_policy": triggers.get("trigger_policy"),
        }
    except Exception as exc:  # optional additive layer must never block broad baseline
        return None, {
            "status": "REFRESH_EXCEPTION_EMPTY",
            "refresh_attempted": True,
            "prior_trigger_reused": False,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _rollout_phase(
    trade_date: dt.date,
    calendar: dict[str, Any] | None,
) -> tuple[int | None, str]:
    if calendar is None:
        return None, "CALENDAR_UNAVAILABLE_NOT_COUNTED"
    scheduled = calendar["scheduled_trade_dates"]
    text = trade_date.isoformat()
    if text in scheduled:
        day = scheduled.index(text) + 1
        return day, f"PARALLEL_VALIDATION_{day}_OF_{ROLLOUT_TRADE_DAYS}"
    if trade_date < ROLLOUT_START:
        return None, "PENDING_START_2026_08_12"
    if text > scheduled[-1]:
        return None, "POST_PARALLEL_VALIDATION_UNION_DEFAULT"
    return None, "NON_TRADING_DAY_NOT_COUNTED"


def _observation(
    run_at_bj: dt.datetime,
    slot: str,
    baseline_audit: dict[str, Any],
    fact_audit: dict[str, Any],
    recall: dict[str, Any],
) -> dict[str, Any]:
    return {
        "run_at_bj": run_at_bj.isoformat(timespec="seconds"),
        "slot": slot,
        "baseline": baseline_audit,
        "fact_increment": fact_audit,
        "broad_market": recall["broad_market"],
        "dossier_due": recall["dossier_due"],
        "fact_index_triggers": recall["fact_index_triggers"],
        "scout_only": recall["scout_only"],
        "fact_only": recall["fact_only"],
        "common": recall["common"],
        "final_union": recall["final_union"],
        "broad_market_baseline_preserved": recall["broad_market_baseline_preserved"],
    }


def _update_rollout(
    *,
    root: pathlib.Path,
    trade_date: dt.date,
    validation_day: int | None,
    phase: str,
    calendar: dict[str, Any] | None,
    slot: str,
    observation: dict[str, Any],
    run_at_bj: dt.datetime,
) -> dict[str, Any] | None:
    if calendar is None or validation_day is None:
        return None
    log_path = root / "research" / "company_fact_index" / "scout_parallel_validation.jsonl"
    existing = (
        dossier._parse_jsonl_text(log_path.read_text(encoding="utf-8"))
        if log_path.exists() else []
    )
    by_date = {
        str(row.get("trade_date")): row
        for row in existing
        if isinstance(row, dict) and row.get("trade_date")
    }
    key = trade_date.isoformat()
    row = dict(by_date.get(key) or {})
    observations = dict(row.get("observations") or {})
    observations[slot] = observation
    row.update(
        {
            "schema_version": 1,
            "trade_date": key,
            "validation_day": validation_day,
            "phase": phase,
            "calendar_source": "Tushare.trade_cal",
            "observations": observations,
            "latest_slot": slot,
            "latest_scout_only": observation["scout_only"],
            "latest_fact_only": observation["fact_only"],
            "latest_common": observation["common"],
            "latest_final_union": observation["final_union"],
            "broad_market_baseline_preserved": observation["broad_market_baseline_preserved"],
        }
    )
    by_date[key] = row
    rows = [by_date[item] for item in sorted(by_date)]
    dossier._atomic_write_text(
        log_path, dossier._jsonl_text(rows), root, dossier._parse_jsonl_text
    )

    scheduled = list(calendar["scheduled_trade_dates"])
    observed = [item for item in scheduled if item in by_date]
    missing_to_date = [
        item for item in scheduled
        if item <= trade_date.isoformat() and item not in by_date
    ]
    state = {
        "schema_version": 1,
        "rollout": "COMPANY_FACT_INDEX_SCOUT_ADDITIVE_UNION",
        "start_date": ROLLOUT_START.isoformat(),
        "target_trade_days": ROLLOUT_TRADE_DAYS,
        "calendar_source": "Tushare.trade_cal",
        "scheduled_trade_dates": scheduled,
        "observed_trade_dates": observed,
        "observed_trade_day_count": len(observed),
        "missing_trade_dates_to_date": missing_to_date,
        "same_trade_date_runs_count_once": True,
        "status": "COMPLETE_10_OF_10" if len(observed) == ROLLOUT_TRADE_DAYS else "IN_PROGRESS",
        "last_trade_date": trade_date.isoformat(),
        "last_validation_day": validation_day,
        "last_phase": phase,
        "updated_at_bj": run_at_bj.isoformat(timespec="seconds"),
    }
    state_path = root / "state" / "company_fact_index_scout_rollout.json"
    dossier._atomic_write_text(state_path, _json_text(state), root, json.loads)
    return state


def validate_rollout(root: pathlib.Path = ROOT) -> list[str]:
    root = dossier._assert_allowed_root(root)
    state_path = root / "state" / "company_fact_index_scout_rollout.json"
    log_path = root / "research" / "company_fact_index" / "scout_parallel_validation.jsonl"
    if not state_path.exists() and not log_path.exists():
        return []
    errors: list[str] = []
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        rows = dossier._parse_jsonl_text(log_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, dossier.DossierError) as exc:
        return [str(exc)]
    scheduled = list(state.get("scheduled_trade_dates") or [])
    if len(scheduled) != ROLLOUT_TRADE_DAYS or scheduled != sorted(set(scheduled)):
        errors.append("rollout state 必须含10个唯一升序Tushare交易日")
    dates = [str(row.get("trade_date") or "") for row in rows]
    if dates != sorted(set(dates)):
        errors.append("scout_parallel_validation trade_date 必须唯一升序")
    for line_number, row in enumerate(rows, start=1):
        source = f"scout_parallel_validation.jsonl:{line_number}"
        trade_date = str(row.get("trade_date") or "")
        if trade_date not in scheduled:
            errors.append(f"{source}: 不在10日Tushare rollout日历")
            continue
        expected_day = scheduled.index(trade_date) + 1
        if row.get("validation_day") != expected_day:
            errors.append(f"{source}: validation_day 与Tushare日历不一致")
        observations = row.get("observations") or {}
        if not isinstance(observations, dict) or not observations:
            errors.append(f"{source}: 缺少时段 observations")
            continue
        for slot, item in observations.items():
            broad = set((item or {}).get("broad_market") or [])
            final_union = set((item or {}).get("final_union") or [])
            if not broad <= final_union:
                errors.append(f"{source}.{slot}: broad baseline 被删减")
    observed = [item for item in scheduled if item in set(dates)]
    if state.get("observed_trade_dates") != observed:
        errors.append("rollout state observed_trade_dates 与日志不一致")
    if state.get("observed_trade_day_count") != len(observed):
        errors.append("rollout state observed_trade_day_count 与日志不一致")
    return errors


def run_integration(
    *,
    root: pathlib.Path = ROOT,
    broad_market_path: pathlib.Path = pathlib.Path("state/discovery_candidates.json"),
    run_at_bj: dt.datetime | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    root = dossier._assert_allowed_root(root)
    run_at = (run_at_bj or dt.datetime.now(BJ)).astimezone(BJ)
    trade_date = run_at.date()
    slot = classify_run_slot(run_at)

    # This is deliberately the first data read: optional layers cannot alter it.
    broad, baseline_audit, baseline_bytes = _load_broad_baseline(root, broad_market_path)
    broad_path = _path(root, broad_market_path)

    if client is None:
        try:
            from scripts.data.ashare_router import TushareClient
        except ModuleNotFoundError:
            from data.ashare_router import TushareClient
        client = TushareClient()

    calendar: dict[str, Any] | None = None
    calendar_error: str | None = None
    try:
        calendar = _calendar_snapshot(client, trade_date)
    except Exception as exc:
        calendar_error = f"{type(exc).__name__}: {exc}"
    current_date_is_open = bool(calendar and calendar["current_date_is_open"])
    trigger_path, fact_audit = _refresh_fact_increment(
        root=root,
        trade_date=trade_date,
        slot=slot,
        current_date_is_open=current_date_is_open,
        client=client,
    )
    if calendar_error and slot == POST_CLOSE_SLOT:
        fact_audit = {
            "status": "CALENDAR_UNAVAILABLE_EMPTY_BY_POLICY",
            "refresh_attempted": False,
            "prior_trigger_reused": False,
            "error": calendar_error,
        }
        trigger_path = None

    recall = dossier.recall_candidates(
        trade_date,
        broad_path,
        root,
        fact_trigger_path=trigger_path,
        broad_market_baseline=broad,
        write_record=False,
    )
    recall["role"] = "COMPANY_DOSSIER_MAINTENANCE_ONLY"
    recall["opportunity_contribution"] = []
    recall["opportunity_contribution_count"] = 0
    recall["opportunity_policy"] = (
        "REQUIRES_INDEPENDENT_SCOUT_SELECTION_BEFORE_CIO_FUNNEL"
    )
    if not recall["fact_index_errors"]:
        recall["fact_index_status"] = fact_audit["status"]
    validation_day, phase = _rollout_phase(trade_date, calendar)
    recall["validation_day"] = validation_day
    recall["phase"] = phase
    recall["run_at_bj"] = run_at.isoformat(timespec="seconds")
    recall["run_slot"] = slot
    recall["tushare_trade_calendar"] = calendar
    recall["calendar_error"] = calendar_error
    recall["fact_increment"] = fact_audit
    recall["broad_market_readback"] = baseline_audit
    recall["broad_market_file_unchanged"] = broad_path.read_bytes() == baseline_bytes
    if not recall["broad_market_baseline_preserved"]:
        raise ScoutIntegrationError("final_union 未保留完整 broad baseline")

    latest_recall = root / "research" / "company_dossiers" / "latest_recall.json"
    dossier._atomic_write_text(latest_recall, _json_text(recall), root, json.loads)
    observation = _observation(run_at, slot, baseline_audit, fact_audit, recall)
    rollout_state = _update_rollout(
        root=root,
        trade_date=trade_date,
        validation_day=validation_day,
        phase=phase,
        calendar=calendar,
        slot=slot,
        observation=observation,
        run_at_bj=run_at,
    )
    optional_errors = list(recall["dossier_reopen_errors"]) + list(recall["fact_index_errors"])
    if calendar_error:
        optional_errors.append(calendar_error)
    if fact_audit.get("error"):
        optional_errors.append(str(fact_audit["error"]))
    if fact_audit.get("status") == "REFRESH_FAILED_EMPTY":
        optional_errors.append(
            f"fact refresh status={fact_audit.get('refresh_status')}"
        )
    if int(fact_audit.get("refresh_error_count") or 0) > 0:
        optional_errors.append(
            f"fact refresh errors={fact_audit.get('refresh_error_count')}"
        )
    result = {
        "schema_version": 1,
        "status": "DEGRADED_OPTIONAL_LAYERS" if optional_errors else "SUCCESS",
        "run_at_bj": run_at.isoformat(timespec="seconds"),
        "trade_date": trade_date.isoformat(),
        "run_slot": slot,
        "calendar": calendar,
        "calendar_error": calendar_error,
        "baseline": baseline_audit,
        "baseline_file_unchanged": recall["broad_market_file_unchanged"],
        "fact_increment": fact_audit,
        "recall": recall,
        "rollout_state": rollout_state,
        "optional_errors": optional_errors,
    }
    last_run = root / "research" / "company_fact_index" / "scout_integration_last_run.json"
    dossier._atomic_write_text(last_run, _json_text(result), root, json.loads)
    validation_errors = validate_rollout(root)
    if validation_errors:
        raise ScoutIntegrationError("rollout 写后校验失败：" + " | ".join(validation_errors[:5]))
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="公司事实索引到现有Scout的纯增量并集")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--root", type=pathlib.Path, default=ROOT)
    run.add_argument(
        "--broad-market", type=pathlib.Path,
        default=pathlib.Path("state/discovery_candidates.json"),
    )
    run.add_argument("--run-at-bj", help="测试/审计覆盖；默认取当前北京时间")
    validate = sub.add_parser("validate")
    validate.add_argument("--root", type=pathlib.Path, default=ROOT)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "validate":
            errors = validate_rollout(args.root)
            print(json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False, indent=2))
            return int(bool(errors))
        result = run_integration(
            root=args.root,
            broad_market_path=args.broad_market,
            run_at_bj=_parse_run_at(args.run_at_bj),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ScoutIntegrationError, dossier.DossierError, OSError, UnicodeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
