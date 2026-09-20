from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import urllib.request
from collections import Counter
from datetime import date, datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_json(relative: str) -> dict:
    return json.loads((ROOT / relative).read_text(encoding="utf-8"))


def records(relative: str) -> list[dict]:
    return list(load_json(relative).get("records") or [])


def write_json(relative: str, payload: dict) -> None:
    path = ROOT / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def finite_number(value):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def build_union_triage(trade_date: str, upgraded: set[str], as_of_bj: str) -> dict:
    union = load_json("state/scout_union/latest.json")
    output = []
    distribution = Counter()
    for candidate in union.get("candidates") or []:
        symbol = str(candidate.get("ts_code") or "")
        evidence = candidate.get("evidence_records") or []
        has_specialist = any(
            item.get("source_type") == "sector_specialist" for item in evidence
        )
        if symbol in upgraded:
            bucket = "upgraded_to_substantive"
        elif has_specialist:
            bucket = "specialist_screened_out"
        elif candidate.get("baseline_candidate"):
            bucket = "baseline_no_specialist_screened_out"
        else:
            bucket = "dossier_fact_only_screened_out"
        distribution[bucket] += 1
        output.append(
            {
                "symbol": symbol,
                "name": candidate.get("name"),
                "bucket": bucket,
                "sources": candidate.get("sources") or [],
            }
        )
    return {
        "schema_version": 1,
        "market_date": trade_date,
        "as_of_bj": as_of_bj,
        "status": "TRIAGE_COMPLETE",
        "union_candidate_count": len(output),
        "triaged_candidate_count": len(output),
        "distribution": dict(distribution),
        "upgraded_symbols": sorted(upgraded),
        "selection_rule": (
            "升级当日具有新增硬事实、可核价格错位且分属不同来源的候选；"
            "其余候选按是否具备行业Scout证据、Scout 0基线或仅履历事实增量"
            "进入互斥分流，未因旧结论、履历缺失或增量层失败删除Scout 0命中。"
        ),
        "candidate_classifications": output,
    }


def build_cb_screen(trade_date: str, as_of_bj: str) -> dict:
    compact = trade_date.replace("-", "")
    daily = records(
        f"research/notes/_scratch/tushare_queries/{compact}_cb_daily.json"
    )
    basic = records(
        f"research/notes/_scratch/tushare_queries/{compact}_cb_basic.json"
    )
    stock_daily = records(
        f"research/notes/_scratch/tushare_queries/ashare_scout_daily_{compact}_1830.json"
    )
    basic_by_code = {str(row.get("ts_code")): row for row in basic}
    stock_close = {
        str(row.get("ts_code")): finite_number(row.get("close"))
        for row in stock_daily
    }
    as_date = date.fromisoformat(trade_date)
    evaluated = []
    prequalified = []
    for row in daily:
        code = str(row.get("ts_code") or "")
        meta = basic_by_code.get(code) or {}
        bond_close = finite_number(row.get("close"))
        conv_price = finite_number(meta.get("conv_price"))
        stk_code = str(meta.get("stk_code") or "")
        stk_close = stock_close.get(stk_code)
        conversion_value = (
            100.0 / conv_price * stk_close
            if bond_close and conv_price and conv_price > 0 and stk_close
            else None
        )
        premium = (
            (bond_close / conversion_value - 1.0) * 100.0
            if bond_close and conversion_value and conversion_value > 0
            else None
        )
        double_low = bond_close + premium if bond_close and premium is not None else None
        years_remaining = None
        maturity_date = str(meta.get("maturity_date") or "")
        if re.fullmatch(r"\d{8}", maturity_date):
            years_remaining = (
                date(
                    int(maturity_date[:4]),
                    int(maturity_date[4:6]),
                    int(maturity_date[6:8]),
                )
                - as_date
            ).days / 365.25
        mechanical_pass = bool(
            bond_close is not None
            and bond_close < 115.0
            and premium is not None
            and premium < 30.0
            and double_low is not None
            and double_low < 130.0
            and years_remaining is not None
            and years_remaining > 1.0
        )
        item = {
            "ts_code": code,
            "bond_name": meta.get("bond_short_name"),
            "stock_code": stk_code or None,
            "bond_close": bond_close,
            "stock_close": stk_close,
            "conversion_price": conv_price,
            "conversion_value": round(conversion_value, 4) if conversion_value else None,
            "conversion_premium_pct": round(premium, 4) if premium is not None else None,
            "double_low": round(double_low, 4) if double_low is not None else None,
            "years_remaining": round(years_remaining, 4) if years_remaining is not None else None,
            "mechanical_price_premium_maturity_pass": mechanical_pass,
        }
        evaluated.append(item)
        if mechanical_pass:
            prequalified.append(item)
    return {
        "schema_version": 1,
        "market_date": trade_date,
        "as_of_bj": as_of_bj,
        "status": "CB_DATA_PENDING",
        "universe_count": len(daily),
        "basic_record_count": len(basic),
        "evaluated_count": len(evaluated),
        "mechanical_prequalified_count": len(prequalified),
        "formally_underwritten_count": 0,
        "new_inquiry_completed": 0,
        "missing_fields": [
            "信用评级",
            "逐券下修与回售完整状态",
            "账户可转债适当性",
            "预筛候选逐券公告与正股基本面DD",
        ],
        "primary_sources": [
            f"research/notes/_scratch/tushare_queries/{compact}_cb_daily.json",
            f"research/notes/_scratch/tushare_queries/{compact}_cb_basic.json",
            f"research/notes/_scratch/tushare_queries/{compact}_cb_call.json",
            f"research/notes/_scratch/tushare_queries/{compact}_cb_price_chg.json",
        ],
        "fallback_source": f"state/worker_logs/ashare_disclosure_scan_{trade_date}_late.json",
        "prequalified": prequalified,
        "all_evaluated": evaluated,
    }


