#!/usr/bin/env python3
"""Auditable, token-safe, allowlisted read-only Tushare query entrypoint."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
from typing import Any
import uuid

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


ROOT = Path(__file__).resolve().parent.parent
OUTPUT_ROOT = ROOT / "research" / "notes" / "_scratch" / "tushare_queries"
COMMON_PARAMS = {"fields"}
ENDPOINT_PARAMS: dict[str, set[str]] = {
    "stock_basic": {"ts_code", "name", "market", "list_status", "exchange", "is_hs"},
    "trade_cal": {"exchange", "start_date", "end_date", "is_open"},
    "top_list": {"trade_date", "ts_code"},
    "block_trade": {"ts_code", "trade_date", "start_date", "end_date"},
    "margin": {"trade_date", "start_date", "end_date", "exchange_id"},
    "moneyflow_hsgt": {"trade_date", "start_date", "end_date"},
    "daily": {"ts_code", "trade_date", "start_date", "end_date", "offset", "limit"},
    "daily_basic": {"ts_code", "trade_date", "start_date", "end_date", "offset", "limit"},
    "adj_factor": {"ts_code", "trade_date", "start_date", "end_date", "offset", "limit"},
    "moneyflow": {"ts_code", "trade_date", "start_date", "end_date"},
    "index_basic": {"ts_code", "name", "market", "publisher", "category"},
    "index_daily": {"ts_code", "trade_date", "start_date", "end_date"},
    "index_dailybasic": {"ts_code", "trade_date", "start_date", "end_date"},
    "index_weight": {"index_code", "trade_date", "start_date", "end_date"},
    "fund_basic": {"market", "status"},
    "fund_daily": {"ts_code", "trade_date", "start_date", "end_date"},
    "fund_nav": {"ts_code", "nav_date", "market", "start_date", "end_date"},
    "fund_share": {"ts_code", "trade_date", "start_date", "end_date"},
    "fund_adj": {"ts_code", "trade_date", "start_date", "end_date"},
    "cb_basic": {"ts_code", "list_date", "exchange"},
    "cb_daily": {"ts_code", "trade_date", "start_date", "end_date"},
    "cb_issue": {"ts_code", "ann_date", "start_date", "end_date"},
    "cb_call": {"ts_code", "call_type", "is_call", "ann_date", "start_date", "end_date"},
    "cb_price_chg": {"ts_code", "ann_date", "start_date", "end_date"},
    "hsgt_top10": {"ts_code", "trade_date", "start_date", "end_date", "market_type"},
    "ggt_top10": {"ts_code", "trade_date", "start_date", "end_date", "market_type"},
}
FORBIDDEN_PARAM_NAMES = {
    "token",
    "api_name",
    "ts_type_name",
    "url",
    "proxy",
    "proxies",
    "callback",
}


class QueryContractError(ValueError):
    """Raised when endpoint, parameters, or output path violate the contract."""


def _cli_value(key: str, raw: str) -> Any:
    if key in {"offset", "limit"}:
        try:
            return int(raw)
        except ValueError as exc:
            raise QueryContractError(f"parameter {key!r} must be an integer") from exc
    return raw


def _parse_params(values: list[str], params_json: str | None) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if params_json:
        try:
            decoded = json.loads(params_json)
        except json.JSONDecodeError as exc:
            raise QueryContractError(f"invalid --params-json: {exc.msg}") from exc
        if not isinstance(decoded, dict):
            raise QueryContractError("--params-json must decode to an object")
        params.update(decoded)
    for value in values:
        if "=" not in value:
            raise QueryContractError(f"invalid --param {value!r}; expected key=value")
        key, raw = value.split("=", 1)
        key = key.strip()
        if not key:
            raise QueryContractError("parameter name must not be empty")
        params[key] = _cli_value(key, raw)
    for key, value in params.items():
        if not isinstance(key, str):
            raise QueryContractError("parameter names must be strings")
        if isinstance(value, (dict, list)):
            raise QueryContractError(f"parameter {key!r} must be scalar")
    return params


def validate_query(endpoint: str, params: dict[str, Any]) -> None:
    if endpoint not in ENDPOINT_PARAMS:
        raise QueryContractError(f"endpoint {endpoint!r} is not allowlisted")
    lowered = {key.lower() for key in params}
    forbidden = sorted(lowered & FORBIDDEN_PARAM_NAMES)
    if forbidden:
        raise QueryContractError(f"forbidden parameter(s): {', '.join(forbidden)}")
    allowed = ENDPOINT_PARAMS[endpoint] | COMMON_PARAMS
    unexpected = sorted(set(params) - allowed)
    if unexpected:
        raise QueryContractError(
            f"parameter(s) not allowlisted for {endpoint}: {', '.join(unexpected)}"
        )


def _resolve_output(path_text: str | None) -> Path | None:
    if not path_text:
        return None
    candidate = Path(path_text)
    if not candidate.is_absolute():
        candidate = ROOT / candidate
    resolved = candidate.resolve()
    output_root = OUTPUT_ROOT.resolve()
    try:
        resolved.relative_to(output_root)
    except ValueError as exc:
        raise QueryContractError(
            f"output must stay below {OUTPUT_ROOT.relative_to(ROOT)}"
        ) from exc
    if resolved.suffix.lower() != ".json":
        raise QueryContractError("output must use a .json suffix")
    return resolved


def _records(value: Any) -> tuple[list[str], list[dict[str, Any]]]:
    if value is None:
        return [], []
    if hasattr(value, "to_dict"):
        columns = [str(column) for column in getattr(value, "columns", [])]
        rows = value.to_dict(orient="records")
    elif isinstance(value, list):
        rows = value
        columns = sorted({str(key) for row in rows if isinstance(row, dict) for key in row})
    else:
        raise RuntimeError(f"unsupported Tushare result type: {type(value).__name__}")
    return columns, [dict(row) for row in rows]


def _json_default(value: Any) -> Any:
    if hasattr(value, "item"):
        try:
            return value.item()
        except (TypeError, ValueError):
            pass
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except (TypeError, ValueError):
            pass
    return str(value)


def classify_error(exc: Exception) -> str:
    message = str(exc).lower()
    type_name = type(exc).__name__.lower()
    if isinstance(exc, QueryContractError):
        return "CONTRACT_REJECTED"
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


def execute_query(
    endpoint: str,
    params: dict[str, Any],
    *,
    max_rows: int,
    token: str | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    validate_query(endpoint, params)
    if max_rows < 1 or max_rows > 10_000:
        raise QueryContractError("max_rows must be between 1 and 10000")
    effective_token = token or os.environ.get("TUSHARE_TOKEN")
    if not effective_token:
        raise RuntimeError("TUSHARE_TOKEN is not set")
    pro = client or create_pro_client(effective_token, timeout=30)
    value = getattr(pro, endpoint)(**params)
    columns, all_rows = _records(value)
    rows = all_rows[:max_rows]
    return {
        "schema_version": 1,
        "query_id": str(uuid.uuid4()),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "status": "OK" if all_rows else "OK_EMPTY",
        "endpoint": endpoint,
        "params": params,
        "row_count": len(all_rows),
        "returned_row_count": len(rows),
        "truncated": len(rows) < len(all_rows),
        "columns": columns,
        "transport": proxy_diagnostics(),
        "records": rows,
    }


def _write_verified(payload: dict[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default) + "\n"
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.", suffix=".tmp", dir=output.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        json.loads(temporary.read_text(encoding="utf-8"))
        temporary.replace(output)
        decoded = json.loads(output.read_text(encoding="utf-8"))
        if decoded.get("query_id") != payload.get("query_id"):
            raise RuntimeError("Tushare query output read-back verification failed")
    finally:
        if temporary.exists():
            temporary.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", help="strictly allowlisted Tushare endpoint")
    parser.add_argument("--param", action="append", default=[], help="allowlisted key=value")
    parser.add_argument("--params-json", help="JSON object of allowlisted scalar parameters")
    parser.add_argument("--fields", help="comma-separated Tushare fields")
    parser.add_argument("--max-rows", type=int, default=10_000)
    parser.add_argument("--output", help=".json path below research/notes/_scratch/tushare_queries")
    parser.add_argument("--describe", action="store_true", help="print endpoint and parameter allowlist")
    args = parser.parse_args()

    if args.describe:
        print(json.dumps({key: sorted(value | COMMON_PARAMS) for key, value in sorted(ENDPOINT_PARAMS.items())}, indent=2))
        return 0
    if not args.endpoint:
        parser.error("--endpoint is required unless --describe is used")
    token = os.environ.get("TUSHARE_TOKEN")
    try:
        params = _parse_params(args.param, args.params_json)
        if args.fields:
            params["fields"] = args.fields
        output = _resolve_output(args.output)
        payload = execute_query(
            args.endpoint,
            params,
            max_rows=args.max_rows,
            token=token,
        )
        if output:
            _write_verified(payload, output)
            summary = {
                key: payload[key]
                for key in (
                    "schema_version",
                    "query_id",
                    "generated_at",
                    "status",
                    "endpoint",
                    "params",
                    "row_count",
                    "returned_row_count",
                    "truncated",
                    "columns",
                )
            }
            summary["output"] = str(output.relative_to(ROOT)).replace("\\", "/")
            print(json.dumps(summary, ensure_ascii=False, indent=2, default=_json_default))
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))
        return 0
    except Exception as exc:
        message = str(exc)
        if token:
            message = message.replace(token, "[REDACTED]")
        error = {
            "schema_version": 1,
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "status": classify_error(exc),
            "endpoint": args.endpoint,
            "error_type": type(exc).__name__,
            "message": message[:1000],
            "token_present": bool(token),
            "transport": proxy_diagnostics(),
        }
        print(json.dumps(error, ensure_ascii=False, indent=2))
        return {
            "CONTRACT_REJECTED": 2,
            "PERMISSION_DENIED": 3,
            "NETWORK_FAILURE": 4,
            "POLICY_BLOCKED": 5,
        }.get(error["status"], 6)


if __name__ == "__main__":
    raise SystemExit(main())
