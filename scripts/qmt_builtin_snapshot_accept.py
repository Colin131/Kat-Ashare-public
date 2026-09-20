"""Validate and archive a full-QMT built-in query-only snapshot."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
EXPECTED_SCHEMA = "kat_ashare.qmt_builtin_readonly_snapshot.v1"
EXPECTED_EXPORTER_VERSIONS = {
    "2026-08-25.5",
    "2026-08-26.6",
    "2026-08-28.7",
}
ASSET_IDENTITY_EXACT = "AVAILABLE_PLUS_FROZEN_PLUS_MARKET_VALUE_EQUALS_REPORTED_TOTAL"
ASSET_IDENTITY_QMT_COST_BASIS = (
    "QMT_INTRADAY_REPORTED_TOTAL_COST_BASIS_RESIDUAL_NORMALIZED_TO_MARK_TO_MARKET"
)
ASSET_IDENTITY_QMT_INTRADAY_DETAIL_MARK_TIMING = (
    "QMT_INTRADAY_LIVE_TOTAL_VS_CACHED_DETAIL_MARK_TIMING_RESIDUAL"
)
ASSET_IDENTITY_QMT_INTRADAY_ACCOUNT_SUMMARY_DETAIL_MARK_TIMING = (
    "QMT_INTRADAY_ACCOUNT_SUMMARY_VS_CACHED_POSITION_DETAIL_MARK_TIMING_RESIDUAL"
)
ASSET_IDENTITY_QMT_INTRADAY_ACTIVE_ORDER_DETAIL_MARK_TIMING = (
    "QMT_INTRADAY_REPORTED_TOTAL_VS_CACHED_ACCOUNT_POSITION_DETAIL_MARK_TIMING_RESIDUAL"
)
ASSET_IDENTITY_QMT_INTRADAY_POST_FILL_DETAIL_MARK_TIMING = (
    "QMT_INTRADAY_POST_FILL_REPORTED_TOTAL_VS_ACCOUNT_POSITION_DETAIL_MARK_TIMING_RESIDUAL"
)
ASSET_IDENTITY_QMT_POST_CLOSE_FORMAL_MARKS = (
    "QMT_POST_CLOSE_TOTAL_RECONCILED_TO_COMPLETE_FORMAL_CLOSE_MARKS"
)
FORBIDDEN_PERSISTED_KEYS = {
    "account_id",
    "accountid",
    "m_strAccountID",
    "m_strAccountKey",
    "m_strStockHolder",
}
POST_FILL_RECONCILIATION_SCHEMA = "kat_ashare.qmt_post_fill_reconciliation.v1"


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("queried_at_bj must include timezone")
    return parsed


def _walk_keys(value: Any):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _walk_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_keys(child)


def _number(value: Any, label: str, *, nonnegative: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{label} must be finite")
    if nonnegative and numeric < 0:
        raise ValueError(f"{label} must be nonnegative")
    return numeric


def _optional_number(value: Any, label: str) -> float | None:
    if value is None:
        return None
    return _number(value, label, nonnegative=False)


def _require_active_a_share_account_session(snapshot: dict[str, Any]) -> datetime:
    """Return BJ query time for the same-day intraday account session.

    The exchange has a midday continuous-auction break, but QMT account,
    order, trade and T+1/on-road position state remains intraday throughout
    that break.  Keep the evidence checks below and treat 09:15-15:00 as one
    account-reconciliation session.
    """

    queried_at = _parse_time(str(snapshot.get("queried_at_bj") or ""))
    bj = queried_at.astimezone(timezone(timedelta(hours=8)))
    clock = bj.time().replace(tzinfo=None)
    session_start = datetime.strptime("09:15", "%H:%M").time()
    session_end = datetime.strptime("15:00", "%H:%M").time()
    if bj.weekday() >= 5 or not session_start <= clock <= session_end:
        raise ValueError("asset gap is outside the active A-share account session")
    return bj


def _require_post_close_a_share_session(snapshot: dict[str, Any]) -> datetime:
    queried_at = _parse_time(str(snapshot.get("queried_at_bj") or ""))
    bj = queried_at.astimezone(timezone(timedelta(hours=8)))
    clock = bj.time().replace(tzinfo=None)
    if bj.weekday() >= 5 or not datetime.strptime("15:00", "%H:%M").time() < clock:
        raise ValueError("asset gap is outside the post-close A-share session")
    return bj


def _intraday_full_sale_facts(
    snapshot: dict[str, Any],
    *,
    available_cash: float,
    market_value: float,
    marked_equity: float,
    reported_total: float,
) -> dict[str, Any]:
    """Prove the narrow full-sale transition that can expose cached marks.

    Full QMT's ACCOUNT total can move with live prices while ACCOUNT category
    values and POSITION detail rows remain on the prior detail mark.  A total
    mismatch is classified as that timing residual only for a fully evidenced
    same-session sale.  This helper intentionally rejects partial fills,
    unrelated orders/trades, cash additions, missing fee evidence and large
    residuals.
    """

    bj = _require_active_a_share_account_session(snapshot)

    asset = snapshot["asset"]
    trading_date = str(asset.get("trading_date") or "")
    if trading_date != bj.strftime("%Y%m%d"):
        raise ValueError("asset gap trading date does not match snapshot date")
    fetch_balance = _optional_number(asset.get("fetch_balance"), "asset.fetch_balance")
    if fetch_balance is None or fetch_balance < 0.0:
        raise ValueError("asset gap has no valid pre-trade fetch balance")
    cash_delta = available_cash - fetch_balance
    if cash_delta <= 0.0:
        raise ValueError("asset gap is not accompanied by positive sale cash proceeds")

    positions = snapshot.get("positions") or []
    zero_rows: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(positions):
        volume = _number(row.get("volume"), f"positions[{index}].volume")
        yesterday = _number(
            row.get("yesterday_volume"), f"positions[{index}].yesterday_volume"
        )
        if volume != 0.0 or yesterday <= 0.0:
            continue
        code = str(row.get("stock_code") or "").strip().upper()
        if not code or code in zero_rows:
            raise ValueError("asset gap has invalid fully sold position evidence")
        if _number(row.get("market_value"), f"positions[{index}].market_value") != 0.0:
            raise ValueError("fully sold position retains market value")
        cost = _optional_number(
            row.get("position_cost"), f"positions[{index}].position_cost"
        )
        profit = _optional_number(
            row.get("position_profit"), f"positions[{index}].position_profit"
        )
        if cost is None or profit is None or abs(cost + profit) > 0.01:
            raise ValueError("fully sold position cost and realized P&L do not close")
        zero_rows[code] = row
    if not zero_rows:
        raise ValueError("asset gap has no fully sold zero-position row")

    orders = snapshot.get("orders")
    trades = snapshot.get("trades")
    if not isinstance(orders, list) or not orders or not isinstance(trades, list) or not trades:
        raise ValueError("asset gap has no current full-sale order/trade evidence")

    orders_by_ref: dict[str, dict[str, Any]] = {}
    sold_volume: dict[str, float] = {}
    order_gross = 0.0
    for index, row in enumerate(orders):
        code = str(row.get("stock_code") or "").strip().upper()
        ref = str(row.get("order_ref") or "").strip()
        volume = _number(row.get("order_volume"), f"orders[{index}].order_volume")
        traded = _number(row.get("traded_volume"), f"orders[{index}].traded_volume")
        remaining = _number(
            row.get("remaining_volume"), f"orders[{index}].remaining_volume"
        )
        cancelled = _number(
            row.get("cancelled_volume", 0), f"orders[{index}].cancelled_volume"
        )
        amount = _number(row.get("traded_amount"), f"orders[{index}].traded_amount")
        if (
            code not in zero_rows
            or not ref
            or ref in orders_by_ref
            or row.get("offset_flag") != 49
            or "卖出" not in str(row.get("side_text") or "")
            or row.get("order_status") != 56
            or volume <= 0.0
            or traded != volume
            or remaining != 0.0
            or cancelled != 0.0
        ):
            raise ValueError("asset gap order cache is not an unambiguous full sale")
        orders_by_ref[ref] = row
        sold_volume[code] = sold_volume.get(code, 0.0) + traded
        order_gross += amount

    trade_volume_by_ref: dict[str, float] = {}
    trade_amount_by_ref: dict[str, float] = {}
    commission_sum = 0.0
    for index, row in enumerate(trades):
        code = str(row.get("stock_code") or "").strip().upper()
        ref = str(row.get("order_ref") or "").strip()
        volume = _number(row.get("volume"), f"trades[{index}].volume")
        price = _number(row.get("price"), f"trades[{index}].price")
        amount = _number(row.get("amount"), f"trades[{index}].amount")
        commission = _number(
            row.get("commission"), f"trades[{index}].commission"
        )
        if (
            code not in zero_rows
            or ref not in orders_by_ref
            or row.get("offset_flag") != 49
            or "卖出" not in str(row.get("side_text") or "")
            or volume <= 0.0
            or abs(amount - volume * price) > 0.01
        ):
            raise ValueError("asset gap trade cache does not match the full sale")
        trade_volume_by_ref[ref] = trade_volume_by_ref.get(ref, 0.0) + volume
        trade_amount_by_ref[ref] = trade_amount_by_ref.get(ref, 0.0) + amount
        commission_sum += commission

    for ref, order in orders_by_ref.items():
        if abs(trade_volume_by_ref.get(ref, 0.0) - float(order["traded_volume"])) > 0.0:
            raise ValueError("full-sale order and trade volumes do not reconcile")
        if abs(trade_amount_by_ref.get(ref, 0.0) - float(order["traded_amount"])) > 0.01:
            raise ValueError("full-sale order and trade amounts do not reconcile")
    for code, row in zero_rows.items():
        yesterday = float(row["yesterday_volume"])
        if sold_volume.get(code, 0.0) != yesterday:
            raise ValueError("full-sale volume does not match yesterday position")
        last_price = _number(row.get("last_price"), f"positions.{code}.last_price")
        float_profit = _optional_number(
            row.get("float_profit"), f"positions.{code}.float_profit"
        )
        code_gross = sum(
            float(order["traded_amount"])
            for order in orders
            if str(order.get("stock_code") or "").strip().upper() == code
        )
        if float_profit is None or abs((code_gross - last_price * yesterday) - float_profit) > 0.01:
            raise ValueError("full-sale execution-versus-detail-mark P&L does not reconcile")

    gross_proceeds = sum(trade_amount_by_ref.values())
    if abs(gross_proceeds - order_gross) > 0.01:
        raise ValueError("full-sale gross proceeds do not reconcile")
    implied_fees = gross_proceeds - cash_delta
    # 50 bps is a deliberately conservative ceiling for all broker-withheld
    # charges combined.  The actual 2026-08-27 sample is about 15.8 bps.
    if implied_fees < -0.01 or implied_fees + 0.01 < commission_sum or implied_fees > gross_proceeds * 0.005:
        raise ValueError("full-sale cash delta implies invalid or excessive charges")

    residual = marked_equity - reported_total
    max_timing_residual = max(1.0, market_value * 0.01)
    if abs(residual) > max_timing_residual:
        raise ValueError("intraday detail-mark timing residual exceeds 1% bound")
    realized_profit = sum(float(row["position_profit"]) for row in zero_rows.values())
    released_cost = cash_delta - realized_profit
    if released_cost <= 0.0:
        raise ValueError("full-sale released cost basis is invalid")
    return {
        "sold_symbols": sorted(zero_rows),
        "gross_proceeds": round(gross_proceeds, 2),
        "cash_delta": round(cash_delta, 2),
        "implied_withheld_charges": round(implied_fees, 2),
        "itemized_commission": round(commission_sum, 5),
        "realized_profit": round(realized_profit, 2),
        "released_cost_basis": round(released_cost, 2),
        "detail_mark_timing_residual": round(residual, 2),
        "detail_mark_timing_residual_bound": round(max_timing_residual, 2),
    }


def _intraday_buy_facts(
    snapshot: dict[str, Any],
    *,
    marked_equity: float,
    reported_total: float,
    post_close: bool = False,
    require_reported_residual_match: bool = True,
) -> dict[str, Any]:
    """Prove a narrow same-day buy/on-road detail-mark timing transition."""

    bj = (
        _require_post_close_a_share_session(snapshot)
        if post_close
        else _require_active_a_share_account_session(snapshot)
    )
    asset = snapshot["asset"]
    trading_date = str(asset.get("trading_date") or "")
    if trading_date != bj.strftime("%Y%m%d"):
        raise ValueError("asset gap trading date does not match snapshot date")

    positions = snapshot.get("positions") or []
    on_road_rows: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(positions):
        code = str(row.get("stock_code") or "").strip().upper()
        volume = _number(row.get("volume"), f"positions[{index}].volume")
        yesterday = _number(
            row.get("yesterday_volume"), f"positions[{index}].yesterday_volume"
        )
        available = _number(
            row.get("can_use_volume"), f"positions[{index}].can_use_volume"
        )
        on_road = _number(
            row.get("on_road_volume"), f"positions[{index}].on_road_volume"
        )
        if on_road == 0.0:
            continue
        if (
            not code
            or code in on_road_rows
            or volume != yesterday + on_road
            or available != yesterday
        ):
            raise ValueError("intraday buy position has ambiguous T+1/on-road quantities")
        last_price = _number(
            row.get("last_price"), f"positions[{index}].last_price"
        )
        market_value = _number(
            row.get("market_value"), f"positions[{index}].market_value"
        )
        if abs(market_value - volume * last_price) > 0.01:
            raise ValueError("intraday buy position market value does not reconcile")
        on_road_rows[code] = row
    if not on_road_rows:
        raise ValueError("asset gap has no positive on-road buy position")

    orders = snapshot.get("orders")
    trades = snapshot.get("trades")
    if not isinstance(orders, list) or not isinstance(trades, list) or not trades:
        raise ValueError("asset gap has no current buy order/trade evidence")

    orders_by_ref: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(orders):
        traded = _number(row.get("traded_volume"), f"orders[{index}].traded_volume")
        if traded == 0.0:
            continue
        code = str(row.get("stock_code") or "").strip().upper()
        ref = str(row.get("order_ref") or "").strip()
        volume = _number(row.get("order_volume"), f"orders[{index}].order_volume")
        remaining = _number(
            row.get("remaining_volume"), f"orders[{index}].remaining_volume"
        )
        cancelled = _number(
            row.get("cancelled_volume", 0), f"orders[{index}].cancelled_volume"
        )
        amount = _number(row.get("traded_amount"), f"orders[{index}].traded_amount")
        price = _number(row.get("traded_price"), f"orders[{index}].traded_price")
        if (
            code not in on_road_rows
            or not ref
            or ref in orders_by_ref
            or row.get("offset_flag") != 48
            or "买入" not in str(row.get("side_text") or "")
            or row.get("order_status") != 56
            or volume <= 0.0
            or traded != volume
            or remaining != 0.0
            or cancelled != 0.0
            or abs(amount - traded * price) > 0.01
        ):
            raise ValueError("asset gap order cache is not an unambiguous full buy")
        orders_by_ref[ref] = row
    if not orders_by_ref:
        raise ValueError("asset gap has no fully filled buy order")

    trade_volume_by_ref: dict[str, float] = {}
    trade_amount_by_ref: dict[str, float] = {}
    bought_volume: dict[str, float] = {}
    new_lot_mark_profit: dict[str, float] = {}
    commission_sum = 0.0
    for index, row in enumerate(trades):
        code = str(row.get("stock_code") or "").strip().upper()
        ref = str(row.get("order_ref") or "").strip()
        volume = _number(row.get("volume"), f"trades[{index}].volume")
        price = _number(row.get("price"), f"trades[{index}].price")
        amount = _number(row.get("amount"), f"trades[{index}].amount")
        commission = _number(row.get("commission"), f"trades[{index}].commission")
        if (
            code not in on_road_rows
            or ref not in orders_by_ref
            or row.get("offset_flag") != 48
            or "买入" not in str(row.get("side_text") or "")
            or volume <= 0.0
            or abs(amount - volume * price) > 0.01
        ):
            raise ValueError("asset gap trade cache does not match the intraday buy")
        trade_volume_by_ref[ref] = trade_volume_by_ref.get(ref, 0.0) + volume
        trade_amount_by_ref[ref] = trade_amount_by_ref.get(ref, 0.0) + amount
        bought_volume[code] = bought_volume.get(code, 0.0) + volume
        last_price = float(on_road_rows[code]["last_price"])
        new_lot_mark_profit[code] = new_lot_mark_profit.get(code, 0.0) + (
            last_price - price
        ) * volume
        commission_sum += commission

    gross_amount = 0.0
    for ref, order in orders_by_ref.items():
        if abs(trade_volume_by_ref.get(ref, 0.0) - float(order["traded_volume"])) > 0.0:
            raise ValueError("intraday buy order and trade volumes do not reconcile")
        if abs(trade_amount_by_ref.get(ref, 0.0) - float(order["traded_amount"])) > 0.01:
            raise ValueError("intraday buy order and trade amounts do not reconcile")
        gross_amount += trade_amount_by_ref.get(ref, 0.0)

    for code, row in on_road_rows.items():
        on_road = float(row["on_road_volume"])
        if bought_volume.get(code, 0.0) != on_road:
            raise ValueError("intraday buy volume does not match on-road position")
        float_profit = _optional_number(
            row.get("float_profit"), f"positions.{code}.float_profit"
        )
        if (
            float_profit is None
            or abs(float_profit - new_lot_mark_profit.get(code, 0.0)) > 0.01
        ):
            raise ValueError("intraday buy new-lot mark P&L does not reconcile")

    reported_residual = reported_total - marked_equity
    gross_mark_profit = sum(new_lot_mark_profit.values())
    residual_tolerance = max(1.0, commission_sum)
    if not post_close and require_reported_residual_match:
        if abs(reported_residual - gross_mark_profit) > residual_tolerance:
            raise ValueError("intraday buy detail-mark timing residual is not trade-explained")
        if abs(reported_residual) > max(1.0, gross_amount * 0.02):
            raise ValueError("intraday buy detail-mark timing residual exceeds 2% of buys")

    return {
        "bought_symbols": sorted(on_road_rows),
        "gross_purchase_amount": round(gross_amount, 2),
        "bought_volume": {
            code: int(volume) if volume.is_integer() else volume
            for code, volume in sorted(bought_volume.items())
        },
        "new_lot_gross_mark_profit": round(gross_mark_profit, 2),
        "itemized_commission": round(commission_sum, 5),
        "reported_total_asset_residual": round(reported_residual, 2),
        "residual_match_tolerance": round(residual_tolerance, 5),
    }


def _post_fill_snapshot_fingerprint(snapshot: dict[str, Any]) -> str:
    payload = json.loads(json.dumps(snapshot, ensure_ascii=False))
    for field in (
        "acceptance",
        "repository_close_reconciliation",
        "repository_post_fill_reconciliation",
    ):
        payload.pop(field, None)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_post_fill_reconciliation_evidence(
    snapshot: dict[str, Any],
    previous_accepted_snapshot: dict[str, Any],
) -> dict[str, Any]:
    """Build repository evidence for one fully reconciled same-session BUY fill.

    The previous snapshot is the already accepted broker/canonical baseline.  It
    is embedded without repository acceptance metadata so the acceptor can
    independently re-derive every transition identity during preflight, sync,
    archive replay and tests.
    """

    if (previous_accepted_snapshot.get("acceptance") or {}).get("status") != "ACCEPTED":
        raise ValueError("post-fill baseline was not previously accepted")
    previous = json.loads(json.dumps(previous_accepted_snapshot, ensure_ascii=False))
    for field in (
        "acceptance",
        "repository_close_reconciliation",
        "repository_post_fill_reconciliation",
    ):
        previous.pop(field, None)
    evidence = {
        "schema": POST_FILL_RECONCILIATION_SCHEMA,
        "previous_snapshot_sha256": _post_fill_snapshot_fingerprint(previous),
        "previous_snapshot": previous,
    }
    candidate = json.loads(json.dumps(snapshot, ensure_ascii=False))
    candidate["repository_post_fill_reconciliation"] = evidence
    _intraday_post_fill_timing_facts(
        candidate,
        available_cash=_number((candidate.get("asset") or {}).get("cash"), "asset.cash"),
        frozen_cash=_number(
            (candidate.get("asset") or {}).get("frozen_cash"), "asset.frozen_cash"
        ),
        account_market_value=_number(
            (candidate.get("asset") or {}).get("market_value"), "asset.market_value"
        ),
        reported_total=_number(
            (candidate.get("asset") or {}).get("total_asset"), "asset.total_asset"
        ),
    )
    return evidence


def _intraday_post_fill_timing_facts(
    snapshot: dict[str, Any],
    *,
    available_cash: float,
    frozen_cash: float,
    account_market_value: float,
    reported_total: float,
) -> dict[str, Any]:
    """Prove that one accepted open BUY became one same-session full fill.

    This path does not treat an arbitrary ACCOUNT/POSITION or total-asset gap
    as benign.  It requires a previously accepted open-order baseline, an exact
    order/trade/T+1 quantity transition, cash plus frozen-funds reconciliation,
    and continuity of the already classified signed valuation residual.
    """

    bj = _require_active_a_share_account_session(snapshot)
    evidence = snapshot.get("repository_post_fill_reconciliation")
    if not isinstance(evidence, dict):
        raise ValueError("post-fill reconciliation evidence is missing")
    if evidence.get("schema") != POST_FILL_RECONCILIATION_SCHEMA:
        raise ValueError("unexpected post-fill reconciliation evidence schema")
    previous = evidence.get("previous_snapshot")
    if not isinstance(previous, dict):
        raise ValueError("post-fill reconciliation has no previous snapshot")
    fingerprint = str(evidence.get("previous_snapshot_sha256") or "")
    if fingerprint != _post_fill_snapshot_fingerprint(previous):
        raise ValueError("post-fill previous snapshot fingerprint does not match")
    if (
        previous.get("schema") != snapshot.get("schema")
        or previous.get("source") != snapshot.get("source")
        or previous.get("exporter_version") != snapshot.get("exporter_version")
        or previous.get("account_id_masked") != snapshot.get("account_id_masked")
    ):
        raise ValueError("post-fill baseline identity does not match current snapshot")
    previous_at = _parse_time(str(previous.get("queried_at_bj") or "")).astimezone(
        timezone(timedelta(hours=8))
    )
    elapsed = (bj - previous_at).total_seconds()
    if previous_at.date() != bj.date() or elapsed <= 0.0 or elapsed > 3600.0:
        raise ValueError("post-fill baseline is outside the 60-minute same-session window")

    asset = snapshot.get("asset") or {}
    previous_asset = previous.get("asset") or {}
    if (
        str(asset.get("trading_date") or "") != bj.strftime("%Y%m%d")
        or str(previous_asset.get("trading_date") or "") != bj.strftime("%Y%m%d")
    ):
        raise ValueError("post-fill trading date does not match snapshot date")
    for label, row in (("asset", asset), ("previous_asset", previous_asset)):
        for field in ("total_debit", "buy_wait_money", "sell_wait_money"):
            if _number(row.get(field), f"{label}.{field}") != 0.0:
                raise ValueError("post-fill path has debt or settlement balance")
        total = _number(row.get("total_asset"), f"{label}.total_asset")
        for field in ("net_asset", "entrust_asset"):
            if abs(_number(row.get(field), f"{label}.{field}") - total) > 0.01:
                raise ValueError(f"post-fill {label}.{field} does not match total asset")

    previous_facts = asset_reconciliation_facts(previous)
    if previous_facts.get("status") != (
        ASSET_IDENTITY_QMT_INTRADAY_ACTIVE_ORDER_DETAIL_MARK_TIMING
    ):
        raise ValueError("post-fill baseline is not an accepted active BUY freeze")
    previous_detail = previous_facts.get(
        "intraday_account_summary_detail_mark_reconciliation"
    ) or {}
    previous_freeze = previous_detail.get("open_order_freeze_reconciliation") or {}
    previous_open_rows = previous_freeze.get("open_buy_orders") or []
    if len(previous_open_rows) != 1:
        raise ValueError("post-fill baseline does not contain exactly one open BUY")

    current_rows = snapshot.get("positions")
    previous_rows = previous.get("positions")
    if not isinstance(current_rows, list) or not isinstance(previous_rows, list):
        raise ValueError("post-fill position arrays are missing")

    def position_map(rows: list[Any], label: str) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(f"{label}[{index}] must be an object")
            volume = _number(row.get("volume"), f"{label}[{index}].volume")
            if volume == 0.0:
                continue
            code = str(row.get("stock_code") or "").strip().upper()
            if not code or code in result:
                raise ValueError("post-fill position codes are invalid")
            result[code] = row
        return result

    current_positions = position_map(current_rows, "positions")
    previous_positions = position_map(previous_rows, "previous_positions")
    if set(current_positions) != set(previous_positions):
        raise ValueError("post-fill position set changed")
    quantity_changes: dict[str, dict[str, Any]] = {}
    for code in sorted(current_positions):
        current_row = current_positions[code]
        previous_row = previous_positions[code]
        current_volume = _number(current_row.get("volume"), f"positions.{code}.volume")
        previous_volume = _number(
            previous_row.get("volume"), f"previous_positions.{code}.volume"
        )
        delta = current_volume - previous_volume
        if delta < 0.0:
            raise ValueError("post-fill path cannot explain a sale quantity change")
        if delta == 0.0:
            for field in ("can_use_volume", "on_road_volume", "yesterday_volume"):
                if _number(current_row.get(field), f"positions.{code}.{field}") != _number(
                    previous_row.get(field), f"previous_positions.{code}.{field}"
                ):
                    raise ValueError("post-fill unchanged position quantities differ")
            continue
        previous_on_road = _number(
            previous_row.get("on_road_volume"),
            f"previous_positions.{code}.on_road_volume",
        )
        current_on_road = _number(
            current_row.get("on_road_volume"), f"positions.{code}.on_road_volume"
        )
        if (
            _number(current_row.get("yesterday_volume"), f"positions.{code}.yesterday_volume")
            != previous_volume
            or _number(current_row.get("can_use_volume"), f"positions.{code}.can_use_volume")
            != _number(
                previous_row.get("can_use_volume"),
                f"previous_positions.{code}.can_use_volume",
            )
            or current_on_road - previous_on_road != delta
        ):
            raise ValueError("post-fill quantity change does not reconcile T+1/on-road state")
        quantity_changes[code] = {
            "previous_volume": int(previous_volume)
            if previous_volume.is_integer()
            else previous_volume,
            "current_volume": int(current_volume)
            if current_volume.is_integer()
            else current_volume,
            "filled_buy_volume": int(delta) if delta.is_integer() else delta,
        }
    if len(quantity_changes) != 1:
        raise ValueError("post-fill path requires exactly one known-position BUY change")

    buy_facts = _intraday_buy_facts(
        snapshot,
        marked_equity=available_cash + frozen_cash + account_market_value,
        reported_total=reported_total,
        require_reported_residual_match=False,
    )
    changed_code, quantity_change = next(iter(quantity_changes.items()))
    if (
        buy_facts.get("bought_symbols") != [changed_code]
        or (buy_facts.get("bought_volume") or {}).get(changed_code)
        != quantity_change["filled_buy_volume"]
    ):
        raise ValueError("post-fill trade volume does not match quantity change")
    previous_open = previous_open_rows[0]
    if (
        previous_open.get("stock_code") != changed_code
        or previous_open.get("remaining_volume")
        != quantity_change["filled_buy_volume"]
    ):
        raise ValueError("post-fill trade does not match previous open BUY freeze")

    previous_orders = previous.get("orders") or []
    current_orders = snapshot.get("orders") or []
    raw_previous_open = [
        row
        for row in previous_orders
        if isinstance(row, dict)
        and str(row.get("stock_code") or "").strip().upper() == changed_code
        and row.get("offset_flag") == 48
        and _number(row.get("traded_volume"), "previous_order.traded_volume") == 0.0
        and _number(row.get("remaining_volume"), "previous_order.remaining_volume")
        == quantity_change["filled_buy_volume"]
        and _number(row.get("cancelled_volume", 0), "previous_order.cancelled_volume")
        == 0.0
    ]
    if len(raw_previous_open) != 1:
        raise ValueError("post-fill raw baseline has no unique open BUY order")
    previous_ref = str(raw_previous_open[0].get("order_ref") or "").strip()
    cancelled_previous = [
        row
        for row in current_orders
        if isinstance(row, dict)
        and str(row.get("order_ref") or "").strip() == previous_ref
        and _number(row.get("traded_volume"), "cancelled_order.traded_volume") == 0.0
        and _number(row.get("cancelled_volume", 0), "cancelled_order.cancelled_volume")
        == quantity_change["filled_buy_volume"]
    ]
    if len(cancelled_previous) != 1:
        raise ValueError("post-fill previous open BUY is not terminally cancelled")
    current_buy_trades = [
        row
        for row in snapshot.get("trades") or []
        if isinstance(row, dict)
        and str(row.get("stock_code") or "").strip().upper() == changed_code
        and row.get("offset_flag") == 48
    ]
    if not current_buy_trades:
        raise ValueError("post-fill current BUY trade cache is empty")
    for row in current_buy_trades:
        trade_stamp = datetime.strptime(
            f"{row.get('trade_date') or ''}{row.get('trade_time') or ''}",
            "%Y%m%d%H%M%S",
        ).replace(tzinfo=timezone(timedelta(hours=8)))
        if not previous_at < trade_stamp <= bj:
            raise ValueError("post-fill BUY trade time is outside baseline/query interval")

    previous_cash_total = float(previous_facts["cash_total"])
    current_cash_total = available_cash + frozen_cash
    cash_consumed = previous_cash_total - current_cash_total
    expected_cash_consumed = (
        float(buy_facts["gross_purchase_amount"])
        + float(buy_facts["itemized_commission"])
    )
    cash_tolerance = max(0.05, expected_cash_consumed * 0.00002)
    if abs(cash_consumed - expected_cash_consumed) > cash_tolerance:
        raise ValueError("post-fill cash and released freeze do not reconcile purchase and fees")

    current_position_market_value = sum(
        _number(row.get("market_value"), f"positions.{code}.market_value")
        for code, row in current_positions.items()
    )
    previous_position_market_value = sum(
        _number(row.get("market_value"), f"previous_positions.{code}.market_value")
        for code, row in previous_positions.items()
    )
    current_position_profit = sum(
        _number(
            row.get("position_profit"),
            f"positions.{code}.position_profit",
            nonnegative=False,
        )
        for code, row in current_positions.items()
    )
    previous_position_profit = sum(
        _number(
            row.get("position_profit"),
            f"previous_positions.{code}.position_profit",
            nonnegative=False,
        )
        for code, row in previous_positions.items()
    )
    category_sum = sum(
        _number(asset.get(field), f"asset.{field}")
        for field in ("stock_value", "fund_value", "loan_value", "repurchase_value", "gold_value")
    )
    account_profit = _number(
        asset.get("position_profit"), "asset.position_profit", nonnegative=False
    )
    if abs(category_sum - account_market_value) > 0.01:
        raise ValueError("post-fill ACCOUNT categories do not match ACCOUNT market value")
    current_summary = (
        abs(account_market_value - current_position_market_value) <= 0.01
        and abs(account_profit - current_position_profit) <= 0.01
    )
    previous_summary = (
        abs(account_market_value - previous_position_market_value) <= 0.01
        and abs(account_profit - previous_position_profit) <= 0.01
    )
    if not current_summary and not previous_summary:
        raise ValueError("post-fill ACCOUNT summary matches neither pre-fill nor post-fill detail")

    previous_position_equity = previous_cash_total + previous_position_market_value
    current_position_equity = current_cash_total + current_position_market_value
    previous_residual = previous_position_equity - float(
        previous_facts["reported_total_asset"]
    )
    current_residual = current_position_equity - reported_total
    residual_drift_bound = max(1.0, current_position_market_value * 0.01)
    if (
        abs(previous_residual) <= 0.01
        or previous_residual * current_residual <= 0.0
        or abs(previous_residual) > residual_drift_bound
        or abs(current_residual) > residual_drift_bound
    ):
        raise ValueError("post-fill valuation residual is not continuous with accepted baseline")
    # QMT's live total can move in either direction while POSITION detail stays
    # fixed over subsequent heartbeats.  Retain the same conservative one-
    # percent cap used by the strictly evidenced intraday full-sale path; both
    # the accepted baseline and current residual must remain inside it and keep
    # the same sign.
    canonical_market_value = reported_total - current_cash_total
    if canonical_market_value < 0.0:
        raise ValueError("post-fill reported total implies a negative market value")

    return {
        "classification_status": ASSET_IDENTITY_QMT_INTRADAY_POST_FILL_DETAIL_MARK_TIMING,
        "previous_queried_at_bj": previous_at.isoformat(timespec="seconds"),
        "previous_snapshot_sha256": fingerprint,
        "account_summary_phase": "POST_FILL_DETAIL"
        if current_summary
        else "PRE_FILL_DETAIL",
        "canonical_market_value": round(canonical_market_value, 2),
        "position_detail_market_value": round(current_position_market_value, 2),
        "position_detail_marked_equity": round(current_position_equity, 2),
        "previous_position_detail_marked_equity": round(previous_position_equity, 2),
        "previous_valuation_timing_residual": round(previous_residual, 2),
        "current_valuation_timing_residual": round(current_residual, 2),
        "valuation_timing_residual_drift": round(
            current_residual - previous_residual, 2
        ),
        "valuation_timing_residual_drift_bound": round(residual_drift_bound, 2),
        "cash_and_frozen_consumed": round(cash_consumed, 4),
        "expected_purchase_and_fees": round(expected_cash_consumed, 4),
        "cash_reconciliation_tolerance": round(cash_tolerance, 4),
        "quantity_changes": quantity_changes,
        "intraday_buy_reconciliation": buy_facts,
    }


def _post_close_formal_mark_facts(
    snapshot: dict[str, Any],
    *,
    available_cash: float,
    frozen_cash: float,
    market_value: float,
    marked_equity: float,
    reported_total: float,
) -> dict[str, Any]:
    """Prove a post-close cached-detail residual with complete formal marks."""

    bj = _require_post_close_a_share_session(snapshot)
    asset = snapshot["asset"]
    trading_date = str(asset.get("trading_date") or "")
    if trading_date != bj.strftime("%Y%m%d"):
        raise ValueError("post-close mark trading date does not match snapshot date")

    evidence = snapshot.get("repository_close_reconciliation")
    if not isinstance(evidence, dict):
        raise ValueError("post-close formal mark evidence is missing")
    if evidence.get("schema") != "kat_ashare.qmt_post_close_reconciliation.v1":
        raise ValueError("unexpected post-close formal mark evidence schema")
    if evidence.get("trade_date") != bj.strftime("%Y-%m-%d"):
        raise ValueError("post-close formal mark evidence date mismatch")
    if evidence.get("marks_ref") != "ledger/marks.csv":
        raise ValueError("post-close formal mark evidence source is not trusted")
    if evidence.get("health_ref") != "state/worker_health/ashare_position_pulse.json":
        raise ValueError("post-close formal mark health source is not trusted")
    for field in ("marks_sha256", "health_sha256"):
        value = str(evidence.get(field) or "")
        if len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value.lower()):
            raise ValueError(f"post-close formal mark {field} is invalid")

    mark_at = _parse_time(str(evidence.get("mark_as_of_bj") or ""))
    mark_bj = mark_at.astimezone(timezone(timedelta(hours=8)))
    mark_clock = mark_bj.time().replace(tzinfo=None)
    if (
        mark_bj.date() != bj.date()
        or not datetime.strptime("15:00", "%H:%M").time()
        <= mark_clock
        <= datetime.strptime("15:30", "%H:%M").time()
        or mark_bj > bj
    ):
        raise ValueError("post-close formal mark timestamp is outside the close window")

    positions = snapshot.get("positions") or []
    position_map: dict[str, dict[str, Any]] = {}
    cached_position_sum = 0.0
    for index, row in enumerate(positions):
        code = str(row.get("stock_code") or "").strip().upper()
        volume = _number(row.get("volume"), f"positions[{index}].volume")
        cached_value = _number(
            row.get("market_value"), f"positions[{index}].market_value"
        )
        if volume == 0.0:
            continue
        if not code or code in position_map:
            raise ValueError("post-close snapshot has invalid nonzero position codes")
        position_map[code] = row
        cached_position_sum += cached_value
    if abs(cached_position_sum - market_value) > 0.01:
        raise ValueError("post-close cached position values do not match account value")

    marks = evidence.get("marks")
    if not isinstance(marks, list) or len(marks) != len(position_map):
        raise ValueError("post-close formal marks do not fully cover positions")
    seen: set[str] = set()
    formal_market_value = 0.0
    per_position: list[dict[str, Any]] = []
    for index, row in enumerate(marks):
        if not isinstance(row, dict):
            raise ValueError(f"post-close formal marks[{index}] must be an object")
        code = str(row.get("stock_code") or "").strip().upper()
        if code not in position_map or code in seen:
            raise ValueError("post-close formal mark codes do not match positions")
        seen.add(code)
        volume = _number(row.get("volume"), f"post_close_marks[{index}].volume")
        expected_volume = _number(
            position_map[code].get("volume"), f"positions.{code}.volume"
        )
        if volume != expected_volume:
            raise ValueError("post-close formal mark quantity does not match position")
        price = _number(row.get("price"), f"post_close_marks[{index}].price")
        marked_value = _number(
            row.get("market_value"), f"post_close_marks[{index}].market_value"
        )
        if row.get("source") != "tencent_realtime":
            raise ValueError("post-close formal mark source is not trusted")
        if abs(marked_value - volume * price) > 0.01:
            raise ValueError("post-close formal mark amount does not reconcile")
        formal_market_value += marked_value
        cached_value = float(position_map[code]["market_value"])
        per_position.append({
            "stock_code": code,
            "volume": int(volume) if volume.is_integer() else volume,
            "formal_close_price": round(price, 4),
            "formal_close_market_value": round(marked_value, 2),
            "cached_market_value": round(cached_value, 2),
            "valuation_timing_residual": round(marked_value - cached_value, 2),
        })
    if seen != set(position_map):
        raise ValueError("post-close formal mark code set is incomplete")

    formal_equity = available_cash + frozen_cash + formal_market_value
    if abs(formal_equity - reported_total) > 0.01:
        raise ValueError("post-close formal marks do not reconcile reported total asset")
    formal_residual = formal_market_value - market_value
    if abs(formal_residual - (reported_total - marked_equity)) > 0.01:
        raise ValueError("post-close formal mark residual does not match asset gap")

    buy_facts = _intraday_buy_facts(
        snapshot,
        marked_equity=marked_equity,
        reported_total=reported_total,
        post_close=True,
    )
    return {
        "mark_as_of_bj": mark_bj.isoformat(timespec="seconds"),
        "formal_close_market_value": round(formal_market_value, 2),
        "formal_close_equity": round(formal_equity, 2),
        "cached_market_value": round(market_value, 2),
        "valuation_timing_residual": round(formal_residual, 2),
        "positions": sorted(per_position, key=lambda row: row["stock_code"]),
        "intraday_buy_reconciliation": buy_facts,
        "marks_ref": evidence["marks_ref"],
        "health_ref": evidence["health_ref"],
        "marks_sha256": evidence["marks_sha256"],
        "health_sha256": evidence["health_sha256"],
    }


def _intraday_account_summary_cached_detail_facts(
    snapshot: dict[str, Any],
    *,
    available_cash: float,
    frozen_cash: float,
    account_market_value: float,
    marked_equity: float,
    reported_total: float,
) -> dict[str, Any]:
    """Prove a live ACCOUNT summary beside internally consistent cached detail.

    Full QMT can refresh ACCOUNT ``market_value``/``total_asset`` while the
    POSITION rows and ACCOUNT asset-category fields remain on one older mark.
    This is accepted only when the live summary aliases and the cached-detail
    identities each reconcile independently.  The signed difference is a
    timing residual, never an unclassified asset.
    """

    bj = _require_active_a_share_account_session(snapshot)
    asset = snapshot["asset"]
    if str(asset.get("trading_date") or "") != bj.strftime("%Y%m%d"):
        raise ValueError("cached detail trading date does not match snapshot date")
    if abs(marked_equity - reported_total) <= 0.01:
        raise ValueError("ACCOUNT summary is already exact")
    for field in ("total_debit", "buy_wait_money", "sell_wait_money"):
        if _number(asset.get(field), f"asset.{field}") != 0.0:
            raise ValueError("cached detail path has debt or settlement balance")
    for field in ("net_asset", "entrust_asset"):
        if abs(_number(asset.get(field), f"asset.{field}") - reported_total) > 0.01:
            raise ValueError(f"asset.{field} does not match reported total asset")

    orders = snapshot.get("orders")
    trades = snapshot.get("trades")
    if not isinstance(orders, list) or not isinstance(trades, list):
        raise ValueError("cached detail path requires order/trade arrays")
    if trades:
        raise ValueError("cached detail path cannot hide a current-client trade transition")

    positions = snapshot.get("positions")
    if not isinstance(positions, list) or not positions:
        raise ValueError("cached detail path requires nonempty positions")
    position_market_value = 0.0
    position_cost_sum = 0.0
    position_profit_sum = 0.0
    for index, row in enumerate(positions):
        if not isinstance(row, dict):
            raise ValueError(f"positions[{index}] must be an object")
        if str(row.get("trading_day") or "") != bj.strftime("%Y%m%d"):
            raise ValueError("cached detail position trading day does not match snapshot date")
        market = _number(row.get("market_value"), f"positions[{index}].market_value")
        cost = _number(row.get("position_cost"), f"positions[{index}].position_cost")
        profit = _number(
            row.get("position_profit"),
            f"positions[{index}].position_profit",
            nonnegative=False,
        )
        if abs((market - cost) - profit) > 0.01:
            raise ValueError(f"cached detail cost/P&L identity failed for positions[{index}]")
        position_market_value += market
        position_cost_sum += cost
        position_profit_sum += profit

    category_sum = sum(
        _number(asset.get(field), f"asset.{field}")
        for field in (
            "stock_value",
            "fund_value",
            "loan_value",
            "repurchase_value",
            "gold_value",
        )
    )
    if abs(category_sum - position_market_value) > 0.01:
        raise ValueError("cached asset categories do not match POSITION detail")
    detail_residual = account_market_value - position_market_value
    implied_total_market_value = reported_total - available_cash - frozen_cash

    order_freeze_facts = None
    if orders:
        open_notional = 0.0
        open_rows = []
        cancelled_rows = []
        for index, order in enumerate(orders):
            if not isinstance(order, dict):
                raise ValueError(f"orders[{index}] must be an object")
            if int(_number(order.get("offset_flag"), f"orders[{index}].offset_flag")) != 48:
                raise ValueError("cached detail path supports only open BUY freezes")
            remaining = _number(
                order.get("remaining_volume"), f"orders[{index}].remaining_volume"
            )
            price = _number(order.get("price"), f"orders[{index}].price")
            traded = _number(
                order.get("traded_volume"), f"orders[{index}].traded_volume"
            )
            cancelled = _number(
                order.get("cancelled_volume"), f"orders[{index}].cancelled_volume"
            )
            order_volume = _number(
                order.get("order_volume", remaining),
                f"orders[{index}].order_volume",
            )
            if traded == 0.0 and order_volume > 0.0 and cancelled == order_volume:
                cancelled_rows.append({
                    "stock_code": str(order.get("stock_code") or "").strip().upper(),
                    "order_volume": int(order_volume)
                    if order_volume.is_integer()
                    else order_volume,
                    "cancelled_volume": int(cancelled)
                    if cancelled.is_integer()
                    else cancelled,
                })
                continue
            if remaining <= 0.0 or price <= 0.0 or traded != 0.0 or cancelled != 0.0:
                raise ValueError("cached detail path order is not wholly open and unfilled")
            notional = remaining * price
            open_notional += notional
            open_rows.append({
                "stock_code": str(order.get("stock_code") or "").strip().upper(),
                "remaining_volume": int(remaining) if remaining.is_integer() else remaining,
                "limit_price": round(price, 4),
                "open_notional": round(notional, 2),
            })
        if not open_rows:
            raise ValueError("cached detail path has no active BUY freeze")
        fee_reserve = frozen_cash - open_notional
        max_fee_reserve = max(10.0, open_notional * 0.001)
        if fee_reserve < -0.01 or fee_reserve > max_fee_reserve:
            raise ValueError("frozen cash does not reconcile open BUY notional and fee reserve")
        order_freeze_facts = {
            "open_buy_orders": sorted(open_rows, key=lambda row: row["stock_code"]),
            "terminal_cancelled_orders": sorted(
                cancelled_rows, key=lambda row: row["stock_code"]
            ),
            "open_buy_notional": round(open_notional, 2),
            "frozen_cash": round(frozen_cash, 4),
            "fee_reserve": round(fee_reserve, 4),
        }
        canonical_market_value = implied_total_market_value
        classification_status = (
            ASSET_IDENTITY_QMT_INTRADAY_ACTIVE_ORDER_DETAIL_MARK_TIMING
        )
    else:
        if abs(detail_residual) <= 0.01:
            raise ValueError("ACCOUNT and POSITION detail have no timing residual")
        if abs(marked_equity - reported_total) > 1.0:
            raise ValueError(
                "ACCOUNT summary rounding residual exceeds one yuan without an open order"
            )
        low_mark = min(account_market_value, position_market_value)
        high_mark = max(account_market_value, position_market_value)
        if not low_mark - 0.01 <= implied_total_market_value <= high_mark + 0.01:
            raise ValueError(
                "reported total implies market value outside ACCOUNT/POSITION mark interval"
            )
        canonical_market_value = account_market_value
        classification_status = (
            ASSET_IDENTITY_QMT_INTRADAY_ACCOUNT_SUMMARY_DETAIL_MARK_TIMING
        )
    canonical_detail_residual = canonical_market_value - position_market_value
    if abs(canonical_detail_residual) <= 0.01:
        raise ValueError("reported total has no distinct live mark versus cached detail")

    reconciliation = snapshot.get("account_reconciliation")
    if not isinstance(reconciliation, dict):
        raise ValueError("cached detail path has no reconciliation object")
    reconciled_account = _number(
        reconciliation.get("account_market_value"),
        "account_reconciliation.account_market_value",
    )
    reconciled_position = _number(
        reconciliation.get("position_market_value_sum"),
        "account_reconciliation.position_market_value_sum",
    )
    legacy_gap = _number(
        reconciliation.get("unclassified_invested_asset"),
        "account_reconciliation.unclassified_invested_asset",
        nonnegative=False,
    )
    if abs(reconciled_account - account_market_value) > 0.01:
        raise ValueError("cached detail account market value does not reconcile")
    if abs(reconciled_position - position_market_value) > 0.01:
        raise ValueError("cached detail POSITION market value does not reconcile")
    if abs(legacy_gap - detail_residual) > 0.01:
        raise ValueError("legacy signed account-position gap does not reconcile")
    explicit_gap = reconciliation.get("account_position_valuation_timing_residual")
    if explicit_gap is not None and abs(
        _number(
            explicit_gap,
            "account_reconciliation.account_position_valuation_timing_residual",
            nonnegative=False,
        )
        - detail_residual
    ) > 0.01:
        raise ValueError("explicit account-position timing residual does not reconcile")

    optional_checks = {
        "available_plus_frozen_plus_market_value": marked_equity,
        "available_plus_frozen_plus_market_value_minus_total_asset": (
            marked_equity - reported_total
        ),
        "position_cost_sum": position_cost_sum,
        "position_profit_sum": position_profit_sum,
        "asset_category_market_value_sum": category_sum,
    }
    for field, expected in optional_checks.items():
        if field not in reconciliation:
            raise ValueError(f"cached detail path is missing {field}")
        actual = _number(
            reconciliation.get(field),
            f"account_reconciliation.{field}",
            nonnegative=field not in {
                "available_plus_frozen_plus_market_value_minus_total_asset",
                "position_profit_sum",
            },
        )
        if abs(actual - expected) > 0.01:
            raise ValueError(f"cached detail path {field} does not reconcile")

    return {
        "classification_status": classification_status,
        "account_market_value": round(account_market_value, 2),
        "canonical_market_value": round(canonical_market_value, 2),
        "position_detail_market_value": round(position_market_value, 2),
        "legacy_account_position_gap": round(detail_residual, 2),
        "account_position_valuation_timing_residual": round(
            canonical_detail_residual, 2
        ),
        "account_summary_rounding_residual": round(reported_total - marked_equity, 2),
        "reported_total_implied_market_value": round(
            implied_total_market_value, 2
        ),
        "position_cost_sum": round(position_cost_sum, 2),
        "position_profit_sum": round(position_profit_sum, 2),
        "asset_category_market_value_sum": round(category_sum, 2),
        "current_client_orders": len(orders),
        "current_client_trades": len(trades),
        "open_order_freeze_reconciliation": order_freeze_facts,
    }


def asset_reconciliation_facts(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return a strict, field-derived STOCK-account equity reconciliation.

    QMT documents m_dAvailable as available cash and m_dBalance as total
    assets.  During the 2026-08-26 close-out sample, however, m_dBalance was
    still on aggregate position cost while available cash and every position
    market value had refreshed.  That state is accepted only when position
    cost, position P&L, account P&L, asset categories, and both QMT total-asset
    aliases all independently reconcile.  Any unexplained gap still fails
    closed.
    """

    asset = snapshot.get("asset")
    positions = snapshot.get("positions")
    if not isinstance(asset, dict) or not isinstance(positions, list):
        raise ValueError("asset and positions are required for reconciliation")

    available_cash = _number(asset.get("cash"), "asset.cash")
    frozen_cash = _number(asset.get("frozen_cash"), "asset.frozen_cash")
    market_value = _number(asset.get("market_value"), "asset.market_value")
    reported_total = _number(asset.get("total_asset"), "asset.total_asset")
    marked_equity = available_cash + frozen_cash + market_value
    reported_delta = marked_equity - reported_total

    canonical_equity = marked_equity
    transition_facts = None
    buy_transition_facts = None
    post_close_facts = None
    account_summary_detail_facts = None
    post_fill_facts = None
    if abs(reported_delta) <= 0.01:
        status = ASSET_IDENTITY_EXACT
    else:
        try:
            account_summary_detail_facts = _intraday_account_summary_cached_detail_facts(
                snapshot,
                available_cash=available_cash,
                frozen_cash=frozen_cash,
                account_market_value=market_value,
                marked_equity=marked_equity,
                reported_total=reported_total,
            )
        except ValueError:
            account_summary_detail_facts = None
        if account_summary_detail_facts is not None:
            status = account_summary_detail_facts["classification_status"]
            canonical_equity = reported_total
            return {
                "status": status,
                "available_cash": round(available_cash, 2),
                "frozen_cash": round(frozen_cash, 2),
                "cash_total": round(available_cash + frozen_cash, 2),
                "market_value": account_summary_detail_facts[
                    "canonical_market_value"
                ],
                "equity": round(canonical_equity, 2),
                "component_marked_equity": round(marked_equity, 2),
                "reported_total_asset": round(reported_total, 2),
                "reported_total_asset_residual": round(
                    reported_total - marked_equity, 2
                ),
                "intraday_full_sale_reconciliation": None,
                "intraday_buy_reconciliation": None,
                "post_close_formal_mark_reconciliation": None,
                "intraday_post_fill_reconciliation": None,
                "intraday_account_summary_detail_mark_reconciliation": (
                    account_summary_detail_facts
                ),
            }
        try:
            post_fill_facts = _intraday_post_fill_timing_facts(
                snapshot,
                available_cash=available_cash,
                frozen_cash=frozen_cash,
                account_market_value=market_value,
                reported_total=reported_total,
            )
        except ValueError:
            post_fill_facts = None
        if post_fill_facts is not None:
            return {
                "status": post_fill_facts["classification_status"],
                "available_cash": round(available_cash, 2),
                "frozen_cash": round(frozen_cash, 2),
                "cash_total": round(available_cash + frozen_cash, 2),
                "market_value": post_fill_facts["canonical_market_value"],
                "equity": round(reported_total, 2),
                "component_marked_equity": round(marked_equity, 2),
                "position_detail_marked_equity": post_fill_facts[
                    "position_detail_marked_equity"
                ],
                "reported_total_asset": round(reported_total, 2),
                "reported_total_asset_residual": round(
                    reported_total - marked_equity, 2
                ),
                "intraday_full_sale_reconciliation": None,
                "intraday_buy_reconciliation": post_fill_facts[
                    "intraday_buy_reconciliation"
                ],
                "post_close_formal_mark_reconciliation": None,
                "intraday_post_fill_reconciliation": post_fill_facts,
                "intraday_account_summary_detail_mark_reconciliation": None,
            }
        total_debit = _number(asset.get("total_debit"), "asset.total_debit")
        buy_wait = _number(asset.get("buy_wait_money"), "asset.buy_wait_money")
        sell_wait = _number(asset.get("sell_wait_money"), "asset.sell_wait_money")
        net_asset = _number(asset.get("net_asset"), "asset.net_asset")
        entrust_asset = _number(asset.get("entrust_asset"), "asset.entrust_asset")
        account_profit = _optional_number(
            asset.get("position_profit"), "asset.position_profit"
        )
        if account_profit is None:
            raise ValueError("unexplained asset identity gap: account P&L missing")

        position_cost_sum = 0.0
        position_profit_sum = 0.0
        for index, row in enumerate(positions):
            if not isinstance(row, dict):
                raise ValueError(f"positions[{index}] must be an object")
            market = _number(
                row.get("market_value"), f"positions[{index}].market_value"
            )
            cost = _optional_number(
                row.get("position_cost"), f"positions[{index}].position_cost"
            )
            profit = _optional_number(
                row.get("position_profit"), f"positions[{index}].position_profit"
            )
            if cost is None or profit is None:
                raise ValueError(
                    "unexplained asset identity gap: position cost/P&L missing"
                )
            if abs((market - cost) - profit) > 0.01:
                raise ValueError(
                    f"position cost/P&L identity failed for positions[{index}]"
                )
            position_cost_sum += cost
            position_profit_sum += profit

        category_fields = (
            "stock_value",
            "fund_value",
            "loan_value",
            "repurchase_value",
            "gold_value",
        )
        category_sum = sum(
            _number(asset.get(field), f"asset.{field}") for field in category_fields
        )
        # QMT ACCOUNT totals are two-decimal values while aggregate position
        # cost/P&L can retain sub-cent floating residuals.  One yuan is the
        # maximum permitted normalization tolerance; the 15:02 sample is 0.08.
        rounding_tolerance = 1.0
        if total_debit != 0.0 or buy_wait != 0.0 or sell_wait != 0.0:
            raise ValueError("unsupported debt or settlement balance in asset gap")
        if abs(net_asset - reported_total) > 0.01:
            raise ValueError("net asset does not match reported total asset")
        if abs(entrust_asset - reported_total) > 0.01:
            raise ValueError("entrust asset does not match reported total asset")
        if abs(category_sum - market_value) > 0.01:
            raise ValueError("asset category market-value identity failed")
        if abs(position_profit_sum - account_profit) > 0.01:
            raise ValueError("account and position P&L do not reconcile")
        pnl_match = abs(reported_delta - account_profit) <= rounding_tolerance
        cost_match = (
            abs((available_cash + frozen_cash + position_cost_sum) - reported_total)
            <= rounding_tolerance
        )
        if pnl_match and cost_match:
            status = ASSET_IDENTITY_QMT_COST_BASIS
        else:
            try:
                transition_facts = _intraday_full_sale_facts(
                    snapshot,
                    available_cash=available_cash,
                    market_value=market_value,
                    marked_equity=marked_equity,
                    reported_total=reported_total,
                )
            except ValueError as sale_exc:
                try:
                    buy_transition_facts = _intraday_buy_facts(
                        snapshot,
                        marked_equity=marked_equity,
                        reported_total=reported_total,
                    )
                except ValueError as buy_exc:
                    try:
                        post_close_facts = _post_close_formal_mark_facts(
                            snapshot,
                            available_cash=available_cash,
                            frozen_cash=frozen_cash,
                            market_value=market_value,
                            marked_equity=marked_equity,
                            reported_total=reported_total,
                        )
                    except ValueError as close_exc:
                        mismatch = "P&L mismatch" if not pnl_match else "cost-basis mismatch"
                        raise ValueError(
                            "unexplained asset identity gap: "
                            f"{mismatch}; sale path: {sale_exc}; "
                            f"buy path: {buy_exc}; post-close path: {close_exc}"
                        ) from close_exc
            status = (
                ASSET_IDENTITY_QMT_POST_CLOSE_FORMAL_MARKS
                if post_close_facts is not None
                else ASSET_IDENTITY_QMT_INTRADAY_DETAIL_MARK_TIMING
            )
            # m_dBalance is the live broker total in this narrow path; the
            # ACCOUNT/POSITION market-value fields are the proven cached mark.
            canonical_equity = reported_total

    return {
        "status": status,
        "available_cash": round(available_cash, 2),
        "frozen_cash": round(frozen_cash, 2),
        "cash_total": round(available_cash + frozen_cash, 2),
        "market_value": round(market_value, 2),
        "equity": round(canonical_equity, 2),
        "component_marked_equity": round(marked_equity, 2),
        "reported_total_asset": round(reported_total, 2),
        "reported_total_asset_residual": round(reported_total - marked_equity, 2),
        "intraday_full_sale_reconciliation": transition_facts,
        "intraday_buy_reconciliation": buy_transition_facts,
        "post_close_formal_mark_reconciliation": post_close_facts,
        "intraday_post_fill_reconciliation": post_fill_facts,
        "intraday_account_summary_detail_mark_reconciliation": (
            account_summary_detail_facts
        ),
    }