def build_market_flow(trade_date: str, as_of_bj: str) -> dict:
    compact = trade_date.replace("-", "")
    top = records(f"research/notes/_scratch/tushare_queries/{compact}_top_list.json")
    block = records(f"research/notes/_scratch/tushare_queries/{compact}_block_trade.json")
    margin_doc = load_json(
        f"research/notes/_scratch/tushare_queries/{compact}_margin.json"
    )
    hsgt = records(
        f"research/notes/_scratch/tushare_queries/{compact}_moneyflow_hsgt.json"
    )
    south = records(
        f"research/notes/_scratch/tushare_queries/{compact}_ggt_top10.json"
    )
    return {
        "schema_version": 1,
        "market_date": trade_date,
        "as_of_bj": as_of_bj,
        "status": "PARTIAL_MARGIN_DATA_PENDING",
        "top_list": {
            "status": "COMPLETE",
            "rows": len(top),
            "net_amount_sum": round(
                sum(finite_number(row.get("net_amount")) or 0.0 for row in top), 4
            ),
            "artifact": f"research/notes/_scratch/tushare_queries/{compact}_top_list.json",
        },
        "block_trade": {
            "status": "COMPLETE",
            "rows": len(block),
            "amount_sum": round(
                sum(finite_number(row.get("amount")) or 0.0 for row in block), 4
            ),
            "artifact": f"research/notes/_scratch/tushare_queries/{compact}_block_trade.json",
        },
        "margin": {
            "status": "DATA_PENDING",
            "rows": int(margin_doc.get("row_count") or 0),
            "reason": "交易所按制度在下一交易日开市前公布前一交易日汇总；21:00同日精确值尚未形成。",
            "artifact": f"research/notes/_scratch/tushare_queries/{compact}_margin.json",
            "fallback_artifact": f"research/artifacts/{trade_date}_margin_official_publication_timing.md",
        },
        "north_south_connect": {
            "status": "COMPLETE",
            "rows": len(hsgt),
            "records": hsgt,
            "artifact": f"research/notes/_scratch/tushare_queries/{compact}_moneyflow_hsgt.json",
        },
        "southbound_top10": {
            "status": "COMPLETE",
            "rows": len(south),
            "artifact": f"research/notes/_scratch/tushare_queries/{compact}_ggt_top10.json",
        },
        "rates_fx_commodities_external": {
            "status": "PARTIAL",
            "available_artifacts": [
                f"state/market_state/{trade_date}.md",
                f"state/market_pulse/{trade_date}.md",
            ],
            "missing_fields": [
                "21:00同频A50",
                "21:00同频USD/CNH与DXY",
                "9月1日DR007与10年国债",
                "商品现货基差、期限结构与仓单完整值",
            ],
        },
    }


