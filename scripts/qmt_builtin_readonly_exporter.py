# -*- coding: utf-8 -*-
"""QMT built-in strategy that exports a query-only broker snapshot.

This file is designed for the Python 3.6 runtime embedded in the full QMT
client. QMT injects both ``account`` and ``get_trade_detail_data`` when the
strategy is started from the strategy-trading screen with an account selected.
"""

from __future__ import print_function

import datetime
import json
import math
import os
import time


SCHEMA = "kat_ashare.qmt_builtin_readonly_snapshot.v1"
EXPORTER_VERSION = "2026-08-28.7"
DEFAULT_OUTPUT = os.path.abspath(os.path.join(
    os.getcwd(), "state", "qmt_bridge", "incoming", "qmt_builtin_snapshot.json"
))
OUTPUT_PATH = os.environ.get("KAT_QMT_BRIDGE_OUTPUT", DEFAULT_OUTPUT)
MIN_EXPORT_INTERVAL_SECONDS = 20.0
TIMER_INTERVAL = "60nSecond"
TIMER_START_TIME = "2000-01-01 00:00:00"

_last_export_monotonic = 0.0


def _safe_scalar(value):
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, bytes):
        for encoding in ("utf-8", "gb18030"):
            try:
                return value.decode(encoding)
            except Exception:
                pass
        return value.decode("utf-8", "replace")
    return str(value)


def _pick(obj, names, default=None):
    for name in names:
        try:
            value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name)
        except Exception:
            continue
        if value is not None:
            return _safe_scalar(value)
    return default


def _masked_account(account_id):
    text = str(account_id or "")
    if len(text) <= 4:
        return "*" * len(text)
    return "*" * (len(text) - 4) + text[-4:]


def _exchange_suffix(exchange_id):
    value = str(exchange_id or "").strip().upper()
    aliases = {
        "SH": "SH",
        "SHA": "SH",
        "SHO": "SH",
        "SSE": "SH",
        "XSHG": "SH",
        "SZ": "SZ",
        "SZA": "SZ",
        "SZO": "SZ",
        "SZE": "SZ",
        "XSHE": "SZ",
        "BJ": "BJ",
        "BSE": "BJ",
    }
    return aliases.get(value, value)


def _stock_code(obj):
    instrument = str(_pick(obj, ("m_strInstrumentID",), "") or "").strip()
    if "." in instrument:
        return instrument.upper()
    suffix = _exchange_suffix(_pick(obj, ("m_strExchangeID",), ""))
    return instrument + ("." + suffix if suffix else "")


def _account_row(obj):
    return {
        "cash": _pick(obj, ("m_dAvailable",)),
        "frozen_cash": _pick(obj, ("m_dFrozenCash",)),
        "market_value": _pick(obj, ("m_dInstrumentValue", "m_dMarketValue")),
        "total_asset": _pick(obj, ("m_dBalance",)),
        "net_asset": _pick(obj, ("m_dAssureAsset",)),
        "total_debit": _pick(obj, ("m_dTotalDebit", "m_dTotalDebt")),
        "fetch_balance": _pick(obj, ("m_dFetchBalance",)),
        "position_profit": _pick(obj, ("m_dPositionProfit",)),
        "stock_value": _pick(obj, ("m_dStockValue",)),
        "fund_value": _pick(obj, ("m_dFundValue",)),
        "repurchase_value": _pick(obj, ("m_dRepurchaseValue",)),
        "loan_value": _pick(obj, ("m_dLoanValue",)),
        "gold_value": _pick(obj, ("m_dGoldValue",)),
        "long_value": _pick(obj, ("m_dLongValue",)),
        "short_value": _pick(obj, ("m_dShortValue",)),
        "net_value": _pick(obj, ("m_dNetValue",)),
        "entrust_asset": _pick(obj, ("m_dEntrustAsset",)),
        "buy_wait_money": _pick(obj, ("m_dBuyWaitMoney",)),
        "sell_wait_money": _pick(obj, ("m_dSellWaitMoney",)),
        "trading_date": _pick(obj, ("m_strTradingDate",)),
        "status": _pick(obj, ("m_strStatus",)),
        "money_type": _pick(obj, ("m_strMoneyType",)),
    }


