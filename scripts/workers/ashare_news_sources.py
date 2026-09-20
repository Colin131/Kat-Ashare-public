#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Read-only news-source adapters for ashare-news-monitor."""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

import pandas as pd


@dataclass(frozen=True)
class NewsFetchResult:
    symbol: str
    source: str
    status: str
    rows: list[dict[str, Any]]
    fallback_required: bool = False
    worker_error: bool = False
    error: str | None = None


def plain_code(symbol: str) -> str:
    match = re.search(r"(\d{6})", str(symbol).strip().upper())
    if not match:
        raise ValueError(f"not an A-share code: {symbol!r}")
    return match.group(1)


def _json_default(value: Any) -> str:
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.isoformat()
    return str(value)


def _dataframe_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    if df is None or df.empty:
        return []
    text = df.reset_index(drop=True).to_json(
        orient="records",
        force_ascii=False,
        date_format="iso",
        default_handler=_json_default,
    )
    return json.loads(text)


def _is_akshare_arrow_regex_error(exc: BaseException) -> bool:
    message = f"{type(exc).__name__}: {exc!s} {exc!r}"
    return (
        "ArrowInvalid" in message
        and "Invalid regular expression" in message
        and "invalid escape sequence: \\\\u" in message
    )


def fetch_akshare_stock_news(symbol: str, ak_module: Any | None = None) -> NewsFetchResult:
    """Fetch Eastmoney stock news through AkShare with a narrow pandas adapter.

    AkShare 1.18.42 calls pandas ``str.replace(r"\\u3000", ..., regex=True)``.
    On this host, pandas may use the pyarrow string backend, whose regex engine
    rejects ``\\u`` as an invalid escape. Keep the workaround scoped to this one
    connector so other data paths preserve their normal pandas settings.
    """
    code = plain_code(symbol)
    if ak_module is None:
        if importlib.util.find_spec("akshare") is None:
            return NewsFetchResult(
                symbol=code,
                source="akshare.stock_news_em",
                status="unavailable",
                rows=[],
                fallback_required=True,
                worker_error=False,
                error="akshare package is not installed",
            )
        import akshare as ak_module

    try:
        with pd.option_context("mode.string_storage", "python"):
            df = ak_module.stock_news_em(symbol=code)
    except Exception as exc:  # pragma: no cover - exact provider errors are environment-specific
        if _is_akshare_arrow_regex_error(exc):
            return NewsFetchResult(
                symbol=code,
                source="akshare.stock_news_em",
                status="isolated_nonfatal",
                rows=[],
                fallback_required=True,
                worker_error=False,
                error=repr(exc),
            )
        return NewsFetchResult(
            symbol=code,
            source="akshare.stock_news_em",
            status="failed",
            rows=[],
            fallback_required=True,
            worker_error=True,
            error=repr(exc),
        )

    return NewsFetchResult(
        symbol=code,
        source="akshare.stock_news_em",
        status="ok",
        rows=_dataframe_records(df),
        fallback_required=False,
        worker_error=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="ashare-news-monitor source adapters")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ak = sub.add_parser("akshare-stock-news")
    p_ak.add_argument("symbol")

    args = parser.parse_args()
    if args.cmd == "akshare-stock-news":
        result = fetch_akshare_stock_news(args.symbol)
        print(json.dumps(asdict(result), ensure_ascii=False, indent=2, default=_json_default))
        return 1 if result.worker_error else 0
    raise AssertionError(args.cmd)


if __name__ == "__main__":
    raise SystemExit(main())