def validate_snapshot(
    snapshot: dict[str, Any], *, now: datetime | None = None, max_age_seconds: int = 300
) -> list[str]:
    if snapshot.get("schema") != EXPECTED_SCHEMA:
        raise ValueError("unexpected QMT snapshot schema")
    if snapshot.get("exporter_version") not in EXPECTED_EXPORTER_VERSIONS:
        raise ValueError("unexpected QMT exporter version")
    if snapshot.get("source") != "full QMT built-in query-only API":
        raise ValueError("unexpected QMT snapshot source")
    safety = snapshot.get("safety") or {}
    if safety.get("mode") != "QUERY_ONLY":
        raise ValueError("snapshot is not marked QUERY_ONLY")
    if safety.get("api_allowlist") not in (
        ["get_trade_detail_data"],
        ["get_history_trade_detail_data", "get_trade_detail_data"],
        [
            "ContextInfo.get_tradedatafromerds",
            "get_history_trade_detail_data",
            "get_trade_detail_data",
        ],
    ):
        raise ValueError("unexpected QMT API allowlist")
    if safety.get("account_id_persisted") is not False:
        raise ValueError("account persistence safety flag is invalid")
    if not snapshot.get("account_id_masked") or not set(
        str(snapshot["account_id_masked"])
    ).intersection({"*"}):
        raise ValueError("account id is not masked")

    persisted_keys = set(_walk_keys(snapshot))
    leaked = FORBIDDEN_PERSISTED_KEYS.intersection(persisted_keys)
    if leaked:
        raise ValueError(f"forbidden account field persisted: {sorted(leaked)}")

    queried_at = _parse_time(str(snapshot.get("queried_at_bj", "")))
    current = now or datetime.now().astimezone()
    age = current.astimezone(timezone.utc) - queried_at.astimezone(timezone.utc)
    if age < timedelta(seconds=-30):
        raise ValueError("snapshot timestamp is in the future")
    if age > timedelta(seconds=max_age_seconds):
        raise ValueError(
            f"snapshot is stale: {int(age.total_seconds())}s > {max_age_seconds}s"
        )

    asset = snapshot.get("asset")
    if not isinstance(asset, dict):
        raise ValueError("asset must be an object")
    for field in ("cash", "frozen_cash", "market_value", "total_asset"):
        _number(asset.get(field), f"asset.{field}")
    if "登录成功" not in str(asset.get("status") or ""):
        raise ValueError("QMT account is not logged in")

    positions = snapshot.get("positions")
    orders = snapshot.get("orders")
    trades = snapshot.get("trades")
    if not isinstance(positions, list) or not isinstance(orders, list) or not isinstance(trades, list):
        raise ValueError("positions/orders/trades must be arrays")
    for name in ("historical_orders", "historical_trades"):
        value = snapshot.get(name, [])
        if not isinstance(value, list):
            raise ValueError(f"{name} must be an array")
    reconciliation = snapshot.get("account_reconciliation")
    if not isinstance(reconciliation, dict):
        raise ValueError("account_reconciliation must be an object")

    warnings: list[str] = list(snapshot.get("query_warnings") or [])
    seen_codes: set[str] = set()
    position_market_value = 0.0
    position_instrument_value = 0.0
    instrument_value_complete = True
    for index, row in enumerate(positions):
        if not isinstance(row, dict):
            raise ValueError(f"positions[{index}] must be an object")
        code = str(row.get("stock_code") or "")
        if not code or "." not in code:
            raise ValueError(f"positions[{index}].stock_code is invalid")
        if code in seen_codes:
            raise ValueError(f"duplicate position: {code}")
        seen_codes.add(code)
        volume = _number(row.get("volume"), f"positions[{index}].volume")
        available = _number(
            row.get("can_use_volume"), f"positions[{index}].can_use_volume"
        )
        if available > volume:
            raise ValueError(f"available volume exceeds position volume for {code}")
        market_value = row.get("market_value")
        if market_value is not None:
            position_market_value += _number(
                market_value, f"positions[{index}].market_value"
            )
        instrument_value = row.get("instrument_value")
        if instrument_value is None:
            instrument_value_complete = False
        else:
            position_instrument_value += _number(
                instrument_value, f"positions[{index}].instrument_value"
            )

    account_market_value = float(asset["market_value"])
    asset_facts = asset_reconciliation_facts(snapshot)
    if asset_facts["status"] == ASSET_IDENTITY_QMT_COST_BASIS:
        warnings.append(
            "QMT intraday reported total asset retained position-cost basis; "
            "canonical mark-to-market equity was derived from available cash, "
            "frozen cash, and reconciled market value"
        )
    elif asset_facts["status"] == ASSET_IDENTITY_QMT_INTRADAY_DETAIL_MARK_TIMING:
        warnings.append(
            "QMT intraday ACCOUNT total moved while ACCOUNT/POSITION detail marks "
            "remained cached; a fully reconciled same-day trade transition proved the narrow "
            "timing-residual path and canonical equity retained the broker total"
        )
    elif asset_facts["status"] == (
        ASSET_IDENTITY_QMT_INTRADAY_ACCOUNT_SUMMARY_DETAIL_MARK_TIMING
    ):
        warnings.append(
            "QMT intraday ACCOUNT summary refreshed while POSITION and asset-category "
            "detail remained on one internally reconciled cached mark; the signed "
            "account-position difference is a valuation-timing residual, not an asset"
        )
    elif asset_facts["status"] == (
        ASSET_IDENTITY_QMT_INTRADAY_ACTIVE_ORDER_DETAIL_MARK_TIMING
    ):
        warnings.append(
            "QMT intraday open BUY freezes reconcile exactly while reported total "
            "implies a newer market value than cached ACCOUNT/POSITION detail; the "
            "signed difference is a valuation-timing residual, not an asset"
        )
    elif asset_facts["status"] == (
        ASSET_IDENTITY_QMT_INTRADAY_POST_FILL_DETAIL_MARK_TIMING
    ):
        warnings.append(
            "QMT same-session BUY order, trade, cash/frozen funds, known-position "
            "quantity and T+1/on-road changes reconcile to the previously accepted "
            "open-order baseline; the continuous signed total-versus-position-detail "
            "difference is a valuation-timing residual, not an asset"
        )
    elif asset_facts["status"] == ASSET_IDENTITY_QMT_POST_CLOSE_FORMAL_MARKS:
        warnings.append(
            "QMT post-close ACCOUNT total exactly reconciled to complete same-day "
            "Tencent formal-close marks while POSITION detail values remained cached; "
            "canonical equity retained the broker total"
        )
    tolerance = max(1.0, account_market_value * 0.001)
    if abs(position_market_value - account_market_value) > tolerance:
        warnings.append(
            "position market-value sum differs from account market value by "
            f"{position_market_value - account_market_value:.2f}"
        )
    if instrument_value_complete and abs(
        position_instrument_value - account_market_value
    ) > tolerance:
        warnings.append(
            "position instrument-value sum differs from account market value by "
            f"{position_instrument_value - account_market_value:.2f}"
        )
    reconciled_account_mv = _number(
        reconciliation.get("account_market_value"),
        "account_reconciliation.account_market_value",
    )
    reconciled_position_mv = _number(
        reconciliation.get("position_market_value_sum"),
        "account_reconciliation.position_market_value_sum",
    )
    unclassified = _number(
        reconciliation.get("unclassified_invested_asset"),
        "account_reconciliation.unclassified_invested_asset",
        nonnegative=False,
    )
    delta = _number(
        reconciliation.get("cash_plus_market_value_minus_total_asset"),
        "account_reconciliation.cash_plus_market_value_minus_total_asset",
        nonnegative=False,
    )
    if abs(reconciled_account_mv - account_market_value) > 0.01:
        raise ValueError("reconciled account market value does not match asset")
    if abs(reconciled_position_mv - position_market_value) > 0.01:
        raise ValueError("reconciled position market value does not match positions")
    if abs(account_market_value - reconciled_position_mv - unclassified) > 0.01:
        raise ValueError("unclassified invested asset reconciliation failed")
    legacy_delta = (
        asset_facts["available_cash"]
        + account_market_value
        - asset_facts["reported_total_asset"]
    )
    if abs(delta - legacy_delta) > 0.01:
        raise ValueError("reconciled asset identity delta does not match fields")

    optional_reconciliation = {
        "available_plus_frozen_plus_market_value": asset_facts[
            "component_marked_equity"
        ],
        "available_plus_frozen_plus_market_value_minus_total_asset": (
            asset_facts["component_marked_equity"]
            - asset_facts["reported_total_asset"]
        ),
        "position_cost_sum": sum(
            _optional_number(
                row.get("position_cost"), f"positions[{index}].position_cost"
            )
            or 0.0
            for index, row in enumerate(positions)
        ),
        "position_profit_sum": sum(
            _optional_number(
                row.get("position_profit"), f"positions[{index}].position_profit"
            )
            or 0.0
            for index, row in enumerate(positions)
        ),
        "account_position_profit": _optional_number(
            asset.get("position_profit"), "asset.position_profit"
        )
        or 0.0,
        "asset_category_market_value_sum": sum(
            _optional_number(asset.get(field), f"asset.{field}") or 0.0
            for field in (
                "stock_value",
                "fund_value",
                "loan_value",
                "repurchase_value",
                "gold_value",
            )
        ),
    }
    for field, expected in optional_reconciliation.items():
        if field in reconciliation:
            observed = _number(
                reconciliation.get(field),
                f"account_reconciliation.{field}",
                nonnegative=False,
            )
            if abs(observed - expected) > 0.01:
                raise ValueError(f"account_reconciliation.{field} is inconsistent")
    return warnings


