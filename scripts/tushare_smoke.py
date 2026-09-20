#!/usr/bin/env python3
"""Token-safe, read-only Tushare connectivity and entitlement smoke test."""
from __future__ import annotations

import argparse
import json
import os
from typing import Any

try:
    from scripts.data.tushare_runtime import (
        TushareProxyPolicyError,
        create_pro_client,
        proxy_diagnostics,
    )
except ModuleNotFoundError:
    from data.tushare_runtime import (
        TushareProxyPolicyError,
        create_pro_client,
        proxy_diagnostics,
    )


def _row_count(value: Any) -> int:
    if value is None:
        return 0
    try:
        return len(value)
    except TypeError:
        return 0


def _classify_error(exc: Exception) -> str:
    message = str(exc).lower()
    type_name = type(exc).__name__.lower()
    if isinstance(exc, TushareProxyPolicyError):
        return "POLICY_BLOCKED"
    if any(term in message for term in ("没有接口", "访问权限", "permission")):
        return "PERMISSION_DENIED"
    if any(term in message or term in type_name for term in (
        "proxyerror",
        "connectionerror",
        "connectionrefused",
        "timeout",
        "winerror 10061",
        "name resolution",
        "dns",
        "ssl",
        "tls",
    )):
        return "NETWORK_FAILURE"
    return "UPSTREAM_OR_CLIENT_ERROR"


def run_smoke(trade_date: str) -> dict[str, Any]:
    token = os.environ.get("TUSHARE_TOKEN")
    if not token:
        return {
            "status": "MISSING_TOKEN",
            "token_present": False,
            "transport": proxy_diagnostics(),
            "endpoints": {},
        }

    try:
        client = create_pro_client(token, timeout=15)
    except Exception as exc:
        return {
            "status": "NETWORK_OR_POLICY_FAILURE"
            if _classify_error(exc) in {"NETWORK_FAILURE", "POLICY_BLOCKED"}
            else "CLIENT_ERROR",
            "token_present": True,
            "trade_date": trade_date,
            "transport": proxy_diagnostics(),
            "endpoints": {
                "client": {
                    "status": _classify_error(exc),
                    "error_type": type(exc).__name__,
                    "message": str(exc)[:500].replace(token, "[REDACTED]"),
                }
            },
        }
    calls = (
        (
            "stock_basic",
            lambda: client.stock_basic(
                exchange="",
                list_status="L",
                fields="ts_code,symbol,name,list_date",
            ),
        ),
        (
            "trade_cal",
            lambda: client.trade_cal(
                exchange="SSE",
                start_date=trade_date,
                end_date=trade_date,
                fields="exchange,cal_date,is_open",
            ),
        ),
        ("top_list", lambda: client.top_list(trade_date=trade_date)),
        ("block_trade", lambda: client.block_trade(trade_date=trade_date)),
        ("margin", lambda: client.margin(trade_date=trade_date)),
        (
            "moneyflow_hsgt",
            lambda: client.moneyflow_hsgt(trade_date=trade_date),
        ),
    )
    endpoints: dict[str, dict[str, Any]] = {}
    for name, call in calls:
        try:
            rows = _row_count(call())
            endpoints[name] = {
                "status": "OK" if rows else "OK_EMPTY",
                "row_count": rows,
            }
        except Exception as exc:  # status is the purpose of this smoke test
            endpoints[name] = {
                "status": _classify_error(exc),
                "error_type": type(exc).__name__,
                "message": str(exc)[:500].replace(token, "[REDACTED]"),
            }
    statuses = {item["status"] for item in endpoints.values()}
    if "NETWORK_FAILURE" in statuses or "POLICY_BLOCKED" in statuses:
        overall = "NETWORK_OR_POLICY_FAILURE"
    elif statuses <= {"OK", "OK_EMPTY"}:
        overall = "OK"
    elif "PERMISSION_DENIED" in statuses:
        overall = "PARTIAL_PERMISSION_DENIED"
    else:
        overall = "PARTIAL_UPSTREAM_ERROR"
    return {
        "status": overall,
        "token_present": True,
        "trade_date": trade_date,
        "transport": proxy_diagnostics(),
        "endpoints": endpoints,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run token-safe, read-only Tushare endpoint checks"
    )
    parser.add_argument("--trade-date", required=True, help="YYYYMMDD")
    args = parser.parse_args()
    if len(args.trade_date) != 8 or not args.trade_date.isdigit():
        parser.error("--trade-date must be YYYYMMDD")
    payload = run_smoke(args.trade_date)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["status"] in {"OK", "PARTIAL_PERMISSION_DENIED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