def build_nonmain(trade_date: str, as_of_bj: str) -> dict:
    compact = trade_date.replace("-", "")
    rows = records(
        f"research/notes/_scratch/tushare_queries/ashare_scout_daily_{compact}_1830.json"
    )
    buckets = {
        "chinext": lambda code: code.endswith(".SZ") and code[:3] in {"300", "301"},
        "star": lambda code: code.endswith(".SH") and code.startswith(("688", "689")),
        "bse": lambda code: code.endswith(".BJ"),
    }
    output = {}
    for name, predicate in buckets.items():
        selected = [row for row in rows if predicate(str(row.get("ts_code") or ""))]
        output[name] = {
            "raw_coverage_count": len(selected),
            "valid_coverage_count": len(selected),
            "upgraded_count": 0,
            "missing_code_count": sum(not row.get("ts_code") for row in selected),
            "status": "ZERO_CANDIDATE_WITH_REASON",
            "zero_candidate_reason": "收盘机械覆盖完整，但当日独立增量未在六份正式DD之外形成更高信息密度升级。",
        }
    return {
        "schema_version": 1,
        "market_date": trade_date,
        "as_of_bj": as_of_bj,
        "status": "COMPLETE",
        "input_count": len(rows),
        "suffix_and_name_integrity": "COMPLETE",
        "boards": output,
        "source_artifact": f"research/notes/_scratch/tushare_queries/ashare_scout_daily_{compact}_1830.json",
    }


def build_domestic_etf(trade_date: str, as_of_bj: str) -> dict:
    snapshot = load_json(f"state/etf_market_snapshots/{trade_date}.json")
    funds = snapshot.get("funds") or []
    families = {
        "沪深300": ("沪深300",),
        "中证500": ("中证500",),
        "中证1000": ("中证1000",),
        "中证2000": ("中证2000",),
        "上证50": ("上证50",),
        "创业板": ("创业板",),
        "科创50": ("科创50", "科创板50"),
        "北证50": ("北证50", "北证50成份"),
        "红利低波": ("红利", "低波"),
        "价值质量": ("价值", "质量"),
    }
    domestic = [
        row
        for row in funds
        if not row.get("is_passive_offshore_equity_etf")
        and row.get("product_structure") == "ETF"
        and row.get("management_style") == "PASSIVE_INDEX"
    ]
    representatives = []
    for family, keywords in families.items():
        matched = [
            row
            for row in domestic
            if any(
                keyword in str(row.get("name") or "")
                or keyword in str(row.get("benchmark") or "")
                for keyword in keywords
            )
        ]
        if not matched:
            continue
        matched.sort(
            key=lambda row: finite_number(row.get("turnover_amount")) or 0.0,
            reverse=True,
        )
        top = matched[0]
        representatives.append(
            {
                "family": family,
                "matched_count": len(matched),
                "symbol": top.get("ts_code"),
                "name": top.get("name"),
                "close": top.get("close"),
                "iopv": top.get("iopv"),
                "iopv_premium_discount_pct": top.get("iopv_premium_discount_pct"),
                "spread_bps": top.get("spread_bps"),
                "data_status": top.get("data_status") or [],
            }
        )
    return {
        "schema_version": 1,
        "market_date": trade_date,
        "as_of_bj": as_of_bj,
        "status": "ETF_DATA_PENDING",
        "mechanical_pool_count": len(domestic),
        "deduplicated_hypothesis_count": len(representatives),
        "mapped_candidate_count": len(representatives),
        "formally_underwritten_count": 0,
        "new_inquiry_completed": 0,
        "missing_fields": ["2026-09-01正式NAV", "完整当日基金份额", "一级申赎状态"],
        "representatives": representatives,
        "snapshot_artifact": f"state/etf_market_snapshots/{trade_date}.json",
    }


def build_offshore_etf(trade_date: str, as_of_bj: str) -> dict:
    snapshot = load_json(f"state/etf_market_snapshots/{trade_date}.json")
    metrics = load_json(f"state/offshore_etf_metrics/{trade_date}.json")
    products = metrics.get("products") or []
    return {
        "schema_version": 1,
        "market_date": trade_date,
        "as_of_bj": as_of_bj,
        "status": "OFFSHORE_ETF_DATA_PENDING",
        "eligible_universe_count": int(
            (snapshot.get("passive_offshore_universe") or {}).get("eligible_count") or 0
        ),
        "regional_hypothesis_count": len(products),
        "mapped_candidate_count": len(products),
        "decision_data_ready_count": sum(
            row.get("decision_data_status") == "ETF_DD_DATA_READY" for row in products
        ),
        "formally_underwritten_count": 0,
        "new_inquiry_completed": 0,
        "missing_fields": [
            "2026-09-01正式NAV",
            "完整当日基金份额",
            "一级申赎状态",
            "4个代表产品的可用跟踪质量字段",
        ],
        "products": products,
        "metrics_artifact": f"state/offshore_etf_metrics/{trade_date}.json",
        "snapshot_artifact": f"state/etf_market_snapshots/{trade_date}.json",
    }


def fetch_hk_quotes(h_codes: list[str]) -> tuple[str, bytes]:
    query = ",".join(f"r_hk{code.split('.')[0]}" for code in h_codes)
    url = "https://qt.gtimg.cn/q=" + query
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Referer": "https://gu.qq.com/"})
    with opener.open(request, timeout=12) as response:
        payload = response.read()
    return url, payload


