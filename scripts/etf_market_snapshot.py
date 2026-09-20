#!/usr/bin/env python3
"""Build a mechanical mainland-listed ETF market snapshot from Tushare.

The worker is evidence-only.  It reads ``TUSHARE_TOKEN`` from the process
environment, never persists it, and records endpoint failures as data status
instead of treating a partial response as a complete snapshot.

The snapshot also identifies passive exchange-listed ETFs that track offshore
equity markets.  Classification is mechanical only; it never ranks or decides.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterable
import urllib.request

try:
    from scripts.data.tushare_runtime import create_pro_client
except ModuleNotFoundError:
    from data.tushare_runtime import create_pro_client


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = ROOT / "state" / "etf_market_snapshots"
DEFAULT_ATTEMPT_DIR = ROOT / "state" / "worker_logs"
TOKEN_ENV = "TUSHARE_TOKEN"
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="
TENCENT_BATCH_SIZE = 80
TENCENT_HEADERS = {"User-Agent": "Mozilla/5.0 KAT-Ashare ETF snapshot"}
PRESERVED_LAST_GOOD_EXIT = 3

NON_ETF_STRUCTURE_MARKERS = ("联接", "LOF", "FOF")
ACTIVE_STYLE_MARKERS = ("主动", "增强", "量化增强")
DOMESTIC_OVERRIDE_MARKERS = ("恒生A股", "标普中国A股", "MSCI中国A股")
OFFSHORE_REGION_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "OFFSHORE_HONG_KONG",
        (
            "港股", "香港", "H股", "恒生",
        ),
    ),
    (
        "OFFSHORE_UNITED_STATES",
        (
            "纳斯达克", "纳指", "标普500", "道琼斯", "MSCI美国", "美国50",
            "美股", "标普生物", "标普石油", "标普消费",
        ),
    ),
    ("OFFSHORE_JAPAN", ("日经", "东证", "日本")),
    ("OFFSHORE_EUROPE", ("DAX", "德国", "法国", "欧洲", "英国", "富时100")),
    ("OFFSHORE_KOREA", ("韩国", "韩交所", "中韩半导体", "KRX", "KOSPI")),
    (
        "OFFSHORE_EMERGING",
        ("沙特", "印度", "越南", "东南亚", "新兴亚洲", "巴西", "墨西哥"),
    ),
    (
        "OFFSHORE_CHINA",
        ("海外中国", "中国互联网30", "中概", "中国新经济行业"),
    ),
    ("OFFSHORE_GLOBAL", ("全球", "MSCI世界", "世界指数")),
)


def _normalise_date(value: str | None) -> tuple[str, str]:
    if value is None:
        parsed = date.today()
    else:
        cleaned = value.strip()
        fmt = "%Y-%m-%d" if "-" in cleaned else "%Y%m%d"
        parsed = datetime.strptime(cleaned, fmt).date()
    return parsed.strftime("%Y%m%d"), parsed.isoformat()


def _records(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if hasattr(value, "to_dict"):
        rows = value.to_dict(orient="records")
    elif isinstance(value, list):
        rows = value
    else:
        raise TypeError(f"unsupported Tushare response type: {type(value).__name__}")
    return [dict(row) for row in rows if isinstance(row, dict)]


def _clean_scalar(value: Any) -> Any:
    if value is None:
        return None
    try:
        if value != value:  # pandas/numpy NaN without importing pandas
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (TypeError, ValueError):
            pass
    return value


def _safe_error(exc: BaseException, token: str | None) -> str:
    message = f"{type(exc).__name__}: {exc}"
    if token:
        message = message.replace(token, "[REDACTED]")
    message = re.sub(r"(?i)(token\s*[=:]\s*)[^\s,;]+", r"\1[REDACTED]", message)
    return message[:500]


def _call_endpoint(
    endpoint: str,
    call: Callable[..., Any],
    token: str,
    endpoint_status: dict[str, dict[str, Any]],
    **kwargs: Any,
) -> list[dict[str, Any]]:
    try:
        rows = _records(call(**kwargs))
    except Exception as exc:  # provider errors are part of the snapshot contract
        endpoint_status[endpoint] = {
            "status": "ERROR",
            "row_count": 0,
            "error": _safe_error(exc, token),
        }
        return []
    endpoint_status[endpoint] = {"status": "OK", "row_count": len(rows), "error": None}
    return rows


def _latest_by_code(
    rows: Iterable[dict[str, Any]], date_fields: tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        code = str(row.get("ts_code") or "").strip().upper()
        if not code:
            continue
        row_date = max((str(row.get(key) or "") for key in date_fields), default="")
        current = latest.get(code)
        current_date = (
            max((str(current.get(key) or "") for key in date_fields), default="")
            if current
            else ""
        )
        if current is None or row_date >= current_date:
            latest[code] = row
    return latest


def _is_active_equity_etf(row: dict[str, Any], as_of: str) -> bool:
    name = str(row.get("name") or "").upper()
    fund_type = str(row.get("fund_type") or "")
    list_date = str(row.get("list_date") or "")
    delist_date = str(row.get("delist_date") or "")
    status = str(row.get("status") or "").upper()
    listed = (not list_date or list_date <= as_of) and (not delist_date or delist_date > as_of)
    active = status in {"", "L", "LISTED", "上市"}
    return "ETF" in name and "股票" in fund_type and listed and active


def _product_structure(row: dict[str, Any]) -> str:
    name = str(row.get("name") or "").upper()
    if "联接" in name:
        return "ETF_LINKED_FUND"
    if "LOF" in name:
        return "LOF"
    if "FOF" in name:
        return "FOF"
    if "ETF" in name:
        return "ETF"
    return "OTHER"


def _management_style(row: dict[str, Any]) -> str:
    text = " ".join(
        str(row.get(key) or "") for key in ("name", "benchmark", "fund_type")
    ).upper()
    if any(marker.upper() in text for marker in ACTIVE_STYLE_MARKERS):
        return "ACTIVE_OR_ENHANCED"
    benchmark = str(row.get("benchmark") or "")
    if "指数" in benchmark or "INDEX" in benchmark.upper():
        return "PASSIVE_INDEX"
    return "UNKNOWN"


def _offshore_exposure_scope(row: dict[str, Any]) -> str:
    text = " ".join(
        str(row.get(key) or "") for key in ("name", "benchmark")
    ).upper()
    if any(marker.upper() in text for marker in DOMESTIC_OVERRIDE_MARKERS):
        return "DOMESTIC"
    for region, markers in OFFSHORE_REGION_PATTERNS:
        if any(marker.upper() in text for marker in markers):
            return region
    if "QDII" in text:
        return "OFFSHORE_OTHER"
    return "DOMESTIC"


def classify_fund(row: dict[str, Any]) -> dict[str, Any]:
    """Classify product structure/style/geography without investment judgment."""
    structure = _product_structure(row)
    style = _management_style(row)
    exposure_scope = _offshore_exposure_scope(row)
    fund_type = str(row.get("fund_type") or "")
    eligible = (
        structure == "ETF"
        and style == "PASSIVE_INDEX"
        and exposure_scope != "DOMESTIC"
        and "股票" in fund_type
    )
    return {
        "product_structure": structure,
        "management_style": style,
        "exposure_scope": exposure_scope,
        "is_passive_offshore_equity_etf": eligible,
    }


def _passive_offshore_summary(funds: list[dict[str, Any]]) -> dict[str, Any]:
    offshore_identified = [
        row for row in funds if row.get("exposure_scope") != "DOMESTIC"
    ]
    eligible = [
        row for row in offshore_identified
        if row.get("is_passive_offshore_equity_etf") is True
    ]
    region_counts: dict[str, int] = {}
    for row in eligible:
        region = str(row.get("exposure_scope") or "OFFSHORE_OTHER")
        region_counts[region] = region_counts.get(region, 0) + 1
    pricing_counts: dict[str, int] = {}
    for row in eligible:
        status = str(row.get("secondary_market_pricing_status") or "NOT_ASSESSED")
        pricing_counts[status] = pricing_counts.get(status, 0) + 1
    return {
        "definition": (
            "沪深场内上市、被动跟踪境外股票指数的ETF；排除主动/增强ETF、"
            "ETF联接基金、LOF、FOF和直接境外上市产品"
        ),
        "identified_offshore_products": len(offshore_identified),
        "eligible_count": len(eligible),
        "eligible_codes": [str(row.get("ts_code")) for row in eligible],
        "region_counts": dict(sorted(region_counts.items())),
        "secondary_market_pricing_counts": dict(sorted(pricing_counts.items())),
        "current_iopv_ready_count": sum(
            row.get("secondary_market_pricing_status") == "CURRENT_QUOTE_IOPV_AVAILABLE"
            for row in eligible
        ),
        "same_day_formal_nav_ready_count": sum(
            row.get("secondary_market_pricing_status") == "SAME_DAY_FORMAL_NAV_AVAILABLE"
            for row in eligible
        ),
        "roll_forward_required_count": sum(
            row.get("secondary_market_pricing_status") == "ROLL_FORWARD_REQUIRED"
            for row in eligible
        ),
        "excluded_active_or_enhanced": sum(
            row.get("management_style") == "ACTIVE_OR_ENHANCED"
            for row in offshore_identified
        ),
        "excluded_linked_lof_fof": sum(
            row.get("product_structure") != "ETF" for row in offshore_identified
        ),
        "excluded_unknown_style": sum(
            row.get("management_style") == "UNKNOWN" for row in offshore_identified
        ),
        "secondary_market_qdii_quota_gate": False,
        "product_side_quota_treatment": (
            "仅作为一级申赎、套利能力和折溢价风险字段，不作为场内交易资格门槛"
        ),
    }


def _number(value: Any) -> float | None:
    value = _clean_scalar(value)
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _tencent_symbol(ts_code: str) -> str | None:
    code = str(ts_code or "").strip().upper()
    if code.endswith(".SH"):
        return "sh" + code[:6]
    if code.endswith(".SZ"):
        return "sz" + code[:6]
    return None


def _valid_tencent_quote_time(value: Any) -> str | None:
    quote_time = str(value or "").strip()
    if len(quote_time) != 14 or not quote_time.isdigit():
        return None
    try:
        datetime.strptime(quote_time, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return quote_time


def _parse_tencent_etf_line(line: str) -> dict[str, Any] | None:
    """Parse Tencent's public ETF quote envelope.

    Fields 78/81 are treated conservatively: field 78 is accepted as IOPV only
    when field 77 independently reconciles to ``price / field78 - 1`` within
    5bp.  Field 81 is retained as the quote feed's latest formal NAV and is not
    allowed to overwrite Tushare's dated NAV.
    """
    if '="' not in line:
        return None
    payload = line.split('="', 1)[1].rstrip('";\r\n')
    parts = payload.split("~")
    if len(parts) < 82:
        return None
    current = _number(parts[3])
    quote_time = _valid_tencent_quote_time(parts[30])
    if current is None or current <= 0 or quote_time is None:
        return None
    previous_close = _number(parts[4])
    if previous_close is not None and previous_close <= 0:
        previous_close = None
    quote_change_pct = _number(parts[32])
    quote_change_pct_recomputed = (
        (current / previous_close - 1.0) * 100.0
        if previous_close is not None else None
    )
    if quote_change_pct_recomputed is None:
        quote_change_reconciliation_status = "QUOTE_PRE_CLOSE_MISSING"
    elif quote_change_pct is None:
        quote_change_reconciliation_status = "FEED_CHANGE_MISSING_RECOMPUTED_ONLY"
    elif abs(quote_change_pct - quote_change_pct_recomputed) <= 0.01:
        quote_change_reconciliation_status = "FEED_AND_FORMULA_RECONCILED"
    else:
        quote_change_reconciliation_status = "FEED_AND_FORMULA_MISMATCH"
    bid1 = _number(parts[9])
    ask1 = _number(parts[19])
    iopv = _number(parts[78])
    feed_premium = _number(parts[77])
    computed_premium = (
        (current / iopv - 1.0) * 100.0 if iopv not in (None, 0) else None
    )
    iopv_reconciled = (
        computed_premium is not None
        and feed_premium is not None
        and abs(computed_premium - feed_premium) <= 0.05
    )
    if not iopv_reconciled:
        iopv = None
        computed_premium = None
    spread_bps = None
    if bid1 not in (None, 0) and ask1 not in (None, 0) and ask1 >= bid1:
        midpoint = (bid1 + ask1) / 2.0
        if midpoint:
            spread_bps = round((ask1 - bid1) / midpoint * 10_000.0, 4)
    turnover_wan_cny = _number(parts[57])
    return {
        "current": current,
        "price_unit": "CNY_PER_FUND_UNIT",
        "previous_close": previous_close,
        "quote_change_pct": quote_change_pct,
        "quote_change_pct_recomputed": (
            round(quote_change_pct_recomputed, 4)
            if quote_change_pct_recomputed is not None else None
        ),
        "quote_change_reconciliation_status": quote_change_reconciliation_status,
        "quote_time": quote_time,
        "quote_date": quote_time[:8],
        "bid1": bid1,
        "ask1": ask1,
        "spread_bps": spread_bps,
        "turnover_amount_thousand_cny": (
            round(turnover_wan_cny * 10.0, 4)
            if turnover_wan_cny is not None else None
        ),
        "iopv": iopv,
        "iopv_premium_discount_pct": (
            round(computed_premium, 4) if computed_premium is not None else None
        ),
        "feed_iopv_premium_discount_pct": feed_premium if iopv_reconciled else None,
        "quote_formal_nav": _number(parts[81]),
        "iopv_reconciliation_status": (
            "PRICE_IOPV_PREMIUM_RECONCILED" if iopv_reconciled
            else "IOPV_FIELD_NOT_RECONCILED"
        ),
    }


def _quote_return_fields(
    quote: dict[str, Any], daily: dict[str, Any], as_of: str
) -> dict[str, Any]:
    """Describe a quote-session return without treating old closes as returns."""
    quote_date = _clean_scalar(quote.get("quote_date"))
    daily_close = _number(daily.get("close"))
    daily_close_date = _clean_scalar(daily.get("trade_date"))
    same_date_quote = quote_date == as_of
    quote_pre_close = (
        _number(quote.get("previous_close")) if same_date_quote else None
    )
    if quote_pre_close is not None and quote_pre_close <= 0:
        quote_pre_close = None

    if not quote:
        basis_status = "CURRENT_QUOTE_MISSING_NO_DAILY_RETURN"
    elif not same_date_quote:
        basis_status = "QUOTE_DATE_MISMATCH_NO_DAILY_RETURN"
    elif quote_pre_close is None:
        basis_status = "QUOTE_PRE_CLOSE_MISSING_NO_DAILY_RETURN"
    else:
        basis_status = "CURRENT_QUOTE_VS_QUOTE_PRE_CLOSE"

    quote_pre_close_date = None
    quote_pre_close_date_basis = None
    if quote_pre_close is not None:
        if (
            daily_close_date
            and quote_date
            and str(daily_close_date) < str(quote_date)
        ):
            quote_pre_close_date = daily_close_date
            quote_pre_close_date_basis = (
                "INFERRED_FROM_LATEST_TUSHARE_FUND_DAILY_DATE"
            )
        else:
            quote_pre_close_date_basis = "QUOTE_FEED_PRE_CLOSE_DATE_NOT_EXPOSED"

    comparison_status = "NOT_COMPARABLE"
    gap = None
    gap_abs = None
    gap_pct = None
    if quote_pre_close is None:
        comparison_status = "QUOTE_PRE_CLOSE_MISSING"
    elif daily_close in (None, 0) or not daily_close_date:
        comparison_status = "TUSHARE_CLOSE_MISSING"
    elif not quote_date or str(daily_close_date) >= str(quote_date):
        comparison_status = "TUSHARE_CLOSE_DATE_NOT_BEFORE_QUOTE_DATE"
    else:
        gap = round(quote_pre_close - daily_close, 6)
        gap_abs = round(abs(gap), 6)
        gap_pct = round((quote_pre_close / daily_close - 1.0) * 100.0, 4)
        comparison_status = (
            "PREVIOUS_SESSION_CLOSE_RECONCILED"
            if gap_abs <= 0.00005
            else "UNADJUSTED_CROSS_POINT_PRICE_GAP_NOT_DAILY_RETURN"
        )

    return {
        "quote_price_unit": (
            _clean_scalar(quote.get("price_unit")) if same_date_quote else None
        ),
        "quote_pre_close": quote_pre_close,
        "quote_pre_close_date": quote_pre_close_date,
        "quote_pre_close_source_quote_date": quote_date if same_date_quote else None,
        "quote_pre_close_date_basis": quote_pre_close_date_basis,
        "quote_change_pct": (
            _number(quote.get("quote_change_pct")) if same_date_quote else None
        ),
        "quote_change_pct_recomputed": (
            _number(quote.get("quote_change_pct_recomputed"))
            if same_date_quote else None
        ),
        "quote_change_pct_unit": "pct",
        "quote_change_formula": (
            "((close / quote_pre_close) - 1) * 100"
            if quote_pre_close is not None else None
        ),
        "quote_return_basis_status": basis_status,
        "quote_change_reconciliation_status": (
            _clean_scalar(quote.get("quote_change_reconciliation_status"))
            if same_date_quote else "NOT_APPLICABLE"
        ),
        "tushare_close": daily_close,
        "tushare_close_date": daily_close_date,
        "tushare_close_source": (
            "tushare_fund_daily" if daily_close is not None else None
        ),
        "quote_pre_close_vs_tushare_close_gap": gap,
        "quote_pre_close_vs_tushare_close_gap_abs": gap_abs,
        "quote_pre_close_vs_tushare_close_gap_pct": gap_pct,
        "quote_pre_close_vs_tushare_close_basis_status": comparison_status,
    }


def fetch_tencent_etf_quotes(codes: Iterable[str]) -> dict[str, dict[str, Any]]:
    """Fetch current/last-close ETF quotes in bounded Tencent batches."""
    symbol_to_code = {
        symbol: str(code).strip().upper()
        for code in codes
        if (symbol := _tencent_symbol(str(code))) is not None
    }
    symbols = sorted(symbol_to_code)
    quotes: dict[str, dict[str, Any]] = {}
    for start in range(0, len(symbols), TENCENT_BATCH_SIZE):
        batch = symbols[start:start + TENCENT_BATCH_SIZE]
        request = urllib.request.Request(
            TENCENT_QUOTE_URL + ",".join(batch), headers=TENCENT_HEADERS
        )
        with urllib.request.urlopen(request, timeout=12) as response:
            text = response.read().decode("gbk", errors="replace")
        for raw_line in text.split(";"):
            line = raw_line.strip()
            if not line.startswith("v_"):
                continue
            symbol = line.split("=", 1)[0].removeprefix("v_")
            code = symbol_to_code.get(symbol)
            parsed = _parse_tencent_etf_line(line)
            if code and parsed:
                quotes[code] = parsed
        if start + TENCENT_BATCH_SIZE < len(symbols):
            time.sleep(0.1)
    return quotes


def _secondary_market_pricing_status(row: dict[str, Any], as_of: str) -> str:
    if row.get("close") is None or row.get("close_date") != as_of:
        return "CURRENT_PRICE_MISSING"
    if (
        row.get("iopv") not in (None, 0)
        and row.get("quote_date") == as_of
        and row.get("iopv_reconciliation_status") == "PRICE_IOPV_PREMIUM_RECONCILED"
    ):
        return "CURRENT_QUOTE_IOPV_AVAILABLE"
    if row.get("nav") not in (None, 0) and row.get("nav_date") == as_of:
        return "SAME_DAY_FORMAL_NAV_AVAILABLE"
    if row.get("nav") not in (None, 0) and row.get("nav_date"):
        return "ROLL_FORWARD_REQUIRED"
    return "REFERENCE_VALUE_MISSING"


def _row_status(row: dict[str, Any], as_of: str, endpoint_status: dict[str, dict[str, Any]]) -> list[str]:
    status: list[str] = []
    if row["close"] is None:
        status.append("PRICE_MISSING")
    elif row["close_date"] != as_of:
        status.append("PRICE_DATA_PENDING")
    if row["share"] is None:
        status.append("SHARE_MISSING")
    elif row["share_date"] != as_of:
        status.append("SHARE_DATA_PENDING")
    if row["nav"] is None:
        status.append("NAV_MISSING")
    elif row["nav_date"] != as_of:
        status.append("NAV_DATA_PENDING")
    if row["adj_factor"] is None:
        status.append("ADJ_FACTOR_MISSING")
    elif row["adj_factor_date"] != as_of:
        status.append("ADJ_FACTOR_DATA_PENDING")
    if any(item.get("status") == "ERROR" for item in endpoint_status.values()):
        status.append("ENDPOINT_DEGRADED")
    return status or ["COMPLETE"]


def build_snapshot(
    trade_date: str | None = None,
    codes: Iterable[str] | None = None,
    *,
    pro_client: Any | None = None,
    quote_fetcher: Callable[[Iterable[str]], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    as_of, iso_date = _normalise_date(trade_date)
    selected_codes = sorted({code.strip().upper() for code in (codes or []) if code.strip()})
    effective_token = os.environ.get(TOKEN_ENV)
    endpoint_status: dict[str, dict[str, Any]] = {}

    if not effective_token:
        rows = [
            {
                "ts_code": code,
                "name": None,
                "benchmark": None,
                "close": None,
                "close_date": None,
                "quote_price_unit": None,
                "quote_pre_close": None,
                "quote_pre_close_date": None,
                "quote_pre_close_source_quote_date": None,
                "quote_pre_close_date_basis": None,
                "quote_change_pct": None,
                "quote_change_pct_recomputed": None,
                "quote_change_pct_unit": "pct",
                "quote_change_formula": None,
                "quote_return_basis_status": "CURRENT_QUOTE_MISSING_NO_DAILY_RETURN",
                "quote_change_reconciliation_status": "NOT_APPLICABLE",
                "tushare_close": None,
                "tushare_close_date": None,
                "tushare_close_source": None,
                "quote_pre_close_vs_tushare_close_gap": None,
                "quote_pre_close_vs_tushare_close_gap_abs": None,
                "quote_pre_close_vs_tushare_close_gap_pct": None,
                "quote_pre_close_vs_tushare_close_basis_status": "QUOTE_PRE_CLOSE_MISSING",
                "turnover_amount": None,
                "turnover_amount_unit": "千元",
                "share": None,
                "share_date": None,
                "share_unit": "万份",
                "scale_proxy_cny": None,
                "nav": None,
                "adjusted_nav": None,
                "nav_date": None,
                "adj_factor": None,
                "adj_factor_date": None,
                "fund_type": None,
                "list_date": None,
                "product_structure": "UNKNOWN",
                "management_style": "UNKNOWN",
                "exposure_scope": "UNKNOWN",
                "is_passive_offshore_equity_etf": False,
                "premium_discount_pct": None,
                "premium_basis_status": "NO_TOKEN",
                "secondary_market_pricing_status": "REFERENCE_VALUE_MISSING",
                "data_status": ["NO_TOKEN"],
            }
            for code in selected_codes
        ]
        return {
            "schema_version": 1,
            "as_of_date": iso_date,
            "generated_at_bj": datetime.now().astimezone().isoformat(timespec="seconds"),
            "coverage": "selected_codes" if selected_codes else "active_listed_equity_etfs",
            "requested_codes": selected_codes,
            "snapshot_status": "DEGRADED_NO_TOKEN",
            "token_source": None,
            "endpoint_status": {
                "tushare": {"status": "NOT_CALLED", "row_count": 0, "error": "TUSHARE_TOKEN not set"}
            },
            "fund_count": len(rows),
            "passive_offshore_universe": _passive_offshore_summary(rows),
            "funds": rows,
        }

    if pro_client is None:
        try:
            pro_client = create_pro_client(effective_token)
        except Exception as exc:
            error = _safe_error(exc, effective_token)
            return {
                "schema_version": 1,
                "as_of_date": iso_date,
                "generated_at_bj": datetime.now().astimezone().isoformat(timespec="seconds"),
                "coverage": "selected_codes" if selected_codes else "active_listed_equity_etfs",
                "requested_codes": selected_codes,
                "snapshot_status": "DEGRADED_CLIENT_ERROR",
                "token_source": "env:TUSHARE_TOKEN",
                "endpoint_status": {
                    "tushare_client": {"status": "ERROR", "row_count": 0, "error": error}
                },
                "fund_count": 0,
                "passive_offshore_universe": _passive_offshore_summary([]),
                "funds": [],
            }

    basic_rows = _call_endpoint(
        "fund_basic",
        pro_client.fund_basic,
        effective_token,
        endpoint_status,
        market="E",
        status="L",
        fields=(
            "ts_code,name,fund_type,list_date,delist_date,benchmark,status,"
            "m_fee,c_fee,purc_startdate,redm_startdate"
        ),
    )
    if selected_codes:
        basic_by_code = _latest_by_code(basic_rows, ("list_date",))
        universe = [basic_by_code.get(code, {"ts_code": code}) for code in selected_codes]
    else:
        universe = [row for row in basic_rows if _is_active_equity_etf(row, as_of)]

    common_fields = {
        "fund_daily": "ts_code,trade_date,close,amount",
        "fund_share": "ts_code,trade_date,fd_share",
        "fund_nav": "ts_code,ann_date,nav_date,unit_nav,adj_nav",
        "fund_adj": "ts_code,trade_date,adj_factor",
    }
    daily_rows = _call_endpoint(
        "fund_daily", pro_client.fund_daily, effective_token, endpoint_status,
        trade_date=as_of, fields=common_fields["fund_daily"]
    )
    share_rows = _call_endpoint(
        "fund_share", pro_client.fund_share, effective_token, endpoint_status,
        trade_date=as_of, fields=common_fields["fund_share"]
    )
    nav_rows = _call_endpoint(
        "fund_nav", pro_client.fund_nav, effective_token, endpoint_status,
        nav_date=as_of, market="E", fields=common_fields["fund_nav"]
    )
    adj_rows = _call_endpoint(
        "fund_adj", pro_client.fund_adj, effective_token, endpoint_status,
        trade_date=as_of, fields=common_fields["fund_adj"]
    )

    # Same-day shares/NAV/adjustment factors may be published later.  A single
    # bounded bulk fallback preserves the last available date for explicit
    # DATA_PENDING handling without issuing one provider request per ETF.
    fallback_specs = (
        ("fund_daily_history", "fund_daily", "fund_daily", daily_rows, {}),
        ("fund_share_history", "fund_share", "fund_share", share_rows, {}),
        ("fund_nav_history", "fund_nav", "fund_nav", nav_rows, {"market": "E"}),
        ("fund_adj_history", "fund_adj", "fund_adj", adj_rows, {}),
    )
    universe_codes = {
        str(item.get("ts_code") or "").strip().upper() for item in universe if item.get("ts_code")
    }
    histories: dict[str, list[dict[str, Any]]] = {}
    for status_key, method_name, fields_key, same_day_rows, extra_kwargs in fallback_specs:
        same_day_codes = {
            str(item.get("ts_code") or "").strip().upper() for item in same_day_rows
        }
        if not universe_codes or universe_codes.issubset(same_day_codes):
            histories[method_name] = same_day_rows
            continue
        if method_name == "fund_daily":
            # Tushare fund_daily rejects a bare end_date request and requires
            # either ts_code or trade_date.  Query a bounded set of prior
            # calendar dates in bulk, mirroring the delayed-NAV fallback,
            # instead of issuing one request per ETF.
            fallback_rows: list[dict[str, Any]] = []
            failed_error: str | None = None
            as_of_date = datetime.strptime(as_of, "%Y%m%d").date()
            for days_back in range(1, 8):
                trade_date = (as_of_date - timedelta(days=days_back)).strftime("%Y%m%d")
                try:
                    fallback_rows.extend(
                        _records(
                            pro_client.fund_daily(
                                trade_date=trade_date,
                                fields=common_fields[fields_key],
                            )
                        )
                    )
                except Exception as exc:
                    failed_error = _safe_error(exc, effective_token)
                    break
                available_codes = same_day_codes | {
                    str(item.get("ts_code") or "").strip().upper()
                    for item in fallback_rows
                }
                if universe_codes.issubset(available_codes):
                    break
            endpoint_status[status_key] = {
                "status": "ERROR" if failed_error else "OK",
                "row_count": len(fallback_rows),
                "error": failed_error,
            }
            histories[method_name] = same_day_rows + fallback_rows
            continue
        if method_name == "fund_nav":
            # Tushare fund_nav does not accept a bare end_date query: it
            # requires ts_code or nav_date.  Query the prior seven calendar
            # dates in bounded bulk calls so Monday/holiday gaps can still
            # retain the last available NAV without one request per ETF.
            fallback_rows: list[dict[str, Any]] = []
            failed_error: str | None = None
            as_of_date = datetime.strptime(as_of, "%Y%m%d").date()
            for days_back in range(1, 8):
                nav_date = (as_of_date - timedelta(days=days_back)).strftime("%Y%m%d")
                try:
                    fallback_rows.extend(
                        _records(
                            pro_client.fund_nav(
                                nav_date=nav_date,
                                market="E",
                                fields=common_fields[fields_key],
                            )
                        )
                    )
                except Exception as exc:
                    failed_error = _safe_error(exc, effective_token)
                    break
                available_codes = same_day_codes | {
                    str(item.get("ts_code") or "").strip().upper()
                    for item in fallback_rows
                }
                if universe_codes.issubset(available_codes):
                    break
            endpoint_status[status_key] = {
                "status": "ERROR" if failed_error else "OK",
                "row_count": len(fallback_rows),
                "error": failed_error,
            }
            histories[method_name] = same_day_rows + fallback_rows
            continue
        fallback_rows = _call_endpoint(
            status_key,
            getattr(pro_client, method_name),
            effective_token,
            endpoint_status,
            end_date=as_of,
            fields=common_fields[fields_key],
            **extra_kwargs,
        )
        histories[method_name] = same_day_rows + fallback_rows

    daily_by_code = _latest_by_code(histories["fund_daily"], ("trade_date",))
    share_by_code = _latest_by_code(histories["fund_share"], ("trade_date",))
    nav_by_code = _latest_by_code(histories["fund_nav"], ("nav_date", "ann_date"))
    adj_by_code = _latest_by_code(histories["fund_adj"], ("trade_date",))

    quote_by_code: dict[str, dict[str, Any]] = {}
    if quote_fetcher is not None and universe_codes:
        try:
            quote_by_code = quote_fetcher(sorted(universe_codes))
            endpoint_status["tencent_etf_quote"] = {
                "status": "OK",
                "row_count": len(quote_by_code),
                "error": None,
            }
        except Exception as exc:
            endpoint_status["tencent_etf_quote"] = {
                "status": "ERROR",
                "row_count": 0,
                "error": _safe_error(exc, None),
            }

    funds: list[dict[str, Any]] = []
    for basic in sorted(universe, key=lambda item: str(item.get("ts_code") or "")):
        code = str(basic.get("ts_code") or "").strip().upper()
        if not code:
            continue
        daily = daily_by_code.get(code, {})
        share = share_by_code.get(code, {})
        nav = nav_by_code.get(code, {})
        adj = adj_by_code.get(code, {})
        quote = quote_by_code.get(code, {})
        quote_date = _clean_scalar(quote.get("quote_date"))
        same_date_quote = quote_date == as_of
        quote_return = _quote_return_fields(quote, daily, as_of)
        close = (
            _number(quote.get("current"))
            if same_date_quote and _number(quote.get("current")) is not None
            else _number(daily.get("close"))
        )
        fund_share = _number(share.get("fd_share"))
        classification = classify_fund(basic)
        nav_value = _number(nav.get("unit_nav"))
        nav_date = _clean_scalar(nav.get("nav_date") or nav.get("ann_date"))
        close_date = quote_date if same_date_quote else _clean_scalar(daily.get("trade_date"))
        same_day_premium = (
            close is not None
            and nav_value not in (None, 0)
            and close_date == nav_date
        )
        row = {
            "ts_code": code,
            "name": _clean_scalar(basic.get("name")),
            "benchmark": _clean_scalar(basic.get("benchmark")),
            "fund_type": _clean_scalar(basic.get("fund_type")),
            "list_date": _clean_scalar(basic.get("list_date")),
            "management_fee_pct": _number(basic.get("m_fee")),
            "trustee_fee_pct": _number(basic.get("c_fee")),
            "purchase_start_date": _clean_scalar(basic.get("purc_startdate")),
            "redemption_start_date": _clean_scalar(basic.get("redm_startdate")),
            "current_primary_market_status": "NOT_PROVIDED_BY_FUND_BASIC",
            **classification,
            "close": close,
            "close_date": close_date,
            "price_source": "tencent_quote" if same_date_quote else "tushare_fund_daily",
            "quote_time": _clean_scalar(quote.get("quote_time")),
            "quote_date": quote_date,
            **quote_return,
            "bid1": _number(quote.get("bid1")) if same_date_quote else None,
            "ask1": _number(quote.get("ask1")) if same_date_quote else None,
            "spread_bps": _number(quote.get("spread_bps")) if same_date_quote else None,
            "turnover_amount": (
                _number(quote.get("turnover_amount_thousand_cny"))
                if same_date_quote and _number(quote.get("turnover_amount_thousand_cny")) is not None
                else _number(daily.get("amount"))
            ),
            "turnover_amount_unit": "千元",
            "share": fund_share,
            "share_date": _clean_scalar(share.get("trade_date")),
            "share_unit": "万份",
            "scale_proxy_cny": (
                round(close * fund_share * 10_000, 2)
                if close is not None and fund_share is not None
                else None
            ),
            # unit_nav is the current formal NAV used for premium/discount;
            # adj_nav is retained separately for total-return history.
            "nav": nav_value,
            "adjusted_nav": _number(nav.get("adj_nav")),
            "nav_date": nav_date,
            "adj_factor": _number(adj.get("adj_factor")),
            "adj_factor_date": _clean_scalar(adj.get("trade_date")),
            "iopv": _number(quote.get("iopv")) if same_date_quote else None,
            "iopv_date": quote_date if same_date_quote and quote.get("iopv") is not None else None,
            "iopv_source": "tencent_quote" if same_date_quote and quote.get("iopv") is not None else None,
            "iopv_premium_discount_pct": (
                _number(quote.get("iopv_premium_discount_pct")) if same_date_quote else None
            ),
            "feed_iopv_premium_discount_pct": (
                _number(quote.get("feed_iopv_premium_discount_pct")) if same_date_quote else None
            ),
            "iopv_reconciliation_status": (
                _clean_scalar(quote.get("iopv_reconciliation_status"))
                if same_date_quote else "NO_CURRENT_QUOTE_IOPV"
            ),
            "quote_formal_nav": (
                _number(quote.get("quote_formal_nav")) if same_date_quote else None
            ),
            "premium_discount_pct": (
                round((close / nav_value - 1) * 100, 4)
                if same_day_premium else None
            ),
            "premium_basis_status": (
                "SAME_DAY_CLOSE_VS_FORMAL_NAV"
                if same_day_premium else "NAV_OR_DATE_MISMATCH_DATA_PENDING"
            ),
        }
        row["secondary_market_pricing_status"] = _secondary_market_pricing_status(row, as_of)
        row["data_status"] = _row_status(row, as_of, endpoint_status)
        funds.append(row)

    complete = bool(funds) and all(row["data_status"] == ["COMPLETE"] for row in funds)
    required_endpoint_names = {
        "fund_basic", "fund_daily", "fund_share", "fund_nav", "fund_adj"
    }
    endpoint_failed = any(
        item.get("status") == "ERROR"
        for name, item in endpoint_status.items()
        if name in required_endpoint_names
    )
    snapshot_status = "COMPLETE" if complete else "ETF_DATA_PENDING"
    if endpoint_failed:
        snapshot_status = "DEGRADED"
    if not funds and endpoint_status.get("fund_basic", {}).get("status") == "OK":
        snapshot_status = "ZERO_MATCHING_FUNDS"
    return {
        "schema_version": 1,
        "as_of_date": iso_date,
        "generated_at_bj": datetime.now().astimezone().isoformat(timespec="seconds"),
        "coverage": "selected_codes" if selected_codes else "active_listed_equity_etfs",
        "requested_codes": selected_codes,
        "snapshot_status": snapshot_status,
        "token_source": "env:TUSHARE_TOKEN",
        "endpoint_status": endpoint_status,
        "fund_count": len(funds),
        "passive_offshore_universe": _passive_offshore_summary(funds),
        "funds": funds,
    }


def _validate_snapshot_structure(
    snapshot: dict[str, Any], *, require_nonempty: bool = False
) -> None:
    if not isinstance(snapshot, dict):
        raise RuntimeError("ETF snapshot must be a JSON object")
    funds = snapshot.get("funds")
    offshore = snapshot.get("passive_offshore_universe")
    fund_count = snapshot.get("fund_count")
    if (
        snapshot.get("schema_version") != 1
        or not isinstance(snapshot.get("as_of_date"), str)
        or not isinstance(funds, list)
        or not isinstance(fund_count, int)
        or isinstance(fund_count, bool)
        or fund_count != len(funds)
        or (require_nonempty and fund_count <= 0)
        or not all(
            isinstance(row, dict) and bool(str(row.get("ts_code") or "").strip())
            for row in funds
        )
        or not isinstance(offshore, dict)
        or not isinstance(offshore.get("eligible_codes"), list)
        or offshore.get("eligible_count") != len(offshore.get("eligible_codes", []))
        or not isinstance(snapshot.get("endpoint_status"), dict)
    ):
        raise RuntimeError("ETF snapshot read-back verification failed")


def _write_json_atomic(payload: dict[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        decoded = json.loads(temporary.read_text(encoding="utf-8"))
        temporary.replace(output)
        if json.loads(output.read_text(encoding="utf-8")) != decoded:
            raise RuntimeError("atomic JSON read-back verification failed")
    finally:
        temporary.unlink(missing_ok=True)


def write_snapshot(snapshot: dict[str, Any], output: Path) -> None:
    _validate_snapshot_structure(snapshot)
    _write_json_atomic(snapshot, output)
    _validate_snapshot_structure(json.loads(output.read_text(encoding="utf-8")))


def _is_unusable_empty_universe(snapshot: dict[str, Any]) -> bool:
    """Return whether zero funds came from an unusable universe acquisition.

    ``fund_basic=OK`` makes an empty active universe interpretable and therefore
    writable.  A failed/not-called/missing fund master does not: downstream
    empty endpoint responses cannot prove that the listed ETF universe is zero.
    """
    if snapshot.get("coverage") != "active_listed_equity_etfs":
        return False
    if snapshot.get("fund_count") != 0 or snapshot.get("funds") != []:
        return False
    fund_basic = snapshot.get("endpoint_status", {}).get("fund_basic", {})
    if fund_basic.get("status") == "OK":
        return False
    return str(snapshot.get("snapshot_status") or "").startswith("DEGRADED")


def _load_preservable_last_good(
    output: Path, attempted_snapshot: dict[str, Any]
) -> dict[str, Any] | None:
    try:
        existing = json.loads(output.read_text(encoding="utf-8"))
        _validate_snapshot_structure(existing, require_nonempty=True)
    except (OSError, json.JSONDecodeError, RuntimeError, TypeError, ValueError):
        return None
    if (
        existing.get("as_of_date") != attempted_snapshot.get("as_of_date")
        or existing.get("coverage") != attempted_snapshot.get("coverage")
        or existing.get("requested_codes") != attempted_snapshot.get("requested_codes")
    ):
        return None
    return existing


def persist_snapshot(snapshot: dict[str, Any], output: Path) -> dict[str, Any]:
    """Persist an attempt or preserve a structurally valid same-day snapshot."""
    _validate_snapshot_structure(snapshot)
    last_good = None
    unusable_empty = _is_unusable_empty_universe(snapshot)
    if unusable_empty:
        last_good = _load_preservable_last_good(output, snapshot)
    if last_good is not None:
        return {
            "persistence_status": "PRESERVED_LAST_GOOD",
            "written": False,
            "canonical_snapshot_status": last_good.get("snapshot_status"),
            "canonical_generated_at_bj": last_good.get("generated_at_bj"),
            "canonical_fund_count": last_good.get("fund_count"),
        }

    write_snapshot(snapshot, output)
    if unusable_empty:
        persistence_status = "WRITTEN_FIRST_FAILURE"
    elif str(snapshot.get("snapshot_status") or "").startswith("DEGRADED"):
        persistence_status = "WRITTEN_PARTIAL_DEGRADED"
    else:
        persistence_status = "WRITTEN_REFRESH"
    return {
        "persistence_status": persistence_status,
        "written": True,
        "canonical_snapshot_status": snapshot.get("snapshot_status"),
        "canonical_generated_at_bj": snapshot.get("generated_at_bj"),
        "canonical_fund_count": snapshot.get("fund_count"),
    }


def _attempt_audit(
    snapshot: dict[str, Any], persistence: dict[str, Any], output: Path
) -> dict[str, Any]:
    endpoint_status = snapshot.get("endpoint_status", {})
    failed_endpoints = {
        name: details
        for name, details in endpoint_status.items()
        if isinstance(details, dict) and details.get("status") in {"ERROR", "NOT_CALLED"}
    }
    retry_required = bool(failed_endpoints) or (
        persistence.get("persistence_status") == "PRESERVED_LAST_GOOD"
    )
    return {
        "schema_version": 1,
        "worker": "ashare-etf-market-snapshot",
        "attempted_at_bj": snapshot.get("generated_at_bj"),
        "as_of_date": snapshot.get("as_of_date"),
        "attempt_snapshot_status": snapshot.get("snapshot_status"),
        "attempt_fund_count": snapshot.get("fund_count"),
        "persistence_status": persistence.get("persistence_status"),
        "canonical_path": str(output),
        "canonical_snapshot_status": persistence.get("canonical_snapshot_status"),
        "canonical_generated_at_bj": persistence.get("canonical_generated_at_bj"),
        "canonical_fund_count": persistence.get("canonical_fund_count"),
        "failed_endpoints": failed_endpoints,
        "next_retry": {
            "required": retry_required,
            "reason": (
                "restore provider connectivity and rerun; scheduled refreshes are 11:45 and 19:55 BJ"
                if retry_required else None
            ),
        },
    }


def write_attempt_audit(audit: dict[str, Any], output: Path) -> None:
    _write_json_atomic(audit, output)
    decoded = json.loads(output.read_text(encoding="utf-8"))
    if (
        decoded.get("schema_version") != 1
        or decoded.get("worker") != "ashare-etf-market-snapshot"
        or not isinstance(decoded.get("failed_endpoints"), dict)
        or not isinstance(decoded.get("next_retry"), dict)
    ):
        raise RuntimeError("ETF snapshot attempt audit read-back verification failed")


def _parse_codes(values: Iterable[str]) -> list[str]:
    return [code for value in values for code in value.split(",") if code.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a mechanical Tushare ETF market snapshot")
    parser.add_argument("--date", help="Snapshot date in YYYY-MM-DD or YYYYMMDD; default is local date")
    parser.add_argument("--output", type=Path, help="Output JSON path")
    parser.add_argument("--attempt-output", type=Path, help="Independent attempt/health audit JSON path")
    parser.add_argument("--code", action="append", default=[], help="ETF code; repeat or comma-separate")
    parser.add_argument("--dry-run", action="store_true", help="Build and validate without writing a file")
    args = parser.parse_args()

    codes = _parse_codes(args.code)
    snapshot = build_snapshot(args.date, codes, quote_fetcher=fetch_tencent_etf_quotes)
    _, iso_date = _normalise_date(args.date)
    output = (args.output or DEFAULT_OUTPUT_DIR / f"{iso_date}.json").resolve()
    attempt_output = (
        args.attempt_output
        or (
            DEFAULT_ATTEMPT_DIR / f"ashare_etf_market_snapshot_{iso_date}.json"
            if args.output is None
            else output.with_suffix(output.suffix + ".attempt.json")
        )
    ).resolve()
    if args.dry_run:
        _validate_snapshot_structure(snapshot)
        last_good = (
            _load_preservable_last_good(output, snapshot)
            if _is_unusable_empty_universe(snapshot) else None
        )
        persistence = {
            "persistence_status": (
                "DRY_RUN_WOULD_PRESERVE_LAST_GOOD" if last_good is not None else "DRY_RUN"
            ),
            "written": False,
            "canonical_snapshot_status": (
                last_good.get("snapshot_status") if last_good is not None else None
            ),
            "canonical_generated_at_bj": (
                last_good.get("generated_at_bj") if last_good is not None else None
            ),
            "canonical_fund_count": (
                last_good.get("fund_count") if last_good is not None else None
            ),
        }
    else:
        persistence = persist_snapshot(snapshot, output)
        write_attempt_audit(_attempt_audit(snapshot, persistence, output), attempt_output)
    offshore = snapshot.get("passive_offshore_universe", {})
    print(
        "[ETF_MARKET_SNAPSHOT] "
        f"status={persistence['persistence_status']} "
        f"attempt_status={snapshot['snapshot_status']} date={snapshot['as_of_date']} "
        f"funds={snapshot['fund_count']} "
        f"offshore={offshore.get('eligible_count', 0)} "
        f"iopv_ready={offshore.get('current_iopv_ready_count', 0)} "
        f"roll_forward={offshore.get('roll_forward_required_count', 0)} "
        f"canonical_funds={persistence.get('canonical_fund_count')} "
        f"written={persistence['written']} "
        f"attempt_audit={attempt_output if not args.dry_run else 'DRY_RUN_NOT_WRITTEN'}"
    )
    failed_endpoints = _attempt_audit(snapshot, persistence, output)["failed_endpoints"]
    if failed_endpoints:
        print(
            "[ETF_MARKET_SNAPSHOT_FAILURE] "
            + json.dumps(
                {
                    "attempted_at_bj": snapshot.get("generated_at_bj"),
                    "failed_endpoints": failed_endpoints,
                    "next_retry": "REQUIRED",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
    if persistence["persistence_status"] in {
        "PRESERVED_LAST_GOOD", "DRY_RUN_WOULD_PRESERVE_LAST_GOOD"
    }:
        return PRESERVED_LAST_GOOD_EXIT
    return 2 if str(snapshot["snapshot_status"]).startswith("DEGRADED") else 0


if __name__ == "__main__":
    raise SystemExit(main())
