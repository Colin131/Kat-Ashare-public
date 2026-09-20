#!/usr/bin/env python3
"""Create an empty local desk without importing anyone else's account facts.

This is intentionally non-destructive: existing files are never overwritten.
An unfunded desk can boot and research, but cannot pass order risk checks.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
BJ = timezone(timedelta(hours=8))


def write_new(relative: str, value: object) -> bool:
    target = ROOT / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return False
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        if isinstance(value, str):
            stream.write(value)
        else:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
    return True


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    now = datetime.now(BJ).isoformat(timespec="seconds")
    initial = {
        "state/account.json": {
            "as_of": now,
            "phase": "UNFUNDED_BOOTSTRAP",
            "currency": "CNY",
            "initial_capital_cny": 0,
            "principal_cny": 0,
            "available_capital": 0,
            "deployed": 0,
            "equity_cny": 0,
            "hwm_cny": 0,
            "hard_floor_cny": 0,
            "soft_floor_cny": 0,
            "dd_brake": 0.5,
            "cppi_multiplier": 3,
            "phase1_gross_cap": None,
            "execution_permissions": {
                "verified_at_bj": None,
                "source": "UNCONFIRMED_NEW_ACCOUNT",
                "ashare_boards": {
                    "main_board": False,
                    "star_market": False,
                    "chi_next": False,
                    "beijing_stock_exchange": False,
                },
                "products": {"convertible_bonds": False},
            },
            "account_truth_mode": "COLIN_CONFIRMED_INTERNAL_LEDGER",
            "internal_ledger": {"ordinary_orders": {"status": "UNKNOWN", "count": None}},
            "note": "空白初始化账户；投资人未确认本金、持仓和交易权限，禁止形成可执行订单。",
        },
        "state/positions.json": {
            "as_of": now,
            "phase": "UNFUNDED_BOOTSTRAP",
            "positions": [],
            "portfolio_caps": [],
            "account_truth_mode": "COLIN_CONFIRMED_INTERNAL_LEDGER",
            "note": "空白初始化持仓；不是券商核验结果。",
        },
        "state/account_truth_policy.json": {
            "schema_version": 1,
            "mode": "COLIN_CONFIRMED_INTERNAL_LEDGER",
            "qmt_required": False,
            "qmt_sync_enabled": False,
            "effective_at_bj": now,
            "confirmed_by": "EMPTY_PUBLIC_BOOTSTRAP_ONLY",
            "decision_ref": "scripts/bootstrap_public.py",
            "baseline_ref": "state/internal_ledger_baseline.json",
            "fill_source": "COLIN_CONFIRMED",
            "reported_fill_price_basis": "ALL_IN_NET_CASH_PER_UNIT",
            "direct_trading_enabled": False,
        },
        "state/internal_ledger_baseline.json": {
            "schema_version": 1,
            "policy_ref": "state/account_truth_policy.json",
            "captured_at_bj": now,
            "as_of_bj": now,
            "account": {"available_capital": 0, "equity_cny": 0},
            "positions": [],
            "ordinary_orders": {"status": "UNKNOWN", "count": None},
            "baseline_source_ref": "EMPTY_PUBLIC_BOOTSTRAP",
            "positions_source_ref": "EMPTY_PUBLIC_BOOTSTRAP",
            "decision_ref": None,
            "reconciliation": {"status": "UNCONFIRMED"},
        },
        "state/INBOX.md": "# INBOX\n\n暂无事项。\n",
        "state/STATE.md": "# CIO 状态\n\n公开版空白初始化；尚无账户确认、市场报告或研究决定。\n",
        "state/discovery_union_queue.md": "# 机会队列\n\n尚未运行 Scout。\n",
        "state/board.json": {
            "as_of": now,
            "agent_findings": [],
            "decision_log": [],
            "research_pipeline": [],
            "armed": [],
        },
        "state/cio_tasks.json": {"as_of": now, "tasks": []},
        "state/calendar.json": {"as_of": now, "events": []},
        "state/calibration.json": {"as_of": now, "predictions": []},
        "state/news_watchlist.json": {"as_of": now, "schema_version": 1, "watchlist": []},
        "journal/INDEX.md": "# 决策索引\n\n暂无决策。\n",
        "ledger/fills.csv": "ts,symbol,side,shares,price,ccy,venue,order_ref,notes,fill_id,event_type,reported_at_bj,name,instrument_type,settlement_cycle,sellable_on,source,source_ref,fee_status,fee_cny,correction_of,event_schema_version\n",
        "ledger/position_transfers.csv": "ts,symbol,shares,fair_value_price,cost_basis_cny,ccy,source,decision_ref,notes\n",
        "research/artifacts/2026-08-28_decision_event_lifecycle_audit/decision_events.json": {
            "schema": "kat_ashare.decision_event_registry.v1",
            "event_schema_ref": "schemas/decision_event.schema.json",
            "as_of_bj": now,
            "purpose": "空白初始化决策事件登记；无实际投资决定。",
            "events": [],
        },
    }
    created = [relative for relative, value in initial.items() if write_new(relative, value)]
    print(f"BOOTSTRAP_PUBLIC created={len(created)} skipped_existing={len(initial)-len(created)}")
    print("账户未确认且资金为零；研究可启动，交易风险闸门应保持关闭。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