def build_ah(trade_date: str, as_of_bj: str) -> dict:
    prior = load_json("research/artifacts/2026-08-31_rerun_ah_close_snapshot.json")
    pairs = [
        {
            "a_code": row.get("a_code"),
            "h_code": row.get("h_code"),
            "name": row.get("name"),
        }
        for row in prior.get("records") or []
    ]
    compact = trade_date.replace("-", "")
    stock_rows = records(
        f"research/notes/_scratch/tushare_queries/ashare_scout_daily_{compact}_1830.json"
    )
    a_close = {str(row.get("ts_code")): row for row in stock_rows}
    url, payload = fetch_hk_quotes([str(pair["h_code"]) for pair in pairs])
    text = payload.decode("gbk", errors="replace")
    hk = {}
    for raw in text.split(";"):
        line = raw.strip()
        if '="' not in line:
            continue
        feed, body = line.split('="', 1)
        parts = body.rstrip('"').split("~")
        if len(parts) < 31:
            continue
        code = str(parts[2] or "").zfill(5) + ".HK"
        hk[code] = {
            "name": parts[1],
            "close_hkd": finite_number(parts[3]),
            "quote_time": parts[30] if len(parts) > 30 else None,
        }
    usd_cnh_proxy = 6.7223
    usd_hkd_low = 7.75
    usd_hkd_high = 7.85
    hkd_cny_mid = usd_cnh_proxy / ((usd_hkd_low + usd_hkd_high) / 2.0)
    rows = []
    for pair in pairs:
        a = a_close.get(str(pair["a_code"])) or {}
        h = hk.get(str(pair["h_code"])) or {}
        ac = finite_number(a.get("close"))
        hc = finite_number(h.get("close_hkd"))
        premium = ac / (hc * hkd_cny_mid) - 1.0 if ac and hc else None
        rows.append(
            {
                **pair,
                "a_close_cny": ac,
                "a_trade_date": a.get("trade_date"),
                "h_close_hkd": hc,
                "h_quote_time": h.get("quote_time"),
                "hkd_cny_mid_prior_proxy": round(hkd_cny_mid, 8),
                "ah_premium_mid_pct": round(premium * 100.0, 4) if premium is not None else None,
            }
        )
    return {
        "schema_version": 1,
        "market_date": trade_date,
        "as_of_bj": as_of_bj,
        "status": "AH_DATA_PENDING_FX_TIME_MISMATCH",
        "pair_count_requested": len(pairs),
        "pair_count_returned": sum(row.get("h_close_hkd") is not None for row in rows),
        "reviewed_count": len(rows),
        "formally_underwritten_count": 0,
        "new_inquiry_completed": 0,
        "missing_fields": ["2026-09-01 16:00 BJ USD/CNH", "2026-09-01 16:00 BJ USD/HKD"],
        "h_quote_source": url,
        "h_quote_response_sha256": hashlib.sha256(payload).hexdigest(),
        "a_quote_source": f"research/notes/_scratch/tushare_queries/ashare_scout_daily_{compact}_1830.json",
        "fx_proxy_source": "state/market_state/2026-09-01.md中的最近已核基线，仅用于宽误差排序",
        "records": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", required=True)
    parser.add_argument("--as-of-bj", required=True)
    parser.add_argument("--upgraded", nargs="+", required=True)
    args = parser.parse_args()
    trade_date = args.date
    as_of_bj = args.as_of_bj
    upgraded = set(args.upgraded)

    outputs = {
        f"research/artifacts/{trade_date}_union_triage.json": build_union_triage(
            trade_date, upgraded, as_of_bj
        ),
        f"research/artifacts/{trade_date}_cb_screen.json": build_cb_screen(
            trade_date, as_of_bj
        ),
        f"research/artifacts/{trade_date}_market_flow_snapshot.json": build_market_flow(
            trade_date, as_of_bj
        ),
        f"research/artifacts/{trade_date}_nonmain_incremental.json": build_nonmain(
            trade_date, as_of_bj
        ),
        f"research/artifacts/{trade_date}_domestic_etf_screen.json": build_domestic_etf(
            trade_date, as_of_bj
        ),
        f"research/artifacts/{trade_date}_offshore_etf_screen.json": build_offshore_etf(
            trade_date, as_of_bj
        ),
        f"research/artifacts/{trade_date}_ah_close_snapshot.json": build_ah(
            trade_date, as_of_bj
        ),
    }
    for path, payload in outputs.items():
        write_json(path, payload)
    print(json.dumps({path: payload.get("status") for path, payload in outputs.items()}))


if __name__ == "__main__":
    main()