def _position_row(obj):
    return {
        "stock_code": _stock_code(obj),
        "stock_name": _pick(obj, ("m_strInstrumentName",)),
        "volume": _pick(obj, ("m_nVolume",), 0),
        "can_use_volume": _pick(obj, ("m_nCanUseVolume",), 0),
        "open_price": _pick(obj, ("m_dOpenPrice",)),
        "avg_price": _pick(obj, ("m_dOpenPrice", "m_dAvgOpenPrice")),
        "last_price": _pick(obj, ("m_dLastPrice", "m_dSettlementPrice")),
        "market_value": _pick(obj, ("m_dMarketValue", "m_dInstrumentValue")),
        "instrument_value": _pick(obj, ("m_dInstrumentValue",)),
        "position_cost": _pick(obj, ("m_dPositionCost",)),
        "total_cost": _pick(obj, ("m_dTotalCost",)),
        "single_cost": _pick(obj, ("m_dSingleCost",)),
        "float_profit": _pick(obj, ("m_dFloatProfit",)),
        "position_profit": _pick(obj, ("m_dPositionProfit", "m_dFloatProfit")),
        "profit_rate": _pick(obj, ("m_dProfitRate",)),
        "frozen_volume": _pick(obj, ("m_nFrozenVolume",), 0),
        "on_road_volume": _pick(obj, ("m_nOnRoadVolume",), 0),
        "yesterday_volume": _pick(obj, ("m_nYesterdayVolume",), 0),
        "trading_day": _pick(obj, ("m_strTradingDay",)),
    }


def _order_row(obj):
    return {
        "stock_code": _stock_code(obj),
        "stock_name": _pick(obj, ("m_strInstrumentName",)),
        "order_ref": _pick(obj, ("m_strOrderRef", "m_nRef")),
        "order_sysid": _pick(obj, ("m_strOrderSysID",)),
        "insert_date": _pick(obj, ("m_strInsertDate",)),
        "insert_time": _pick(obj, ("m_strInsertTime",)),
        "offset_flag": _pick(obj, ("m_nOffsetFlag",)),
        "order_price_type": _pick(obj, ("m_nOrderPriceType",)),
        "price": _pick(obj, ("m_dLimitPrice",)),
        "order_volume": _pick(obj, ("m_nVolumeTotalOriginal",), 0),
        "traded_volume": _pick(obj, ("m_nVolumeTraded",), 0),
        "remaining_volume": _pick(obj, ("m_nVolumeTotal",), 0),
        "traded_price": _pick(obj, ("m_dTradedPrice",)),
        "traded_amount": _pick(obj, ("m_dTradeAmount",)),
        "cancelled_volume": _pick(obj, ("m_dCancelAmount",), 0),
        "order_status": _pick(obj, ("m_nOrderStatus",)),
        "submit_status": _pick(obj, ("m_nOrderSubmitStatus",)),
        "status_msg": _pick(obj, ("m_strErrorMsg", "m_strCancelInfo")),
        "side_text": _pick(obj, ("m_strOptName",)),
        "remark": _pick(obj, ("m_strRemark",)),
    }


def _deal_row(obj):
    return {
        "stock_code": _stock_code(obj),
        "stock_name": _pick(obj, ("m_strInstrumentName",)),
        "trade_id": _pick(obj, ("m_strTradeID",)),
        "order_ref": _pick(obj, ("m_strOrderRef", "m_nRef")),
        "order_sysid": _pick(obj, ("m_strOrderSysID",)),
        "trade_date": _pick(obj, ("m_strTradeDate",)),
        "trade_time": _pick(obj, ("m_strTradeTime",)),
        "offset_flag": _pick(obj, ("m_nOffsetFlag",)),
        "price": _pick(obj, ("m_dPrice",)),
        "volume": _pick(obj, ("m_nVolume",), 0),
        "amount": _pick(obj, ("m_dTradeAmount",)),
        "commission": _pick(obj, ("m_dCommission", "m_dComission")),
        "side_text": _pick(obj, ("m_strOptName",)),
        "remark": _pick(obj, ("m_strRemark",)),
    }


def _flatten_history_batches(batches):
    rows = []
    for batch in list(batches or []):
        if isinstance(batch, (tuple, list)) and len(batch) == 2:
            payload = batch[1]
            if isinstance(payload, (tuple, list)):
                rows.extend(payload)
                continue
        rows.append(batch)
    return rows