def accept_snapshot(
    input_path: Path,
    archive_dir: Path,
    latest: Path,
    *,
    now: datetime | None = None,
    max_age_seconds: int = 300,
    snapshot_override: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], Path]:
    snapshot = (
        json.loads(json.dumps(snapshot_override, ensure_ascii=False))
        if snapshot_override is not None
        else json.loads(input_path.read_text(encoding="utf-8"))
    )
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a JSON object")
    accepted_at = now or datetime.now().astimezone()
    warnings = validate_snapshot(
        snapshot, now=accepted_at, max_age_seconds=max_age_seconds
    )
    asset_facts = asset_reconciliation_facts(snapshot)
    snapshot["acceptance"] = {
        "status": "ACCEPTED",
        "accepted_at_bj": accepted_at.isoformat(timespec="seconds"),
        "warnings": warnings,
        "asset_reconciliation": asset_facts,
    }
    queried_at = _parse_time(snapshot["queried_at_bj"])
    stamp = queried_at.strftime("%Y-%m-%d_%H%M%S")
    archive = archive_dir.resolve() / f"{stamp}_qmt_builtin.json"
    _write_json_atomic(archive, snapshot)
    _write_json_atomic(latest.resolve(), snapshot)
    return snapshot, archive


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        default=str(ROOT / "state/qmt_bridge/incoming/qmt_builtin_snapshot.json"),
    )
    parser.add_argument(
        "--archive-dir", default=str(ROOT / "state/qmt_readonly_snapshots")
    )
    parser.add_argument(
        "--latest", default=str(ROOT / "state/qmt_builtin_readonly_latest.json")
    )
    parser.add_argument("--max-age-seconds", type=int, default=300)
    args = parser.parse_args()

    input_path = Path(args.input).resolve()
    latest = Path(args.latest).resolve()
    snapshot, archive = accept_snapshot(
        input_path,
        Path(args.archive_dir),
        latest,
        max_age_seconds=args.max_age_seconds,
    )
    warnings = (snapshot.get("acceptance") or {}).get("warnings", [])
    print(
        json.dumps(
            {
                "status": "QMT_BUILTIN_SNAPSHOT_ACCEPTED",
                "account_id_masked": snapshot["account_id_masked"],
                "positions": len(snapshot["positions"]),
                "orders": len(snapshot["orders"]),
                "trades": len(snapshot["trades"]),
                "historical_orders": len(snapshot.get("historical_orders", [])),
                "historical_trades": len(snapshot.get("historical_trades", [])),
                "warnings": warnings,
                "archive": str(archive),
                "latest": str(latest),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
