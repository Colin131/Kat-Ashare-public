#!/usr/bin/env python3
"""Build decision-useful metrics for representative mainland-listed offshore ETFs.

This worker is mechanical and evidence-only.  It complements the broad ETF
snapshot with historical liquidity, formal premium/discount distribution and
NAV-vs-underlying tracking diagnostics.  It never ranks expected returns or
makes an investment decision.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import statistics
from typing import Any, Callable, Iterable
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import etf_market_snapshot as market_snapshot

try:
    from scripts.data.tushare_runtime import create_pro_client
except ModuleNotFoundError:
    from data.tushare_runtime import create_pro_client


ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_DIR = ROOT / "state" / "etf_market_snapshots"
OUTPUT_DIR = ROOT / "state" / "offshore_etf_metrics"
TOKEN_ENV = "TUSHARE_TOKEN"
UA = {"User-Agent": "Mozilla/5.0 KAT-Ashare offshore ETF detail"}


@dataclass(frozen=True)
class ProxyRule:
    family: str
    markers: tuple[str, ...]
    benchmark_source: str
    benchmark_symbol: str
    fx_symbol: str | None
    quality: str


PROXY_RULES: tuple[ProxyRule, ...] = (
    ProxyRule("NASDAQ_100", ("纳斯达克100", "纳指100"), "yahoo", "^NDX", "CNY=X", "EXACT_INDEX_PROXY"),
    ProxyRule("SP_500", ("标普500",), "yahoo", "^GSPC", "CNY=X", "EXACT_INDEX_PROXY"),
    ProxyRule("DOW_JONES", ("道琼斯",), "yahoo", "^DJI", "CNY=X", "EXACT_INDEX_PROXY"),
    ProxyRule("HANG_SENG_TECH", ("恒生科技",), "tencent", "hkHSTECH", "HKDCNY=X", "EXACT_INDEX_PROXY"),
    ProxyRule("HANG_SENG", ("恒生指数", "恒生ETF", "香港恒生"), "tencent", "hkHSI", "HKDCNY=X", "EXACT_INDEX_PROXY"),
    ProxyRule("NIKKEI_225", ("日经225",), "yahoo", "^N225", "JPYCNY=X", "EXACT_INDEX_PROXY"),
    ProxyRule("DAX", ("DAX", "德国"), "yahoo", "^GDAXI", "EURCNY=X", "EXACT_INDEX_PROXY"),
    ProxyRule("KOREA", ("韩国", "韩交所", "KOSPI", "KRX"), "yahoo", "^KS11", "KRWCNY=X", "BROAD_REGION_PROXY"),
    ProxyRule("INDIA", ("印度",), "yahoo", "^NSEI", "INRCNY=X", "BROAD_REGION_PROXY"),
    ProxyRule("BRAZIL", ("巴西",), "yahoo", "^BVSP", "BRLCNY=X", "BROAD_REGION_PROXY"),
    ProxyRule("GLOBAL", ("全球", "MSCI世界", "世界指数"), "yahoo", "ACWI", "CNY=X", "TRADED_ETF_PROXY"),
    ProxyRule("OVERSEAS_CHINA", ("中概", "海外中国", "中国互联网30", "中国新经济行业"), "yahoo", "KWEB", "CNY=X", "TRADED_ETF_PROXY"),
)


def identify_proxy(row: dict[str, Any]) -> ProxyRule | None:
    text = " ".join(str(row.get(key) or "") for key in ("name", "benchmark")).upper()
    for rule in PROXY_RULES:
        if any(marker.upper() in text for marker in rule.markers):
            return rule
    return None


def select_representatives(
    funds: Iterable[dict[str, Any]], limit: int = 12
) -> list[dict[str, Any]]:
    """Select the most liquid ETF per explicit proxy family, without alpha judgment."""
    by_family: dict[str, dict[str, Any]] = {}
    for row in funds:
        if row.get("is_passive_offshore_equity_etf") is not True:
            continue
        rule = identify_proxy(row)
        if rule is None:
            continue
        current = by_family.get(rule.family)
        amount = market_snapshot._number(row.get("turnover_amount")) or -1.0
        current_amount = (
            market_snapshot._number(current.get("turnover_amount")) or -1.0
            if current else -1.0
        )
        if current is None or amount > current_amount:
            by_family[rule.family] = row
    return sorted(
        by_family.values(),
        key=lambda item: market_snapshot._number(item.get("turnover_amount")) or -1.0,
        reverse=True,
    )[:limit]


def _records(value: Any) -> list[dict[str, Any]]:
    return market_snapshot._records(value)


def _fetch_yahoo_daily(symbol: str, start: date, end: date) -> dict[str, float]:
    period1 = int(datetime.combine(start - timedelta(days=5), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    period2 = int(datetime.combine(end + timedelta(days=2), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + urllib.parse.quote(symbol)
        + f"?period1={period1}&period2={period2}&interval=1d&events=history"
    )
    request = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(request, timeout=12) as response:
        data = json.loads(response.read().decode("utf-8"))
    result = data["chart"]["result"][0]
    timezone_name = result.get("meta", {}).get("exchangeTimezoneName") or "UTC"
    try:
        exchange_tz = ZoneInfo(timezone_name)
    except Exception:
        exchange_tz = timezone.utc
    timestamps = result.get("timestamp") or []
    closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
    series: dict[str, float] = {}
    for timestamp, value in zip(timestamps, closes):
        number = market_snapshot._number(value)
        if number is None or number <= 0:
            continue
        day = datetime.fromtimestamp(int(timestamp), exchange_tz).date()
        if start <= day <= end:
            series[day.strftime("%Y%m%d")] = number
    return series


def _fetch_tencent_daily(symbol: str, start: date, end: date) -> dict[str, float]:
    url = (
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
        f"{symbol},day,{start.isoformat()},{end.isoformat()},200,qfq"
    )
    request = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(request, timeout=12) as response:
        data = json.loads(response.read().decode("utf-8"))
    node = data.get("data", {}).get(symbol, {})
    rows = node.get("day") or node.get("qfqday") or []
    return {
        str(row[0]).replace("-", ""): float(row[2])
        for row in rows
        if len(row) >= 3 and market_snapshot._number(row[2]) not in (None, 0)
    }


def fetch_proxy_series(rule: ProxyRule, start: date, end: date) -> tuple[dict[str, float], dict[str, float]]:
    benchmark = (
        _fetch_tencent_daily(rule.benchmark_symbol, start, end)
        if rule.benchmark_source == "tencent"
        else _fetch_yahoo_daily(rule.benchmark_symbol, start, end)
    )
    fx = _fetch_yahoo_daily(rule.fx_symbol, start, end) if rule.fx_symbol else {}
    return benchmark, fx


def _latest_on_or_before(series: dict[str, float], key: str) -> float | None:
    eligible = [item for day, item in series.items() if day <= key]
    return eligible[-1] if eligible else None


def _percentile(values: list[float], probability: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * probability
    lower = math.floor(index)
    upper = math.ceil(index)
    if lower == upper:
        return ordered[lower]
    weight = index - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def calculate_metrics(
    snapshot_row: dict[str, Any],
    daily_rows: Iterable[dict[str, Any]],
    nav_rows: Iterable[dict[str, Any]],
    benchmark_series: dict[str, float],
    fx_series: dict[str, float],
    rule: ProxyRule,
) -> dict[str, Any]:
    daily = {
        str(row.get("trade_date") or ""): row
        for row in daily_rows if row.get("trade_date")
    }
    nav = {
        str(row.get("nav_date") or row.get("ann_date") or ""): row
        for row in nav_rows if row.get("nav_date") or row.get("ann_date")
    }
    matched_premiums: list[float] = []
    for day in sorted(set(daily) & set(nav)):
        close = market_snapshot._number(daily[day].get("close"))
        unit_nav = market_snapshot._number(nav[day].get("unit_nav"))
        if close is not None and unit_nav not in (None, 0):
            matched_premiums.append((close / unit_nav - 1.0) * 100.0)

    recent_daily = sorted(daily.values(), key=lambda row: str(row.get("trade_date") or ""))[-20:]
    turnovers_cny = [
        value * 1000.0
        for row in recent_daily
        if (value := market_snapshot._number(row.get("amount"))) is not None
    ]

    proxy_cny: dict[str, float] = {}
    for day, benchmark_value in sorted(benchmark_series.items()):
        fx_value = _latest_on_or_before(fx_series, day) if rule.fx_symbol else 1.0
        if fx_value not in (None, 0):
            proxy_cny[day] = benchmark_value * float(fx_value)

    nav_levels = {
        day: market_snapshot._number(row.get("adj_nav")) or market_snapshot._number(row.get("unit_nav"))
        for day, row in nav.items()
    }
    matched_days = sorted(day for day, value in nav_levels.items() if value not in (None, 0) and day in proxy_cny)
    tracking_differences: list[float] = []
    for previous, current in zip(matched_days, matched_days[1:]):
        fund_previous = nav_levels[previous]
        fund_current = nav_levels[current]
        proxy_previous = proxy_cny[previous]
        proxy_current = proxy_cny[current]
        if fund_previous and proxy_previous:
            tracking_differences.append(
                float(fund_current) / float(fund_previous)
                - proxy_current / proxy_previous
            )

    exact_proxy = rule.quality == "EXACT_INDEX_PROXY"
    tracking_ready = exact_proxy and len(tracking_differences) >= 20
    if not exact_proxy:
        tracking_status = "PROXY_NOT_TRACKING_GRADE"
    elif tracking_ready:
        tracking_status = "TRACKING_HISTORY_READY"
    else:
        tracking_status = "TRACKING_HISTORY_PENDING"

    pricing_ready = snapshot_row.get("secondary_market_pricing_status") in {
        "CURRENT_QUOTE_IOPV_AVAILABLE", "SAME_DAY_FORMAL_NAV_AVAILABLE"
    }
    fee_ready = snapshot_row.get("management_fee_pct") is not None and snapshot_row.get("trustee_fee_pct") is not None
    spread_ready = snapshot_row.get("spread_bps") is not None
    decision_data_status = (
        "ETF_DD_DATA_READY"
        if pricing_ready and fee_ready and spread_ready and tracking_ready
        else "ETF_DD_DATA_PENDING"
    )

    return {
        "ts_code": snapshot_row.get("ts_code"),
        "name": snapshot_row.get("name"),
        "benchmark": snapshot_row.get("benchmark"),
        "proxy_family": rule.family,
        "proxy_symbol": rule.benchmark_symbol,
        "proxy_quality": rule.quality,
        "fx_symbol": rule.fx_symbol,
        "secondary_market_pricing_status": snapshot_row.get("secondary_market_pricing_status"),
        "iopv": snapshot_row.get("iopv"),
        "iopv_premium_discount_pct": snapshot_row.get("iopv_premium_discount_pct"),
        "spread_bps": snapshot_row.get("spread_bps"),
        "management_fee_pct": snapshot_row.get("management_fee_pct"),
        "trustee_fee_pct": snapshot_row.get("trustee_fee_pct"),
        "current_primary_market_status": snapshot_row.get("current_primary_market_status"),
        "liquidity_observations": len(turnovers_cny),
        "average_turnover_20d_cny": round(statistics.fmean(turnovers_cny), 2) if turnovers_cny else None,
        "minimum_turnover_20d_cny": round(min(turnovers_cny), 2) if turnovers_cny else None,
        "formal_premium_observations": len(matched_premiums),
        "formal_premium_median_pct": round(float(statistics.median(matched_premiums)), 4) if matched_premiums else None,
        "formal_premium_p10_pct": round(float(_percentile(matched_premiums, 0.10)), 4) if matched_premiums else None,
        "formal_premium_p90_pct": round(float(_percentile(matched_premiums, 0.90)), 4) if matched_premiums else None,
        "tracking_observations": len(tracking_differences),
        "tracking_status": tracking_status,
        "mean_daily_tracking_difference_bps": (
            round(statistics.fmean(tracking_differences) * 10_000.0, 4)
            if tracking_differences else None
        ),
        "tracking_error_annualized_pct": (
            round(statistics.stdev(tracking_differences) * math.sqrt(252.0) * 100.0, 4)
            if len(tracking_differences) >= 2 else None
        ),
        "decision_data_status": decision_data_status,
    }


def build_detail(
    snapshot: dict[str, Any],
    *,
    pro_client: Any,
    codes: Iterable[str] | None = None,
    proxy_loader: Callable[[ProxyRule, date, date], tuple[dict[str, float], dict[str, float]]] = fetch_proxy_series,
    max_candidates: int = 12,
) -> dict[str, Any]:
    as_of = datetime.strptime(str(snapshot["as_of_date"]), "%Y-%m-%d").date()
    start = as_of - timedelta(days=120)
    rows_by_code = {str(row.get("ts_code")): row for row in snapshot.get("funds", [])}
    selected_codes = [str(code).strip().upper() for code in (codes or []) if str(code).strip()]
    selected_rows = (
        [rows_by_code[code] for code in selected_codes if code in rows_by_code]
        if selected_codes
        else select_representatives(snapshot.get("funds", []), max_candidates)
    )
    proxy_cache: dict[str, tuple[dict[str, float], dict[str, float]]] = {}
    products: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for row in selected_rows:
        code = str(row.get("ts_code") or "")
        rule = identify_proxy(row)
        if rule is None:
            errors.append({"ts_code": code, "error": "NO_REPRODUCIBLE_PROXY_MAPPING"})
            continue
        try:
            daily_rows = _records(pro_client.fund_daily(
                ts_code=code,
                start_date=start.strftime("%Y%m%d"),
                end_date=as_of.strftime("%Y%m%d"),
                fields="ts_code,trade_date,close,amount",
            ))
            nav_rows = _records(pro_client.fund_nav(
                ts_code=code,
                start_date=start.strftime("%Y%m%d"),
                end_date=as_of.strftime("%Y%m%d"),
                market="E",
                fields="ts_code,ann_date,nav_date,unit_nav,adj_nav",
            ))
            cache_key = rule.family
            if cache_key not in proxy_cache:
                proxy_cache[cache_key] = proxy_loader(rule, start, as_of)
            benchmark_series, fx_series = proxy_cache[cache_key]
            products.append(calculate_metrics(
                row, daily_rows, nav_rows, benchmark_series, fx_series, rule
            ))
        except Exception as exc:
            errors.append({
                "ts_code": code,
                "error": market_snapshot._safe_error(exc, os.environ.get(TOKEN_ENV)),
            })
    ready_count = sum(item.get("decision_data_status") == "ETF_DD_DATA_READY" for item in products)
    status = "READY" if products and ready_count == len(products) and not errors else "PARTIAL_DATA_PENDING"
    if not products and errors:
        status = "DEGRADED"
    return {
        "schema_version": 1,
        "as_of_date": snapshot["as_of_date"],
        "generated_at_bj": datetime.now().astimezone().isoformat(timespec="seconds"),
        "selection_method": "explicit_codes" if selected_codes else "highest_turnover_per_proxy_family",
        "selected_count": len(selected_rows),
        "product_count": len(products),
        "decision_data_ready_count": ready_count,
        "status": status,
        "future_information_guard": "source series are truncated at as_of_date; no later market close is admitted",
        "errors": errors,
        "products": products,
    }


def write_detail(payload: dict[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    decoded = json.loads(temporary.read_text(encoding="utf-8"))
    if decoded.get("product_count") != len(decoded.get("products", [])):
        raise RuntimeError("offshore ETF detail read-back verification failed")
    temporary.replace(output)
    json.loads(output.read_text(encoding="utf-8"))


def _parse_codes(values: Iterable[str]) -> list[str]:
    return [code for value in values for code in value.split(",") if code.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Build representative offshore ETF detail metrics")
    parser.add_argument("--date", help="Snapshot date in YYYY-MM-DD; default local date")
    parser.add_argument("--snapshot", type=Path, help="ETF market snapshot path")
    parser.add_argument("--output", type=Path, help="Output JSON path")
    parser.add_argument("--code", action="append", default=[], help="ETF code; repeat or comma-separate")
    parser.add_argument("--max-candidates", type=int, default=12)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    iso_date = date.fromisoformat(args.date).isoformat() if args.date else date.today().isoformat()
    snapshot_path = args.snapshot or SNAPSHOT_DIR / f"{iso_date}.json"
    if not snapshot_path.exists():
        print(f"[OFFSHORE_ETF_DETAIL] status=DEGRADED missing_snapshot={snapshot_path}")
        return 2
    token = os.environ.get(TOKEN_ENV)
    if not token:
        print("[OFFSHORE_ETF_DETAIL] status=DEGRADED TUSHARE_TOKEN_NOT_SET")
        return 2
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    payload = build_detail(
        snapshot,
        pro_client=create_pro_client(token),
        codes=_parse_codes(args.code),
        max_candidates=max(1, args.max_candidates),
    )
    output = args.output or OUTPUT_DIR / f"{iso_date}.json"
    if not args.dry_run:
        write_detail(payload, output.resolve())
    print(
        "[OFFSHORE_ETF_DETAIL] "
        f"status={payload['status']} date={payload['as_of_date']} "
        f"products={payload['product_count']} ready={payload['decision_data_ready_count']} "
        f"written={not args.dry_run}"
    )
    return 2 if payload["status"] == "DEGRADED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
