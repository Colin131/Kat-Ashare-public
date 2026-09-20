"""Fail-closed sync from an accepted full-QMT snapshot to canonical broker facts.

The synchronizer changes broker observations only. QMT position-detail
``last_price`` is not proven to be a live market observation, so this module
must preserve market-reference fields maintained by the independent mark/close
workflow. It never changes trade history, capital flows, HWM, position cost
basis, thesis, protection, targets, probabilities, or execution authority.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from .account_truth import internal_ledger_enabled, policy_for_state_dir
    from .qmt_builtin_snapshot_accept import (
        asset_reconciliation_facts,
        validate_snapshot,
    )
except ImportError:  # Direct script execution from repository root.
    from account_truth import internal_ledger_enabled, policy_for_state_dir
    from qmt_builtin_snapshot_accept import (
        asset_reconciliation_facts,
        validate_snapshot,
    )


ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_EXPORTER_VERSIONS = {
    "2026-08-25.5",
    "2026-08-26.6",
    "2026-08-28.7",
}
EXPECTED_SOURCE = "full QMT built-in query-only API"
SNAPSHOT_REF_DEFAULT = "state/qmt_builtin_readonly_latest.json"
VALUATION_TIMING_RESIDUAL_STATUS = (
    "QMT_ACCOUNT_SUMMARY_VS_POSITION_DETAIL_PRICE_TIMING_RESIDUAL"
)
UNCLASSIFIED_ASSET_STATUS = "SUPERSEDED_NOT_AN_ASSET"


def _read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{label} must be finite and nonnegative")
    return result


def _signed_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    return result


def _timestamp(value: Any) -> datetime:
    parsed = datetime.fromisoformat(str(value or ""))
    if parsed.tzinfo is None:
        raise ValueError("queried_at_bj must include timezone")
    return parsed


def _expected_mask(account: dict[str, Any]) -> str:
    execution = account.get("execution") or {}
    mask = str(execution.get("sole_real_qmt_account_masked") or "").strip()
    if not mask or "*" not in mask:
        raise ValueError("canonical account has no valid masked QMT account id")
    return mask


def _position_map(rows: list[dict[str, Any]], *, source: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"{source}[{index}] must be an object")
        code = str(row.get("stock_code") or row.get("symbol") or "").strip().upper()
        volume = _number(row.get("volume") if source == "snapshot" else row.get("shares"), f"{source}.{code}.volume")
        if volume == 0:
            continue
        if not code or "." not in code:
            raise ValueError(f"{source}[{index}] has invalid code")
        if code in result:
            raise ValueError(f"duplicate nonzero position {code}")
        result[code] = row
    return result


def validate_for_canonical_sync(
    snapshot: dict[str, Any],
    account: dict[str, Any],
    positions: dict[str, Any],
    *,
    now: datetime | None = None,
    max_age_seconds: int = 300,
) -> dict[str, Any]:
    current = now or datetime.now().astimezone()
    validate_snapshot(snapshot, now=current, max_age_seconds=max_age_seconds)
    if snapshot.get("exporter_version") not in SUPPORTED_EXPORTER_VERSIONS:
        raise ValueError("unsupported full-QMT exporter version")
    if (snapshot.get("acceptance") or {}).get("status") != "ACCEPTED":
        raise ValueError("snapshot was not accepted by repository validator")
    if snapshot.get("source") != EXPECTED_SOURCE:
        raise ValueError("unexpected broker fact source")
    if snapshot.get("account_id_masked") != _expected_mask(account):
        raise ValueError("full-QMT account mask does not match canonical account")

    queried_at = _timestamp(snapshot.get("queried_at_bj"))
    age = current.astimezone(timezone.utc) - queried_at.astimezone(timezone.utc)
    if age < timedelta(seconds=-30) or age > timedelta(seconds=max_age_seconds):
        raise ValueError("full-QMT snapshot is outside the allowed freshness window")

    asset = snapshot.get("asset") or {}
    login_status = str(asset.get("status") or "").strip()
    if "登录成功" not in login_status:
        raise ValueError("full-QMT account is not logged in")
    cash = _number(asset.get("cash"), "asset.cash")
    frozen_cash = _number(asset.get("frozen_cash"), "asset.frozen_cash")
    raw_account_market_value = _number(
        asset.get("market_value"), "asset.market_value"
    )
    asset_facts = asset_reconciliation_facts(snapshot)
    account_market_value = _number(
        asset_facts.get("market_value"), "asset_reconciliation.market_value"
    )
    equity = _number(asset_facts.get("equity"), "asset_reconciliation.equity")
    reported_total_asset = _number(
        asset_facts.get("reported_total_asset"),
        "asset_reconciliation.reported_total_asset",
    )

    snapshot_rows = snapshot.get("positions")
    canonical_rows = positions.get("positions")
    if not isinstance(snapshot_rows, list) or not isinstance(canonical_rows, list):
        raise ValueError("snapshot and canonical positions must be arrays")
    broker = _position_map(snapshot_rows, source="snapshot")
    canonical = _position_map(canonical_rows, source="canonical")
    if set(broker) != set(canonical):
        unknown = sorted(set(broker) - set(canonical))
        missing = sorted(set(canonical) - set(broker))
        raise ValueError(f"position set mismatch; unknown={unknown}; missing={missing}")
    post_fill = asset_facts.get("intraday_post_fill_reconciliation") or {}
    post_fill_quantity_changes = post_fill.get("quantity_changes") or {}
    if not isinstance(post_fill_quantity_changes, dict):
        raise ValueError("post-fill quantity-change contract must be an object")
    position_quantity_updates: dict[str, float] = {}
    for code in sorted(canonical):
        broker_volume = _number(broker[code].get("volume"), f"snapshot.{code}.volume")
        canonical_volume = _number(canonical[code].get("shares"), f"canonical.{code}.shares")
        if broker_volume != canonical_volume:
            contract = post_fill_quantity_changes.get(code)
            if not isinstance(contract, dict):
                raise ValueError(
                    f"position quantity mismatch for {code}: broker={broker_volume:g} canonical={canonical_volume:g}"
                )
            previous_volume = _number(
                contract.get("previous_volume"),
                f"post_fill.{code}.previous_volume",
            )
            current_volume = _number(
                contract.get("current_volume"),
                f"post_fill.{code}.current_volume",
            )
            filled_buy_volume = _number(
                contract.get("filled_buy_volume"),
                f"post_fill.{code}.filled_buy_volume",
            )
            if (
                canonical_volume != previous_volume
                or broker_volume != current_volume
                or current_volume - previous_volume != filled_buy_volume
                or filled_buy_volume <= 0.0
            ):
                raise ValueError(
                    f"position quantity mismatch for {code} is not the proven post-fill transition"
                )
            position_quantity_updates[code] = broker_volume

    position_sum = sum(
        _number(row.get("market_value"), f"snapshot.{code}.market_value")
        for code, row in broker.items()
    )
    reconciliation = snapshot.get("account_reconciliation") or {}
    reported_position_sum = _number(
        reconciliation.get("position_market_value_sum"),
        "account_reconciliation.position_market_value_sum",
    )
    legacy_reconciliation_gap = _signed_number(
        reconciliation.get("unclassified_invested_asset"),
        "account_reconciliation.unclassified_invested_asset",
    )
    if abs(position_sum - reported_position_sum) > 0.01:
        raise ValueError("position market-value sum does not match snapshot reconciliation")
    if abs(raw_account_market_value - position_sum - legacy_reconciliation_gap) > 0.01:
        raise ValueError("legacy account-position market-value gap reconciliation failed")
    legacy_asset_delta = float(
        reconciliation.get("cash_plus_market_value_minus_total_asset", math.inf)
    )
    expected_legacy_delta = cash + raw_account_market_value - reported_total_asset
    if not math.isfinite(legacy_asset_delta) or abs(
        legacy_asset_delta - expected_legacy_delta
    ) > 0.01:
        raise ValueError("snapshot asset reconciliation delta is inconsistent")

    orders = snapshot.get("orders")
    trades = snapshot.get("trades")
    history = snapshot.get("history_query") or {}
    if not isinstance(orders, list) or not isinstance(trades, list):
        raise ValueError("current client orders/trades must be arrays")
    return {
        "queried_at": queried_at,
        "cash": cash,
        "frozen_cash": frozen_cash,
        "account_market_value": account_market_value,
        "raw_snapshot_account_market_value": raw_account_market_value,
        "position_market_value_sum": position_sum,
        # Exporter v5 named the algebraic account-versus-position valuation gap
        # "unclassified_invested_asset".  The snapshot contains no independent
        # evidence that the gap is an asset.  Preserve the legacy input for
        # audit, but classify it canonically as a valuation-timing residual.
        "legacy_snapshot_account_position_gap": legacy_reconciliation_gap,
        "account_position_valuation_timing_residual": round(
            account_market_value - position_sum, 2
        ),
        "account_position_valuation_timing_residual_status": VALUATION_TIMING_RESIDUAL_STATUS,
        "unclassified_invested_asset": 0.0,
        "unclassified_invested_asset_status": UNCLASSIFIED_ASSET_STATUS,
        "equity": equity,
        "component_marked_equity": float(asset_facts["component_marked_equity"]),
        "reported_total_asset": reported_total_asset,
        "reported_total_asset_residual": float(
            asset_facts["reported_total_asset_residual"]
        ),
        "asset_identity_status": str(asset_facts["status"]),
        "post_fill_reconciliation": copy.deepcopy(post_fill) if post_fill else None,
        "broker_positions": broker,
        "position_quantity_updates": position_quantity_updates,
        "current_client_orders": len(orders),
        "current_client_trades": len(trades),
        "history_status": str(history.get("status") or "UNAVAILABLE"),
    }


def _as_bj_text(value: datetime) -> str:
    bj = value.astimezone(timezone(timedelta(hours=8)))
    return bj.strftime("%Y-%m-%d %H:%M:%S BJ")


def build_updates(
    snapshot: dict[str, Any],
    account: dict[str, Any],
    positions: dict[str, Any],
    facts: dict[str, Any],
    *,
    snapshot_ref: str = SNAPSHOT_REF_DEFAULT,
) -> tuple[dict[str, Any], dict[str, Any]]:
    updated_account = copy.deepcopy(account)
    updated_positions = copy.deepcopy(positions)
    as_of = _as_bj_text(facts["queried_at"])
    exporter_version = str(snapshot.get("exporter_version") or "UNKNOWN")
    source_label = f"完整 QMT 客户端内置只读 exporter {exporter_version}"
    updated_account["as_of"] = f"{as_of} full QMT built-in read-only canonical sync"
    updated_account["phase"] = (
        f"{len(facts['broker_positions'])} nonzero canonical positions; "
        f"full QMT current-client ordinary orders {facts['current_client_orders']}; "
        "repository direct trading disabled"
    )
    updated_account["available_capital"] = facts["cash"]
    updated_account["deployed"] = facts["account_market_value"]
    updated_account["equity_cny"] = facts["equity"]
    updated_account["asset_totals_as_of_bj"] = as_of
    updated_account["asset_totals_status"] = "VERIFIED_FULL_QMT_BUILTIN_READONLY_V5"
    updated_account["broker_position_truth_as_of_bj"] = (
        f"{as_of}; {source_label}; {len(facts['broker_positions'])} nonzero positions"
    )
    updated_account["accounting_adjustment_cny"] = facts["frozen_cash"]
    venues = updated_account.setdefault("venues", {})
    venues["cash_cny"] = facts["cash"]
    venues["broker_account_market_value_cny"] = facts["account_market_value"]
    venues["qmt_raw_account_market_value_cny"] = facts[
        "raw_snapshot_account_market_value"
    ]

    execution = updated_account.setdefault("execution", {})
    execution["qmt"] = (
        "Full QMT built-in read-only bridge is the active broker-fact source; "
        "repository automatic order placement remains disabled"
    )
    execution["read_only_query_status"] = (
        f"{as_of}; exporter {exporter_version} accepted; current-client ordinary orders "
        f"{facts['current_client_orders']}; current-client trade cache "
        f"{facts['current_client_trades']}; history {facts['history_status']}; no trading API used"
    )

    snapshot_fact = {
        "queried_at_bj": as_of,
        "source": EXPECTED_SOURCE,
        "exporter_version": snapshot.get("exporter_version"),
        "snapshot_ref": snapshot_ref,
        "account_id_masked": snapshot.get("account_id_masked"),
        "login_status": str((snapshot.get("asset") or {}).get("status") or ""),
        "cash_cny": facts["cash"],
        "frozen_cash_cny": facts["frozen_cash"],
        "account_market_value_cny": facts["account_market_value"],
        "raw_snapshot_account_market_value_cny": facts[
            "raw_snapshot_account_market_value"
        ],
        "position_market_value_sum_cny": facts["position_market_value_sum"],
        "unclassified_invested_asset_cny": facts["unclassified_invested_asset"],
        "unclassified_invested_asset_status": facts["unclassified_invested_asset_status"],
        "account_position_valuation_timing_residual_cny": facts[
            "account_position_valuation_timing_residual"
        ],
        "account_position_valuation_timing_residual_status": facts[
            "account_position_valuation_timing_residual_status"
        ],
        "legacy_snapshot_account_position_gap_cny": facts[
            "legacy_snapshot_account_position_gap"
        ],
        "equity_cny": facts["equity"],
        "component_marked_equity_cny": facts["component_marked_equity"],
        "reported_total_asset_cny": facts["reported_total_asset"],
        "reported_total_asset_residual_cny": facts[
            "reported_total_asset_residual"
        ],
        "asset_identity_status": facts["asset_identity_status"],
        "post_fill_reconciliation": copy.deepcopy(
            facts.get("post_fill_reconciliation")
        ),
        "nonzero_positions": len(facts["broker_positions"]),
        "current_client_ordinary_orders": facts["current_client_orders"],
        "current_client_trade_cache": facts["current_client_trades"],
        "current_orders_scope": "FULL_QMT_CURRENT_CLIENT_VISIBLE_CACHE_ONLY",
        "history_status": facts["history_status"],
        "historical_broker_records_authority": "broker statement, broker-side confirmation, or Colin authoritative report",
        "cloud_conditional_orders_visibility": "UNAVAILABLE",
        "direct_order_api_used_by_kat": False,
    }
    updated_account["broker_fact_source"] = copy.deepcopy(snapshot_fact)
    updated_account["note"] = (
        f"{as_of}完整QMT内置只读{exporter_version}确认：现金{facts['cash']:.2f}元、券商账户市值"
        f"{facts['account_market_value']:.2f}元、受控权益{facts['equity']:.2f}元、"
        f"缓存明细盯市权益{facts['component_marked_equity']:.2f}元、"
        f"QMT原始总资产{facts['reported_total_asset']:.2f}元（与缓存明细盯市权益差额"
        f"{facts['reported_total_asset_residual']:.2f}元，状态{facts['asset_identity_status']}）、"
        f"{len(facts['broker_positions'])}个非零持仓、当前客户端可见普通委托"
        f"{facts['current_client_orders']}。持仓逐项市值合计{facts['position_market_value_sum']:.2f}元，"
        f"与账户层市值的{facts['account_position_valuation_timing_residual']:.2f}元差额记录为"
        "估值时点残差，不是未分类资产或盈亏；历史成交和云条件单不可见。"
    )

    operational = updated_account.setdefault("operational_state", {})
    operational["as_of"] = as_of
    operational["positions"] = len(facts["broker_positions"])
    operational["broker_orders"] = facts["current_client_orders"]
    operational["broker_orders_scope"] = "FULL_QMT_CURRENT_CLIENT_VISIBLE_ORDINARY_ORDERS_ONLY"
    operational["broker_orders_status"] = (
        f"{as_of}完整QMT当前客户端可见普通委托{facts['current_client_orders']}；"
        "不代表全券商历史或云条件单库存；未调用交易API。"
    )
    operational["broker_trade_cache_count"] = facts["current_client_trades"]
    operational["broker_trade_cache_scope"] = "FULL_QMT_CURRENT_CLIENT_VISIBLE_CACHE_ONLY"
    operational["broker_history_status"] = facts["history_status"]
    operational["cloud_conditional_orders_visibility"] = "UNAVAILABLE_USE_BROKER_OR_COLIN_AUTHORITY"
    operational["latest_broker_fact_time_bj"] = as_of
    operational["latest_broker_position_market_value_sum_cny"] = facts["position_market_value_sum"]
    operational["latest_broker_account_market_value_cny"] = facts["account_market_value"]
    operational["latest_qmt_raw_account_market_value_cny"] = facts[
        "raw_snapshot_account_market_value"
    ]
    operational["latest_broker_mark_to_market_equity_cny"] = facts["equity"]
    operational["qmt_component_marked_equity_cny"] = facts[
        "component_marked_equity"
    ]
    operational["qmt_reported_total_asset_cny"] = facts["reported_total_asset"]
    operational["qmt_reported_total_asset_residual_cny"] = facts[
        "reported_total_asset_residual"
    ]
    operational["qmt_asset_identity_status"] = facts["asset_identity_status"]
    operational["unclassified_invested_asset_cny"] = facts["unclassified_invested_asset"]
    operational["unclassified_invested_asset_status"] = facts[
        "unclassified_invested_asset_status"
    ]
    operational["account_position_valuation_timing_residual_cny"] = facts[
        "account_position_valuation_timing_residual"
    ]
    operational["account_position_valuation_timing_residual_status"] = facts[
        "account_position_valuation_timing_residual_status"
    ]
    operational["account_position_valuation_timing_residual_note"] = (
        "账户层与逐仓明细使用不同价格时点；残差不是资产或盈亏。"
    )
    operational["qmt_builtin_readonly_snapshot"] = copy.deepcopy(snapshot_fact)
    operational["consolidated_available_capital_cny"] = facts["cash"]
    operational["consolidated_equity_cny"] = facts["equity"]

    broker_rows = facts["broker_positions"]
    for row in updated_positions["positions"]:
        code = str(row.get("symbol") or "").strip().upper()
        broker = broker_rows[code]
        if code in facts.get("position_quantity_updates", {}):
            broker_volume = _number(broker.get("volume"), f"{code}.volume")
            row["shares"] = int(broker_volume) if broker_volume.is_integer() else broker_volume
        row["sellable_shares_today"] = int(_number(broker.get("can_use_volume"), f"{code}.can_use_volume"))
        row["broker_can_use_shares"] = row["sellable_shares_today"]
        row["broker_frozen_shares"] = int(_number(broker.get("frozen_volume"), f"{code}.frozen_volume"))
        row["broker_on_road_shares"] = int(_number(broker.get("on_road_volume"), f"{code}.on_road_volume"))
        row["broker_open_price"] = _number(broker.get("open_price"), f"{code}.open_price")
        row["broker_last_price"] = _number(broker.get("last_price"), f"{code}.last_price")
        row["broker_market_value_cny"] = _number(broker.get("market_value"), f"{code}.market_value")
        row["broker_position_profit_cny"] = float(broker.get("position_profit") or 0.0)
        row["broker_fact_source"] = EXPECTED_SOURCE
        row["broker_fact_as_of_bj"] = as_of
        row["broker_fact_snapshot_ref"] = snapshot_ref

    updated_positions["as_of"] = f"{as_of} full QMT built-in read-only canonical sync"
    updated_positions["phase"] = (
        f"{len(facts['broker_positions'])} nonzero positions reconciled by full QMT {exporter_version}; "
        f"current-client ordinary orders {facts['current_client_orders']}; direct trading disabled"
    )
    updated_positions["note"] = (
        f"{as_of}完整QMT内置只读{exporter_version}与canonical逐代码、数量一致；持仓逐项市值"
        f"{facts['position_market_value_sum']:.2f}元，券商账户市值{facts['account_market_value']:.2f}元，"
        f"差额{facts['account_position_valuation_timing_residual']:.2f}元记录为估值时点残差，"
        "不是未分类资产或盈亏。"
        f"当前客户端可见普通委托{facts['current_client_orders']}，历史成交与云条件单不可见。"
    )
    return updated_account, updated_positions


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _write_temp(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return temporary


def _restore(path: Path, original: bytes, replace: Callable[[str | Path, str | Path], Any]) -> None:
    temporary = _write_temp(path, original)
    replace(temporary, path)


def commit_pair_atomic(
    account_path: Path,
    positions_path: Path,
    account: dict[str, Any],
    positions: dict[str, Any],
    *,
    replace: Callable[[str | Path, str | Path], Any] = os.replace,
) -> None:
    original_account = account_path.read_bytes()
    original_positions = positions_path.read_bytes()
    account_tmp = _write_temp(account_path, _json_bytes(account))
    positions_tmp = _write_temp(positions_path, _json_bytes(positions))
    positions_replaced = False
    try:
        replace(positions_tmp, positions_path)
        positions_replaced = True
        replace(account_tmp, account_path)
    except BaseException:
        if positions_replaced:
            _restore(positions_path, original_positions, replace)
        if account_path.read_bytes() != original_account:
            _restore(account_path, original_account, replace)
        raise
    finally:
        for temporary in (account_tmp, positions_tmp):
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def sync_paths(
    snapshot_path: Path,
    account_path: Path,
    positions_path: Path,
    *,
    now: datetime | None = None,
    max_age_seconds: int = 300,
    snapshot_ref: str | None = None,
) -> dict[str, Any]:
    policy = policy_for_state_dir(account_path.parent)
    if internal_ledger_enabled(policy):
        raise ValueError(
            "QMT canonical sync disabled by COLIN_CONFIRMED_INTERNAL_LEDGER policy"
        )
    snapshot = _read_json(snapshot_path)
    account = _read_json(account_path)
    positions = _read_json(positions_path)
    facts = validate_for_canonical_sync(
        snapshot, account, positions, now=now, max_age_seconds=max_age_seconds
    )
    old_account = copy.deepcopy(account)
    old_positions = copy.deepcopy(positions)
    reference = snapshot_ref or snapshot_path.as_posix()
    updated_account, updated_positions = build_updates(
        snapshot, account, positions, facts, snapshot_ref=reference
    )
    commit_pair_atomic(account_path, positions_path, updated_account, updated_positions)

    reread_account = _read_json(account_path)
    reread_positions = _read_json(positions_path)
    assert reread_account["available_capital"] == facts["cash"]
    assert reread_account["deployed"] == facts["account_market_value"]
    assert reread_account["equity_cny"] == facts["equity"]
    assert reread_account["broker_fact_source"]["unclassified_invested_asset_cny"] == 0.0
    assert reread_account["broker_fact_source"][
        "account_position_valuation_timing_residual_cny"
    ] == facts["account_position_valuation_timing_residual"]
    assert len(reread_positions["positions"]) == len(facts["broker_positions"])
    expected_shares = {
        row["symbol"]: facts.get("position_quantity_updates", {}).get(
            row["symbol"], row["shares"]
        )
        for row in old_positions["positions"]
    }
    assert {
        row["symbol"]: row["shares"] for row in reread_positions["positions"]
    } == expected_shares
    for field in (
        "hwm_cny",
        "hard_floor_cny",
        "soft_floor_cny",
        "capital_events",
        "principal_cny",
        "contributed_capital_cny",
        "daily_performance",
        "intraday_performance",
    ):
        assert reread_account.get(field) == old_account.get(field)
    for before, after in zip(old_positions["positions"], reread_positions["positions"]):
        for field in ("entry_price", "cost_basis_cny", "fill_source", "thesis_ref", "stop", "target", "secondary_target", "prob_P", "invalidation"):
            assert after.get(field) == before.get(field)

    return {
        "status": "FULL_QMT_CANONICAL_SYNC_OK",
        "queried_at_bj": _as_bj_text(facts["queried_at"]),
        "cash_cny": facts["cash"],
        "account_market_value_cny": facts["account_market_value"],
        "raw_snapshot_account_market_value_cny": facts[
            "raw_snapshot_account_market_value"
        ],
        "position_market_value_sum_cny": facts["position_market_value_sum"],
        "unclassified_invested_asset_cny": facts["unclassified_invested_asset"],
        "unclassified_invested_asset_status": facts["unclassified_invested_asset_status"],
        "account_position_valuation_timing_residual_cny": facts[
            "account_position_valuation_timing_residual"
        ],
        "account_position_valuation_timing_residual_status": facts[
            "account_position_valuation_timing_residual_status"
        ],
        "equity_cny": facts["equity"],
        "component_marked_equity_cny": facts["component_marked_equity"],
        "reported_total_asset_cny": facts["reported_total_asset"],
        "reported_total_asset_residual_cny": facts[
            "reported_total_asset_residual"
        ],
        "asset_identity_status": facts["asset_identity_status"],
        "position_quantity_updates": copy.deepcopy(
            facts.get("position_quantity_updates", {})
        ),
        "positions": len(facts["broker_positions"]),
        "current_client_ordinary_orders": facts["current_client_orders"],
        "current_client_trade_cache": facts["current_client_trades"],
        "history_status": facts["history_status"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", default=str(ROOT / SNAPSHOT_REF_DEFAULT))
    parser.add_argument("--account", default=str(ROOT / "state/account.json"))
    parser.add_argument("--positions", default=str(ROOT / "state/positions.json"))
    parser.add_argument("--max-age-seconds", type=int, default=300)
    args = parser.parse_args()
    snapshot_path = Path(args.snapshot).resolve()
    try:
        snapshot_ref = snapshot_path.relative_to(ROOT).as_posix()
    except ValueError:
        snapshot_ref = str(snapshot_path)
    result = sync_paths(
        snapshot_path,
        Path(args.account).resolve(),
        Path(args.positions).resolve(),
        max_age_seconds=args.max_age_seconds,
        snapshot_ref=snapshot_ref,
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