def _collect_erds_trade_objects(value, orders, deals, root_meta, depth=0):
    if depth > 10 or value is None:
        return
    if depth == 0:
        root_meta["type"] = value.__class__.__name__
        if isinstance(value, dict):
            root_meta["keys"] = sorted(str(key) for key in value.keys())[:50]

    trade_id = _pick(value, ("m_strTradeID",))
    deal_price = _pick(value, ("m_dPrice",))
    order_volume = _pick(value, ("m_nVolumeTotalOriginal",))
    order_ref = _pick(value, ("m_strOrderRef", "m_nRef"))
    if trade_id is not None and deal_price is not None:
        deals.append(value)
        return
    if order_ref is not None and order_volume is not None:
        orders.append(value)
        return

    if isinstance(value, dict):
        for child in value.values():
            _collect_erds_trade_objects(child, orders, deals, root_meta, depth + 1)
    elif isinstance(value, (tuple, list)):
        for child in value:
            _collect_erds_trade_objects(child, orders, deals, root_meta, depth + 1)


def _build_snapshot(
    query, account_id, now=None, history_query=None, erds_history_query=None
):
    accounts = list(query(account_id, "STOCK", "ACCOUNT") or [])
    if not accounts:
        raise RuntimeError("QMT returned no ACCOUNT row; account may be offline")

    positions = list(query(account_id, "STOCK", "POSITION") or [])
    orders = list(query(account_id, "STOCK", "ORDER") or [])
    deals = list(query(account_id, "STOCK", "DEAL") or [])
    queried_at = now or datetime.datetime.now().astimezone()

    warnings = []
    if len(accounts) != 1:
        warnings.append("QMT returned multiple ACCOUNT rows; first row selected")

    account_row = _account_row(accounts[0])
    trading_date = str(account_row.get("trading_date") or "")
    if len(trading_date) != 8 or not trading_date.isdigit():
        trading_date = queried_at.strftime("%Y%m%d")

    historical_orders = []
    historical_deals = []
    history_status = "UNAVAILABLE"
    history_source = "NONE"
    erds_meta = {"type": None, "keys": []}
    if callable(history_query):
        try:
            historical_orders = _flatten_history_batches(
                history_query(account_id, "STOCK", "ORDER", trading_date, trading_date)
            )
            historical_deals = _flatten_history_batches(
                history_query(account_id, "STOCK", "DEAL", trading_date, trading_date)
            )
            history_status = "OK"
            history_source = "get_history_trade_detail_data"
        except Exception as exc:
            history_status = "FAILED_" + exc.__class__.__name__
            warnings.append("QMT historical order/deal query failed")
    if history_status != "OK" and callable(erds_history_query):
        try:
            erds_result = erds_history_query(
                "STOCK", account_id, trading_date, trading_date
            )
            erds_orders = []
            erds_deals = []
            _collect_erds_trade_objects(
                erds_result, erds_orders, erds_deals, erds_meta
            )
            historical_orders = erds_orders
            historical_deals = erds_deals
            history_status = "OK"
            history_source = "ContextInfo.get_tradedatafromerds"
        except Exception as exc:
            history_status = "FAILED_" + exc.__class__.__name__
            history_source = "ContextInfo.get_tradedatafromerds"
            warnings.append("QMT ERDS historical order/deal query failed")
    if history_status == "UNAVAILABLE":
        warnings.append("QMT historical order/deal query function unavailable")

    position_rows = [_position_row(item) for item in positions]
    position_market_value = sum(
        float(item.get("market_value") or 0.0) for item in position_rows
    )
    position_cost_sum = sum(
        float(item.get("position_cost") or 0.0) for item in position_rows
    )
    position_profit_sum = sum(
        float(item.get("position_profit") or 0.0) for item in position_rows
    )
    account_market_value = float(account_row.get("market_value") or 0.0)
    total_asset = float(account_row.get("total_asset") or 0.0)
    cash = float(account_row.get("cash") or 0.0)
    frozen_cash = float(account_row.get("frozen_cash") or 0.0)
    marked_equity = cash + frozen_cash + account_market_value
    category_values = (
        "stock_value",
        "fund_value",
        "loan_value",
        "repurchase_value",
        "gold_value",
    )
    category_market_value_sum = sum(
        float(account_row.get(name) or 0.0) for name in category_values
    )
    api_allowlist = ["get_history_trade_detail_data", "get_trade_detail_data"]
    if history_source == "ContextInfo.get_tradedatafromerds":
        api_allowlist.insert(0, "ContextInfo.get_tradedatafromerds")

    return {
        "schema": SCHEMA,
        "exporter_version": EXPORTER_VERSION,
        "queried_at_bj": queried_at.isoformat(timespec="seconds"),
        "source": "full QMT built-in query-only API",
        "account_id_masked": _masked_account(account_id),
        "account_type": "STOCK",
        "asset": account_row,
        "positions": position_rows,
        "orders": [_order_row(item) for item in orders],
        "trades": [_deal_row(item) for item in deals],
        "historical_orders": [_order_row(item) for item in historical_orders],
        "historical_trades": [_deal_row(item) for item in historical_deals],
        "history_query": {
            "status": history_status,
            "source": history_source,
            "start_date": trading_date,
            "end_date": trading_date,
            "erds_root_type": erds_meta["type"],
            "erds_root_keys": erds_meta["keys"],
        },
        "account_reconciliation": {
            "account_market_value": account_market_value,
            "position_market_value_sum": position_market_value,
            "unclassified_invested_asset": account_market_value
            - position_market_value,
            # ``cash`` is QMT m_dAvailable, not a promise that all cash is
            # immediately available.  Keep the legacy delta for v5 readers,
            # and export the individual terms needed for strict intraday
            # reconciliation.
            "cash_plus_market_value_minus_total_asset": cash
            + account_market_value
            - total_asset,
            "available_plus_frozen_plus_market_value": marked_equity,
            "available_plus_frozen_plus_market_value_minus_total_asset": (
                marked_equity - total_asset
            ),
            "position_cost_sum": position_cost_sum,
            "position_profit_sum": position_profit_sum,
            "account_position_profit": float(
                account_row.get("position_profit") or 0.0
            ),
            "asset_category_market_value_sum": category_market_value_sum,
        },
        "query_warnings": warnings,
        "safety": {
            "mode": "QUERY_ONLY",
            "api_allowlist": api_allowlist,
            "account_id_persisted": False,
        },
    }


def _write_json_atomic(path, payload):
    absolute = os.path.abspath(path)
    parent = os.path.dirname(absolute)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    temporary = absolute + ".tmp.%d" % os.getpid()
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, absolute)


def _resolve_account_id():
    selected = globals().get("account")
    if selected:
        return str(selected).strip()
    raise RuntimeError(
        "No full-QMT strategy account was injected; select the account in the "
        "full QMT strategy-trading screen"
    )


def export_snapshot(
    force=False, now=None, query=None, output_path=None, context_info=None
):
    global _last_export_monotonic
    monotonic_now = time.monotonic()
    if not force and monotonic_now - _last_export_monotonic < MIN_EXPORT_INTERVAL_SECONDS:
        return None

    query_function = query or globals().get("get_trade_detail_data")
    if not callable(query_function):
        raise RuntimeError("QMT query function is unavailable in this runtime")

    account_id = _resolve_account_id()
    history_query_function = globals().get("get_history_trade_detail_data")
    # This Guojin QMT build exposes a Python wrapper for ERDS but its native
    # context raises AttributeError. Keep the unsupported path disabled in the
    # production strategy; the explicit hook remains available to unit tests.
    erds_history_query = None
    snapshot = _build_snapshot(
        query_function,
        account_id,
        now=now,
        history_query=history_query_function,
        erds_history_query=erds_history_query,
    )
    _write_json_atomic(output_path or OUTPUT_PATH, snapshot)
    _last_export_monotonic = monotonic_now
    print(
        "KAT_QMT_QUERY_OK version=%s positions=%d orders=%d trades=%d history_orders=%d history_trades=%d history_status=%s"
        % (
            snapshot["exporter_version"],
            len(snapshot["positions"]),
            len(snapshot["orders"]),
            len(snapshot["trades"]),
            len(snapshot["historical_orders"]),
            len(snapshot["historical_trades"]),
            snapshot["history_query"]["status"],
        )
    )
    return snapshot


def _run_safely(ContextInfo, force=False):
    try:
        return export_snapshot(force=force, context_info=ContextInfo)
    except Exception as exc:
        print("KAT_QMT_QUERY_FAILED %s" % exc.__class__.__name__)
        return None


def init(ContextInfo):
    # Account truth must not depend on the selected instrument's market-data
    # lifecycle.  QMT can start the strategy and call ``after_init`` while its
    # bar-history subscription remains at ``historyArrived:0``; in that state
    # ``handlebar`` is never called.  The built-in timer is independent of bar
    # delivery and keeps the query-only snapshot alive.
    ContextInfo.run_time(
        "scheduled_export", TIMER_INTERVAL, TIMER_START_TIME, "SH"
    )


def scheduled_export(ContextInfo):
    _run_safely(ContextInfo, force=False)


def after_init(ContextInfo):
    _run_safely(ContextInfo, force=True)


def handlebar(ContextInfo):
    is_last_bar = getattr(ContextInfo, "is_last_bar", None)
    if callable(is_last_bar) and not is_last_bar():
        return
    _run_safely(ContextInfo, force=False)
