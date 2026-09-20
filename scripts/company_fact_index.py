#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""无模型、批量、增量的 A 股公司事实索引。

只持久化公司身份、单点财务/估值快照和结构化事件；禁止行情序列、
投资判断、DD 完成度推断和订单语义。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import os
import pathlib
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence


ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA_VERSION = 1
BUILDER = "scripts/company_fact_index.py"
PROVIDER_SYMBOL_MAP_VERSION = 2
PROVIDER_920_ALIAS_RULE = "TUSHARE_BSE_920_BJ_TO_KAT_COMPAT_SH_V1"
TS_CODE_RE = __import__("re").compile(r"^[0-9]{6}\.(SH|SZ|BJ)$")
PROVIDER_920_BJ_RE = __import__("re").compile(r"^920[0-9]{3}\.BJ$")
CANONICAL_920_SH_RE = __import__("re").compile(r"^920[0-9]{3}\.SH$")
FORBIDDEN_KEYS = {
    "ohlcv", "ohlc", "kline", "klines", "candles", "candlesticks",
    "bars", "price_history", "price_series", "daily_prices", "minute_prices",
    "open", "high", "low", "vol", "volume", "amount",
}

STOCK_BASIC_FIELDS = (
    "ts_code,symbol,name,area,industry,market,exchange,list_status,"
    "list_date,delist_date,is_hs"
)
STOCK_COMPANY_FIELDS = (
    "ts_code,com_name,com_id,exchange,reg_capital,setup_date,province,city,"
    "website,email,employees"
)
VALUATION_FIELDS = (
    "ts_code,trade_date,close,turnover_rate,volume_ratio,pe,pe_ttm,pb,ps,"
    "ps_ttm,dv_ratio,dv_ttm,total_share,float_share,free_share,total_mv,circ_mv"
)
SUSPEND_FIELDS = "ts_code,trade_date,suspend_timing,suspend_type"
FINANCIAL_FIELDS = {
    "income_vip": (
        "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,total_revenue,"
        "revenue,operate_profit,total_profit,n_income,n_income_attr_p,basic_eps,diluted_eps"
    ),
    "balancesheet_vip": (
        "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,total_assets,"
        "total_liab,total_hldr_eqy_exc_min_int,total_cur_assets,total_cur_liab,money_cap"
    ),
    "cashflow_vip": (
        "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,n_cashflow_act,"
        "n_cashflow_inv_act,n_cash_flows_fnc_act,c_cash_equ_end_period"
    ),
    "fina_indicator_vip": (
        "ts_code,ann_date,end_date,eps,dt_eps,profit_dedt,gross_margin,current_ratio,"
        "quick_ratio,debt_to_assets,roe,roe_waa,roa,netprofit_margin,"
        "grossprofit_margin,assets_turn,ocf_to_profit,q_sales_yoy,q_profit_yoy,"
        "q_netprofit_yoy"
    ),
}
EVENT_FIELDS = {
    "forecast_vip": (
        "ts_code,ann_date,end_date,type,p_change_min,p_change_max,net_profit_min,"
        "net_profit_max,last_parent_net,first_ann_date"
    ),
    "express_vip": (
        "ts_code,ann_date,end_date,revenue,operate_profit,total_profit,n_income,"
        "total_assets,total_hldr_eqy_exc_min_int,diluted_eps,diluted_roe,"
        "yoy_net_profit,bps,yoy_sales,yoy_op,yoy_tp,yoy_eps,yoy_roe,growth_assets,"
        "yoy_equity,growth_bps"
    ),
    "dividend": (
        "ts_code,end_date,ann_date,div_proc,stk_div,stk_bo_rate,stk_co_rate,"
        "cash_div,cash_div_tax,record_date,ex_date,pay_date,div_listdate"
    ),
}


class FactIndexError(RuntimeError):
    pass


def _clean(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        return {str(key): _clean(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(child) for child in value]
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if hasattr(value, "item"):
        try:
            return _clean(value.item())
        except (TypeError, ValueError):
            pass
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _json_text(value: Any) -> str:
    return json.dumps(_clean(value), ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def _jsonl_text(rows: Iterable[dict[str, Any]]) -> str:
    return "".join(
        json.dumps(_clean(row), ensure_ascii=False, separators=(",", ":")) + "\n"
        for row in rows
    )


def _atomic_write(path: pathlib.Path, text: str, parser: Any) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        old = path.read_text(encoding="utf-8")
        parser(old)
        if old == text:
            return False
    fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    temp_path = pathlib.Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        parser(text)
        os.replace(temp_path, path)
        read_back = path.read_text(encoding="utf-8")
        if read_back != text:
            raise FactIndexError(f"写后字节校验失败：{path}")
        parser(read_back)
        if "????" in read_back:
            raise FactIndexError(f"写后发现疑似中文乱码：{path}")
        return True
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _parse_jsonl(text: str) -> list[dict[str, Any]]:
    rows = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise FactIndexError(f"JSONL 第 {line_number} 行不是对象")
        rows.append(value)
    return rows


def _load_json(path: pathlib.Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_universe(root: pathlib.Path) -> list[dict[str, Any]]:
    path = root / "state" / "universe" / "ashare_universe.csv"
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = [dict(row) for row in csv.DictReader(handle)]
    seen = set()
    for row in rows:
        symbol = str(row.get("ts_code") or "").upper()
        if not TS_CODE_RE.fullmatch(symbol) or symbol in seen:
            raise FactIndexError(f"universe 含无效或重复 ts_code：{symbol!r}")
        row["ts_code"] = symbol
        seen.add(symbol)
    return rows


def _load_symbols(path: pathlib.Path) -> list[str]:
    payload = _load_json(path)
    values = payload.get("companies") if isinstance(payload, dict) else payload
    if not isinstance(values, list):
        raise FactIndexError("symbols/manifest 必须是数组或含 companies 数组的对象")
    result = []
    for value in values:
        raw = value.get("ts_code") if isinstance(value, dict) else value
        symbol = str(raw or "").upper()
        if not TS_CODE_RE.fullmatch(symbol):
            raise FactIndexError(f"无效 benchmark ts_code：{raw!r}")
        result.append(symbol)
    if len(result) != len(set(result)):
        raise FactIndexError("symbols/manifest 含重复公司")
    return result


def _records(frame: Any) -> list[dict[str, Any]]:
    if frame is None:
        return []
    if isinstance(frame, list):
        rows = frame
    elif hasattr(frame, "to_dict"):
        rows = frame.to_dict(orient="records")
    else:
        raise FactIndexError(f"Tushare 返回类型不受支持：{type(frame).__name__}")
    return [_clean(row) for row in rows if isinstance(row, dict)]


@dataclass(frozen=True)
class ProviderSymbolAlias:
    canonical_ts_code: str
    provider_ts_code: str
    provider_exchange: str | None
    provider_market: str | None
    mapping_rule: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "canonical_ts_code": self.canonical_ts_code,
            "provider_ts_code": self.provider_ts_code,
            "provider_exchange": self.provider_exchange,
            "provider_market": self.provider_market,
            "mapping_rule": self.mapping_rule,
        }


@dataclass
class ProviderSymbolMap:
    provider_to_canonical: dict[str, str]
    canonical_to_provider: dict[str, str]
    aliases: dict[str, ProviderSymbolAlias]

    def canonical(self, provider_ts_code: Any) -> str | None:
        symbol = str(provider_ts_code or "").upper()
        return self.provider_to_canonical.get(symbol)

    def provider(self, canonical_ts_code: Any) -> str | None:
        symbol = str(canonical_ts_code or "").upper()
        return self.canonical_to_provider.get(symbol)


def _build_provider_symbol_map(stock_basic_rows: list[dict[str, Any]]) -> ProviderSymbolMap:
    provider_to_canonical: dict[str, str] = {}
    canonical_to_provider: dict[str, str] = {}
    aliases: dict[str, ProviderSymbolAlias] = {}
    for row in stock_basic_rows:
        provider_symbol = str(row.get("ts_code") or "").upper()
        if not TS_CODE_RE.fullmatch(provider_symbol):
            continue
        canonical_symbol = provider_symbol
        if PROVIDER_920_BJ_RE.fullmatch(provider_symbol):
            provider_exchange = str(row.get("exchange") or "").upper()
            provider_market = str(row.get("market") or "")
            if provider_exchange != "BSE" or provider_market != "北交所":
                raise FactIndexError(
                    f"拒绝未经北交所证据证明的920别名：{provider_symbol} "
                    f"exchange={provider_exchange!r} market={provider_market!r}"
                )
            canonical_symbol = f"{provider_symbol[:6]}.SH"
            aliases[canonical_symbol] = ProviderSymbolAlias(
                canonical_ts_code=canonical_symbol,
                provider_ts_code=provider_symbol,
                provider_exchange=provider_exchange,
                provider_market=provider_market,
                mapping_rule=PROVIDER_920_ALIAS_RULE,
            )
        existing_canonical = provider_to_canonical.get(provider_symbol)
        existing_provider = canonical_to_provider.get(canonical_symbol)
        if existing_canonical and existing_canonical != canonical_symbol:
            raise FactIndexError(f"provider symbol反向映射冲突：{provider_symbol}")
        if existing_provider and existing_provider != provider_symbol:
            raise FactIndexError(f"canonical symbol查询别名冲突：{canonical_symbol}")
        provider_to_canonical[provider_symbol] = canonical_symbol
        canonical_to_provider[canonical_symbol] = provider_symbol
    return ProviderSymbolMap(provider_to_canonical, canonical_to_provider, aliases)


def _canonicalize_rows(
    rows: Iterable[dict[str, Any]],
    symbol_map: ProviderSymbolMap,
) -> list[dict[str, Any]]:
    normalized = []
    for source_row in rows:
        provider_symbol = str(source_row.get("ts_code") or "").upper()
        canonical_symbol = symbol_map.canonical(provider_symbol)
        if not canonical_symbol:
            continue
        row = dict(source_row)
        row["provider_ts_code"] = provider_symbol
        row["ts_code"] = canonical_symbol
        normalized.append(row)
    return normalized


def _query_key(endpoint: str, params: dict[str, Any], fields: str, targets: set[str]) -> str:
    payload = {
        "endpoint": endpoint,
        "params": params,
        "fields": fields,
        "provider_symbol_map_version": PROVIDER_SYMBOL_MAP_VERSION,
        "target_sha256": hashlib.sha256("\n".join(sorted(targets)).encode()).hexdigest(),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()[:24]


@dataclass
class QueryResult:
    endpoint: str
    params: dict[str, Any]
    rows: list[dict[str, Any]]
    fetched_at_bj: str | None
    source: str
    query_key: str
    error: str | None = None
    raw_rows: int = 0


@dataclass
class Collector:
    client: Any
    cache_dir: pathlib.Path
    targets: set[str]
    cache_policy: str
    fetched_at_bj: str
    provider_to_canonical: dict[str, str] = field(default_factory=dict)
    results: list[QueryResult] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    api_calls_by_endpoint: Counter = field(default_factory=Counter)

    def fetch(
        self,
        endpoint: str,
        params: dict[str, Any],
        fields: str,
        *,
        filter_targets: bool = True,
        refresh_cached: bool = False,
        paginate: bool = False,
        page_limit: int = 5000,
    ) -> QueryResult:
        key_params = dict(params)
        if paginate:
            key_params["__page_limit"] = page_limit
        key = _query_key(endpoint, key_params, fields, self.targets)
        cache_path = self.cache_dir / endpoint / f"{key}.json"
        cached = None
        if cache_path.exists():
            try:
                cached = _load_json(cache_path)
            except (OSError, UnicodeError, json.JSONDecodeError):
                self.counts["cache_invalid"] += 1
        if cached is not None and (
            self.cache_policy in {"prefer", "only"}
            or (self.cache_policy == "incremental" and not refresh_cached)
        ):
            self.counts["cache_hits"] += 1
            result = QueryResult(
                endpoint, params, cached.get("rows") or [], cached.get("fetched_at_bj"),
                "cache", key, raw_rows=int(cached.get("raw_rows") or 0),
            )
            self.results.append(result)
            return result
        if self.cache_policy == "only":
            self.counts["cache_misses"] += 1
            result = QueryResult(endpoint, params, [], None, "missing", key, "cache miss")
            self.results.append(result)
            return result

        try:
            raw: list[dict[str, Any]] = []
            offset = 0
            while True:
                call_params = dict(params)
                if paginate:
                    call_params.update({"limit": page_limit, "offset": offset})
                self.counts["api_calls"] += 1
                self.api_calls_by_endpoint[endpoint] += 1
                frame = self.client.query(endpoint, **call_params, fields=fields)
                page = _records(frame)
                self.counts["api_successes"] += 1
                raw.extend(page)
                if not paginate or len(page) < page_limit:
                    break
                offset += page_limit
            selected = raw if not filter_targets else [
                row for row in raw
                if self.provider_to_canonical.get(
                    str(row.get("ts_code") or "").upper(),
                    str(row.get("ts_code") or "").upper(),
                ) in self.targets
            ]
            payload = {
                "schema_version": 1,
                "endpoint": endpoint,
                "params": params,
                "fields": fields.split(","),
                "fetched_at_bj": self.fetched_at_bj,
                "provider_symbol_map_version": PROVIDER_SYMBOL_MAP_VERSION,
                "raw_rows": len(raw),
                "rows": selected,
            }
            _atomic_write(cache_path, _json_text(payload), json.loads)
            self.counts["cache_writes"] += 1
            self.counts["raw_rows"] += len(raw)
            self.counts["selected_rows"] += len(selected)
            result = QueryResult(
                endpoint, params, selected, self.fetched_at_bj, "api", key,
                raw_rows=len(raw),
            )
        except Exception as exc:  # endpoint failures are isolated and audited
            message = f"{type(exc).__name__}: {exc}"
            self.counts["api_failures"] += 1
            if cached is not None:
                self.counts["cache_fallbacks"] += 1
                result = QueryResult(
                    endpoint, params, cached.get("rows") or [], cached.get("fetched_at_bj"),
                    "cache_fallback", key, message,
                    raw_rows=int(cached.get("raw_rows") or 0),
                )
            else:
                result = QueryResult(endpoint, params, [], None, "failed", key, message)
        self.results.append(result)
        return result


def _quarter_periods(as_of: dt.date, count: int) -> list[str]:
    ends = ((3, 31), (6, 30), (9, 30), (12, 31))
    cursor = as_of.year
    values = []
    while len(values) < count:
        for month, day in reversed(ends):
            candidate = dt.date(cursor, month, day)
            if candidate <= as_of:
                values.append(candidate.strftime("%Y%m%d"))
                if len(values) == count:
                    return values
        cursor -= 1
    return values


def _date_range(start: dt.date, end: dt.date) -> Iterable[dt.date]:
    cursor = start
    while cursor <= end:
        yield cursor
        cursor += dt.timedelta(days=1)


def _preferred_latest(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        symbol = str(row.get("ts_code") or "").upper()
        if TS_CODE_RE.fullmatch(symbol):
            grouped[symbol].append(row)
    result = {}
    for symbol, items in grouped.items():
        result[symbol] = max(
            items,
            key=lambda row: (
                str(row.get("end_date") or ""),
                str(row.get("f_ann_date") or row.get("ann_date") or ""),
                str(row.get("report_type") or "") == "1",
            ),
        )
    return result


def _latest_events(rows: list[dict[str, Any]], limit: int = 3) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        symbol = str(row.get("ts_code") or "").upper()
        if TS_CODE_RE.fullmatch(symbol):
            grouped[symbol].append(row)
    return {
        symbol: sorted(
            items,
            key=lambda row: (str(row.get("ann_date") or ""), str(row.get("end_date") or "")),
            reverse=True,
        )[:limit]
        for symbol, items in grouped.items()
    }


def _pick(row: dict[str, Any] | None, fields: str) -> dict[str, Any] | None:
    if not row:
        return None
    return {key: row.get(key) for key in fields.split(",") if key in row}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _is_financial_sector(identity: dict[str, Any]) -> bool:
    industry_text = " ".join(
        str(identity.get(key) or "")
        for key in ("tushare_industry", "sw1_name")
    )
    return any(
        term in industry_text
        for term in ("银行", "保险", "证券", "非银金融", "多元金融")
    )


def _derived_flags(facts: dict[str, Any]) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []

    def add(
        code: str,
        rule: str,
        observed: Any,
        fields: list[str],
        *,
        applicability: str = "ALL_COMPANIES",
    ) -> None:
        flags.append(
            {
                "code": code,
                "rule": rule,
                "observed": observed,
                "source_fields": fields,
                "applicability": applicability,
                "label_semantics": "DESCRIPTIVE_MECHANICAL_LABEL",
                "investment_judgment": False,
                "initial_recall_trigger": False,
                "post_bootstrap_change_may_trigger_research": True,
            }
        )

    financial = facts.get("financial_snapshot") or {}
    income = financial.get("income") or {}
    cashflow = financial.get("cashflow") or {}
    indicators = financial.get("indicators") or {}
    valuation = facts.get("valuation_snapshot") or {}
    events = facts.get("structured_events") or {}
    financial_sector = _is_financial_sector(facts.get("identity") or {})

    net_profit = _number(income.get("n_income_attr_p"))
    if net_profit is not None and net_profit < 0:
        add("NEGATIVE_PARENT_NET_PROFIT", "n_income_attr_p < 0", net_profit, ["facts.financial_snapshot.income.n_income_attr_p"])
    operating_cf = _number(cashflow.get("n_cashflow_act"))
    if operating_cf is not None and operating_cf < 0 and not financial_sector:
        add(
            "NEGATIVE_OPERATING_CASH_FLOW",
            "n_cashflow_act < 0 and company is outside bank/insurance/securities/financial sectors",
            operating_cf,
            ["facts.financial_snapshot.cashflow.n_cashflow_act", "facts.identity.tushare_industry", "facts.identity.sw1_name"],
            applicability="NON_FINANCIAL_COMPANIES_ONLY",
        )
    debt_ratio = _number(indicators.get("debt_to_assets"))
    if debt_ratio is not None and debt_ratio >= 70 and not financial_sector:
        add(
            "DEBT_TO_ASSETS_GE_70",
            "debt_to_assets >= 70 and company is outside bank/insurance/securities/financial sectors",
            debt_ratio,
            ["facts.financial_snapshot.indicators.debt_to_assets", "facts.identity.tushare_industry", "facts.identity.sw1_name"],
            applicability="NON_FINANCIAL_COMPANIES_ONLY",
        )
    sales_yoy = _number(indicators.get("q_sales_yoy"))
    if sales_yoy is not None and sales_yoy <= -20:
        add("QUARTER_REVENUE_YOY_LE_NEG20", "q_sales_yoy <= -20", sales_yoy, ["facts.financial_snapshot.indicators.q_sales_yoy"])
    profit_yoy = _number(indicators.get("q_netprofit_yoy"))
    if profit_yoy is not None and profit_yoy <= -30:
        add("QUARTER_NET_PROFIT_YOY_LE_NEG30", "q_netprofit_yoy <= -30", profit_yoy, ["facts.financial_snapshot.indicators.q_netprofit_yoy"])
    pe_ttm = _number(valuation.get("pe_ttm"))
    if pe_ttm is not None and pe_ttm <= 0:
        add("PE_TTM_LE_ZERO", "pe_ttm <= 0", pe_ttm, ["facts.valuation_snapshot.pe_ttm"])
    if pe_ttm is not None and pe_ttm >= 100:
        add("PE_TTM_GE_100", "pe_ttm >= 100", pe_ttm, ["facts.valuation_snapshot.pe_ttm"])
    pb = _number(valuation.get("pb"))
    if pb is not None and pb >= 10:
        add("PB_GE_10", "pb >= 10", pb, ["facts.valuation_snapshot.pb"])
    forecasts = events.get("forecast") or []
    if forecasts:
        forecast_type = str(forecasts[0].get("type") or "")
        if any(term in forecast_type for term in ("首亏", "续亏")):
            add("FORECAST_LOSS_TYPE", "forecast.type contains 首亏 or 续亏", forecast_type, ["facts.structured_events.forecast[0].type"])
        lo = _number(forecasts[0].get("p_change_min"))
        hi = _number(forecasts[0].get("p_change_max"))
        if lo is not None and hi is not None and abs(hi - lo) >= 50:
            add("FORECAST_CHANGE_RANGE_GE_50PP", "abs(p_change_max-p_change_min) >= 50", [lo, hi], ["facts.structured_events.forecast[0]"])
    expresses = events.get("express") or []
    if expresses:
        yoy = _number(expresses[0].get("yoy_net_profit"))
        if yoy is not None and yoy <= -30:
            add("EXPRESS_NET_PROFIT_YOY_LE_NEG30", "yoy_net_profit <= -30", yoy, ["facts.structured_events.express[0].yoy_net_profit"])
    return sorted(flags, key=lambda item: item["code"])


def _fact_fingerprint(value: Any) -> str:
    raw = json.dumps(_clean(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _change_flags(
    old: dict[str, Any] | None,
    facts: dict[str, Any],
    derived_flags: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not old:
        return [{"code": "NEW_INDEX_ENTRY", "changed_section": "facts"}]
    old_facts = old.get("facts") if isinstance(old.get("facts"), dict) else {}
    result = []
    for section in ("identity", "financial_snapshot", "valuation_snapshot", "structured_events"):
        if _fact_fingerprint(old_facts.get(section)) != _fact_fingerprint(facts.get(section)):
            result.append({"code": f"{section.upper()}_CHANGED", "changed_section": f"facts.{section}"})
    old_codes = {str(flag.get("code")) for flag in old.get("derived_flags") or [] if isinstance(flag, dict)}
    new_codes = {str(flag.get("code")) for flag in derived_flags}
    for code in sorted(new_codes - old_codes):
        result.append({"code": "DERIVED_FLAG_ADDED", "changed_section": "derived_flags", "flag_code": code})
    for code in sorted(old_codes - new_codes):
        result.append({"code": "DERIVED_FLAG_CLEARED", "changed_section": "derived_flags", "flag_code": code})
    return result


def _recall_change_reason(flag: dict[str, Any]) -> str | None:
    if flag.get("code") == "STRUCTURED_EVENTS_CHANGED":
        return "STRUCTURED_EVENTS_CHANGED"
    if flag.get("code") == "DERIVED_FLAG_ADDED" and flag.get("flag_code"):
        return f"DERIVED_FLAG_ADDED:{flag['flag_code']}"
    return None


def _section_freshness(reference: str | None, as_of: dt.date, *, missing: bool = False) -> dict[str, Any]:
    if missing or not reference:
        return {"status": "MISSING", "reference_date": reference, "age_days": None}
    try:
        parsed = dt.datetime.strptime(reference[:8], "%Y%m%d").date()
        age = (as_of - parsed).days
    except ValueError:
        return {"status": "AVAILABLE", "reference_date": reference, "age_days": None}
    return {"status": "FRESH" if age <= 10 else "STALE", "reference_date": reference, "age_days": age}


def _read_previous(path: pathlib.Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    return {row["ts_code"]: row for row in _parse_jsonl(path.read_text(encoding="utf-8"))}


def refresh_index(
    *,
    root: pathlib.Path = ROOT,
    as_of: dt.date,
    output_root: pathlib.Path,
    cache_dir: pathlib.Path,
    symbols: Sequence[str] | None = None,
    cache_policy: str = "refresh",
    report_period_count: int = 4,
    event_lookback_days: int = 120,
    client: Any | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    universe_rows = _load_universe(root)
    universe_map = {row["ts_code"]: row for row in universe_rows}
    local_symbols = set(universe_map)
    requested_symbols = [str(symbol).upper() for symbol in symbols] if symbols is not None else None
    if cache_policy not in {"refresh", "incremental", "prefer", "only"}:
        raise FactIndexError(f"无效 cache_policy：{cache_policy}")
    if client is None:
        try:
            from scripts.data.ashare_router import TushareClient
        except ModuleNotFoundError:
            from data.ashare_router import TushareClient
        client = TushareClient()
    if not getattr(client, "available", True) and cache_policy != "only":
        raise FactIndexError("TUSHARE_TOKEN 未设置")

    fetched_at = f"{as_of.isoformat()}T23:59:59+08:00"
    index_path = output_root / "index.jsonl"
    previous = _read_previous(index_path)
    # stock_basic is the provider universe discovery query. Its cache key is
    # intentionally independent of either the local universe or a benchmark manifest.
    collector = Collector(client, cache_dir, set(), cache_policy, fetched_at)
    stock_basic = collector.fetch(
        "stock_basic", {"exchange": "", "list_status": "L"}, STOCK_BASIC_FIELDS,
        filter_targets=False,
        refresh_cached=cache_policy == "incremental",
    )
    if not stock_basic.rows:
        errors = [
            {
                "endpoint": result.endpoint,
                "params": result.params,
                "error": result.error or "stock_basic(list_status=L) returned no rows",
                "fallback": result.source == "cache_fallback",
            }
            for result in collector.results
        ]
        if previous:
            run = {
                "schema_version": 1,
                "status": "FAILED_PREVIOUS_INDEX_PRESERVED",
                "as_of": as_of.isoformat(),
                "target_policy": "EXPLICIT_SYMBOLS" if requested_symbols is not None else "TUSHARE_CURRENT_LISTED",
                "target_companies": len(requested_symbols) if requested_symbols is not None else len(previous),
                "index_written": False,
                "errors": errors,
                "api": dict(collector.counts),
                "elapsed_seconds": round(time.perf_counter() - started, 3),
            }
            _atomic_write(output_root / "last_run.json", _json_text(run), json.loads)
            return run
        detail = stock_basic.error or "stock_basic(list_status=L) returned no rows"
        raise FactIndexError(f"无法建立 Tushare 当前上市公司目标集合：{detail}")

    symbol_map = _build_provider_symbol_map(stock_basic.rows)
    provider_listed_symbols = set(symbol_map.canonical_to_provider)
    if requested_symbols is None:
        targets = provider_listed_symbols
        target_policy = "TUSHARE_CURRENT_LISTED"
    else:
        resolved = [symbol_map.canonical(symbol) or symbol for symbol in requested_symbols]
        if len(resolved) != len(set(resolved)):
            raise FactIndexError("显式 symbols 经 provider/canonical 规范化后发生重复")
        targets = set(resolved)
        target_policy = "EXPLICIT_SYMBOLS"
        unknown = targets - (provider_listed_symbols | local_symbols)
        if unknown:
            raise FactIndexError(f"显式目标既不在 Tushare 当前 listed 也不在本地 universe：{sorted(unknown)[:5]}")
    if not targets:
        raise FactIndexError("公司事实索引目标集合为空")

    collector.targets = targets
    collector.provider_to_canonical = symbol_map.provider_to_canonical
    provider_only = sorted(provider_listed_symbols - local_symbols)
    local_only = sorted(local_symbols - provider_listed_symbols)
    company_results = [
        collector.fetch("stock_company", {"exchange": exchange}, STOCK_COMPANY_FIELDS)
        for exchange in ("SSE", "SZSE", "BSE")
    ]
    cal = collector.fetch(
        "trade_cal",
        {"exchange": "", "start_date": (as_of - dt.timedelta(days=20)).strftime("%Y%m%d"), "end_date": as_of.strftime("%Y%m%d")},
        "exchange,cal_date,is_open,pretrade_date",
        filter_targets=False,
    )
    open_dates = sorted(
        str(row.get("cal_date")) for row in cal.rows
        if str(row.get("is_open")) in {"1", "1.0", "True", "true"}
    )
    valuation_date = open_dates[-1] if open_dates else as_of.strftime("%Y%m%d")
    valuation = collector.fetch("daily_basic", {"trade_date": valuation_date}, VALUATION_FIELDS)
    suspensions = collector.fetch(
        "suspend_d", {"trade_date": valuation_date}, SUSPEND_FIELDS,
    )

    periods = _quarter_periods(as_of, report_period_count)
    endpoint_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for endpoint, fields in FINANCIAL_FIELDS.items():
        for period_index, period in enumerate(periods):
            endpoint_rows[endpoint].extend(
                collector.fetch(
                    endpoint,
                    {"period": period},
                    fields,
                    refresh_cached=cache_policy == "incremental" and period_index < 2,
                    paginate=True,
                ).rows
            )
    for endpoint in ("forecast_vip", "express_vip"):
        for period_index, period in enumerate(periods):
            endpoint_rows[endpoint].extend(
                collector.fetch(
                    endpoint,
                    {"period": period},
                    EVENT_FIELDS[endpoint],
                    refresh_cached=cache_policy == "incremental" and period_index < 2,
                    paginate=True,
                ).rows
            )
    event_start = as_of - dt.timedelta(days=max(0, event_lookback_days - 1))
    for day in _date_range(event_start, as_of):
        endpoint_rows["dividend"].extend(
            collector.fetch(
                "dividend",
                {"ann_date": day.strftime("%Y%m%d")},
                EVENT_FIELDS["dividend"],
                refresh_cached=cache_policy == "incremental" and day == as_of,
            ).rows
        )

    total_api_failure = (
        collector.counts["api_calls"] > 0
        and not any(
            result.source in {"api", "cache", "cache_fallback"}
            for result in collector.results
        )
    )
    errors = [
        {
            "endpoint": result.endpoint,
            "params": result.params,
            "error": result.error,
            "fallback": result.source == "cache_fallback",
        }
        for result in collector.results if result.error
    ]
    if total_api_failure and previous:
        run = {
            "schema_version": 1,
            "status": "FAILED_PREVIOUS_INDEX_PRESERVED",
            "as_of": as_of.isoformat(),
            "target_companies": len(targets),
            "index_written": False,
            "errors": errors,
            "api": dict(collector.counts),
            "elapsed_seconds": round(time.perf_counter() - started, 3),
        }
        _atomic_write(output_root / "last_run.json", _json_text(run), json.loads)
        return run

    basic_map = _preferred_latest(_canonicalize_rows(stock_basic.rows, symbol_map))
    company_map = _preferred_latest(_canonicalize_rows(
        [row for result in company_results for row in result.rows], symbol_map,
    ))
    valuation_map = _preferred_latest(_canonicalize_rows(valuation.rows, symbol_map))
    suspended_symbols = {
        row["ts_code"] for row in _canonicalize_rows(suspensions.rows, symbol_map)
    }
    latest_financial = {
        endpoint: _preferred_latest(_canonicalize_rows(rows, symbol_map))
        for endpoint, rows in endpoint_rows.items() if endpoint in FINANCIAL_FIELDS
    }
    latest_event = {
        endpoint: _latest_events(_canonicalize_rows(rows, symbol_map))
        for endpoint, rows in endpoint_rows.items() if endpoint in EVENT_FIELDS
    }
    source_by_endpoint: dict[str, list[QueryResult]] = defaultdict(list)
    for result in collector.results:
        source_by_endpoint[result.endpoint].append(result)

    failed_endpoints = {result.endpoint for result in collector.results if result.source in {"failed", "missing"}}
    rows = []
    for symbol in sorted(targets):
        old_facts = (previous.get(symbol) or {}).get("facts") or {}
        local = universe_map.get(symbol) or {}
        basic = basic_map.get(symbol) or {}
        company = company_map.get(symbol) or {}
        provider_ts_code = symbol_map.provider(symbol)
        alias = symbol_map.aliases.get(symbol)
        provider_exchange = basic.get("exchange") or (alias.provider_exchange if alias else None)
        provider_market = basic.get("market") or (alias.provider_market if alias else None)
        identity = {
            "ts_code": symbol,
            "code": basic.get("symbol") or local.get("code") or symbol[:6],
            "exchange": symbol.split(".")[1],
            "provider_ts_code": provider_ts_code,
            "provider_exchange": provider_exchange,
            "provider_market": provider_market,
            "provider_listed_member": symbol in provider_listed_symbols,
            "local_universe_member": symbol in local_symbols,
            "name": basic.get("name") or local.get("name") or symbol,
            "list_status": basic.get("list_status") or None,
            "local_status": local.get("status") or None,
            "list_date": basic.get("list_date") or local.get("list_date") or None,
            "delist_date": basic.get("delist_date") or local.get("delist_date") or None,
            "area": basic.get("area"),
            "tushare_industry": basic.get("industry"),
            "market": basic.get("market"),
            "sw1_code": local.get("sw1_code") or None,
            "sw1_name": local.get("sw1_name") or None,
            "company_registration": _pick(company, STOCK_COMPANY_FIELDS.replace("ts_code,", "")),
        }
        financial = {
            "income": _pick(latest_financial["income_vip"].get(symbol), FINANCIAL_FIELDS["income_vip"]),
            "balance_sheet": _pick(latest_financial["balancesheet_vip"].get(symbol), FINANCIAL_FIELDS["balancesheet_vip"]),
            "cashflow": _pick(latest_financial["cashflow_vip"].get(symbol), FINANCIAL_FIELDS["cashflow_vip"]),
            "indicators": _pick(latest_financial["fina_indicator_vip"].get(symbol), FINANCIAL_FIELDS["fina_indicator_vip"]),
        }
        endpoint_for_section = {
            "income": "income_vip",
            "balance_sheet": "balancesheet_vip",
            "cashflow": "cashflow_vip",
            "indicators": "fina_indicator_vip",
        }
        fallback_previous_sections = []
        for section, endpoint in endpoint_for_section.items():
            old_value = (old_facts.get("financial_snapshot") or {}).get(section)
            if endpoint in failed_endpoints and old_value:
                new_value = financial.get(section)
                new_key = (str((new_value or {}).get("end_date") or ""), str((new_value or {}).get("f_ann_date") or (new_value or {}).get("ann_date") or ""))
                old_key = (str(old_value.get("end_date") or ""), str(old_value.get("f_ann_date") or old_value.get("ann_date") or ""))
                if not new_value or old_key > new_key:
                    financial[section] = old_value
                    fallback_previous_sections.append(f"financial_snapshot.{section}")
        old_identity = old_facts.get("identity") if isinstance(old_facts.get("identity"), dict) else {}
        if failed_endpoints & {"stock_basic", "stock_company"}:
            identity = {**old_identity, **{key: value for key, value in identity.items() if value is not None}}
        valuation_value = _pick(valuation_map.get(symbol), VALUATION_FIELDS)
        if "daily_basic" in failed_endpoints and old_facts.get("valuation_snapshot"):
            valuation_value = old_facts["valuation_snapshot"]
            fallback_previous_sections.append("valuation_snapshot")
        structured_events = {
            "forecast": latest_event.get("forecast_vip", {}).get(symbol, []),
            "express": latest_event.get("express_vip", {}).get(symbol, []),
            "dividend": latest_event.get("dividend", {}).get(symbol, []),
        }
        for section, endpoint in (("forecast", "forecast_vip"), ("express", "express_vip"), ("dividend", "dividend")):
            old_values = (old_facts.get("structured_events") or {}).get(section) or []
            if endpoint in failed_endpoints and old_values:
                merged = {
                    _fact_fingerprint(item): item
                    for item in list(structured_events[section]) + list(old_values)
                }
                structured_events[section] = sorted(
                    merged.values(),
                    key=lambda item: (str(item.get("ann_date") or ""), str(item.get("end_date") or "")),
                    reverse=True,
                )[:3]
                fallback_previous_sections.append(f"structured_events.{section}")
        facts = {
            "identity": identity,
            "financial_snapshot": financial,
            "valuation_snapshot": valuation_value,
            "structured_events": structured_events,
        }
        financial_dates = [
            str((item or {}).get("f_ann_date") or (item or {}).get("ann_date") or "")
            for item in financial.values()
        ]
        fetched_sources = {
            endpoint: sorted({result.fetched_at_bj for result in results if result.fetched_at_bj})
            for endpoint, results in source_by_endpoint.items()
        }
        valuation_freshness = _section_freshness(
            (valuation_value or {}).get("trade_date"),
            as_of,
            missing=not valuation_value,
        )
        if not valuation_value:
            if symbol not in provider_listed_symbols:
                valuation_freshness["missing_reason"] = "NOT_IN_CURRENT_PROVIDER_LISTED_UNIVERSE"
            elif symbol in suspended_symbols:
                valuation_freshness["missing_reason"] = "TUSHARE_SUSPEND_D"
            elif "suspend_d" in failed_endpoints:
                valuation_freshness["missing_reason"] = "TUSHARE_DAILY_BASIC_NO_ROW_SUSPEND_STATUS_UNAVAILABLE"
            else:
                valuation_freshness["missing_reason"] = "TUSHARE_DAILY_BASIC_NO_ROW"
        derived_flags = _derived_flags(facts)
        row = {
            "schema_version": SCHEMA_VERSION,
            "ts_code": symbol,
            "facts": facts,
            "derived_flags": derived_flags,
            "change_flags": _change_flags(previous.get(symbol), facts, derived_flags),
            "freshness": {
                "identity": {"status": "AVAILABLE" if basic or company else "LOCAL_FALLBACK", "as_of": max(fetched_sources.get("stock_basic") or [None])},
                "financial_snapshot": _section_freshness(max(financial_dates or [""]) or None, as_of, missing=not any(financial.values())),
                "valuation_snapshot": valuation_freshness,
                "structured_events": {"status": "SCANNED", "window_start": event_start.isoformat(), "window_end": as_of.isoformat()},
                "fallback_previous_sections": sorted(set(fallback_previous_sections)),
            },
            "provenance": {
                "provider": "Tushare",
                "local_identity_source": "state/universe/ashare_universe.csv",
                "local_identity_used": bool(local),
                "provider_symbol": {
                    "canonical_ts_code": symbol,
                    "provider_ts_code": provider_ts_code,
                    "provider_exchange": provider_exchange,
                    "provider_market": provider_market,
                    "query_alias_used": bool(provider_ts_code and provider_ts_code != symbol),
                    "mapping_rule": (
                        alias.mapping_rule if alias else
                        "IDENTICAL_TS_CODE" if provider_ts_code else
                        "NO_CURRENT_PROVIDER_LISTED_SYMBOL"
                    ),
                },
                "endpoints": fetched_sources,
                "source_run": "last_run.json",
                "token_persisted": False,
            },
            "research_state": {
                "facts_only": True,
                "llm_used": False,
                "dd_complete": False,
                "investment_judgment": False,
                "order_instruction": False,
            },
            "audit": {
                "builder": BUILDER,
                "facts_sha256": _fact_fingerprint(facts),
                "no_market_series_persisted": True,
            },
        }
        rows.append(row)

    errors_by_endpoint = Counter(item["endpoint"] for item in errors)
    coverage_fields = {
        "identity.provider_ts_code": sum(bool(row["facts"]["identity"].get("provider_ts_code")) for row in rows),
        "identity.tushare_industry": sum(bool(row["facts"]["identity"].get("tushare_industry")) for row in rows),
        "identity.company_registration": sum(bool(row["facts"]["identity"].get("company_registration")) for row in rows),
        "financial.income": sum(bool(row["facts"]["financial_snapshot"].get("income")) for row in rows),
        "financial.balance_sheet": sum(bool(row["facts"]["financial_snapshot"].get("balance_sheet")) for row in rows),
        "financial.cashflow": sum(bool(row["facts"]["financial_snapshot"].get("cashflow")) for row in rows),
        "financial.indicators": sum(bool(row["facts"]["financial_snapshot"].get("indicators")) for row in rows),
        "valuation": sum(bool(row["facts"].get("valuation_snapshot")) for row in rows),
        "events.forecast": sum(bool(row["facts"]["structured_events"].get("forecast")) for row in rows),
        "events.express": sum(bool(row["facts"]["structured_events"].get("express")) for row in rows),
        "events.dividend": sum(bool(row["facts"]["structured_events"].get("dividend")) for row in rows),
    }
    coverage_missing = {
        key: [
            row["ts_code"] for row in rows
            if not {
                "identity.provider_ts_code": row["facts"]["identity"].get("provider_ts_code"),
                "identity.tushare_industry": row["facts"]["identity"].get("tushare_industry"),
                "identity.company_registration": row["facts"]["identity"].get("company_registration"),
                "financial.income": row["facts"]["financial_snapshot"].get("income"),
                "financial.balance_sheet": row["facts"]["financial_snapshot"].get("balance_sheet"),
                "financial.cashflow": row["facts"]["financial_snapshot"].get("cashflow"),
                "financial.indicators": row["facts"]["financial_snapshot"].get("indicators"),
                "valuation": row["facts"].get("valuation_snapshot"),
                "events.forecast": row["facts"]["structured_events"].get("forecast"),
                "events.express": row["facts"]["structured_events"].get("express"),
                "events.dividend": row["facts"]["structured_events"].get("dividend"),
            }[key]
        ]
        for key in coverage_fields
    }
    descriptive_label_counts = Counter(
        flag["code"] for row in rows for flag in row["derived_flags"]
    )
    index_written = _atomic_write(index_path, _jsonl_text(rows), _parse_jsonl)
    run = {
        "schema_version": 1,
        "status": "SUCCESS" if not errors else "PARTIAL_SUCCESS",
        "as_of": as_of.isoformat(),
        "target_policy": target_policy,
        "target_companies": len(targets),
        "indexed_companies": len(rows),
        "provider_listed_companies": len(provider_listed_symbols),
        "local_universe_companies": len(local_symbols),
        "provider_only_not_local_universe_count": len(provider_only),
        "provider_only_not_local_universe": provider_only,
        "local_only_not_provider_listed_count": len(local_only),
        "local_only_not_provider_listed": local_only,
        "provider_symbol_alias_count": len(symbol_map.aliases),
        "provider_symbol_aliases": [
            symbol_map.aliases[symbol].as_dict() for symbol in sorted(symbol_map.aliases)
        ],
        "index_written": index_written,
        "index_path": str(index_path),
        "cache_policy": cache_policy,
        "report_periods": periods,
        "valuation_trade_date": valuation_date,
        "event_window": {"start": event_start.isoformat(), "end": as_of.isoformat()},
        "api": dict(collector.counts),
        "api_by_endpoint": dict(collector.api_calls_by_endpoint),
        "cache_by_endpoint": dict(Counter(result.endpoint for result in collector.results if result.source.startswith("cache"))),
        "coverage": {
            key: {"count": count, "percent": round(100 * count / len(rows), 2) if rows else 0.0}
            for key, count in coverage_fields.items()
        },
        "coverage_missing": coverage_missing,
        "descriptive_labelled_companies": sum(bool(row["derived_flags"]) for row in rows),
        "fact_changed_companies": sum(bool(row["change_flags"]) for row in rows),
        "recall_triggered_companies": sum(
            any(_recall_change_reason(flag) for flag in row["change_flags"])
            for row in rows
        ),
        "descriptive_label_counts": dict(descriptive_label_counts),
        "change_flag_counts": dict(Counter(flag["code"] for row in rows for flag in row["change_flags"])),
        "errors": errors,
        "errors_by_endpoint": dict(errors_by_endpoint),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "no_llm": True,
        "no_market_series": True,
    }
    _atomic_write(output_root / "last_run.json", _json_text(run), json.loads)
    validation_errors = validate_index(output_root)
    if validation_errors:
        raise FactIndexError("事实索引写后校验失败：" + " | ".join(validation_errors[:5]))
    return run


def _forbidden(value: Any, path: str = "$") -> list[str]:
    errors = []
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in FORBIDDEN_KEYS or "ohlcv" in normalized or "kline" in normalized:
                errors.append(f"{path}.{key}: 禁止持久化行情序列字段")
            errors.extend(_forbidden(child, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            errors.extend(_forbidden(child, f"{path}[{index}]"))
    return errors


def validate_index(output_root: pathlib.Path) -> list[str]:
    path = output_root / "index.jsonl"
    if not path.exists():
        return [f"缺少事实索引：{path}"]
    errors = []
    try:
        rows = _parse_jsonl(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, FactIndexError) as exc:
        return [str(exc)]
    symbols = []
    required = {"schema_version", "ts_code", "facts", "derived_flags", "change_flags", "freshness", "provenance", "research_state", "audit"}
    for index, row in enumerate(rows, start=1):
        source = f"index.jsonl:{index}"
        symbols.append(row.get("ts_code"))
        missing = required - set(row)
        if missing:
            errors.append(f"{source}: 缺少 {sorted(missing)}")
        if row.get("schema_version") != SCHEMA_VERSION or not TS_CODE_RE.fullmatch(str(row.get("ts_code") or "")):
            errors.append(f"{source}: schema_version 或 ts_code 无效")
        state = row.get("research_state") or {}
        if state.get("llm_used") is not False or state.get("dd_complete") is not False or state.get("order_instruction") is not False:
            errors.append(f"{source}: 事实索引不得声称模型/DD/订单语义")
        identity = ((row.get("facts") or {}).get("identity") or {})
        provider_symbol = ((row.get("provenance") or {}).get("provider_symbol") or {})
        if provider_symbol.get("canonical_ts_code") != row.get("ts_code"):
            errors.append(f"{source}: provenance provider_symbol canonical_ts_code 不一致")
        if identity.get("provider_ts_code") != provider_symbol.get("provider_ts_code"):
            errors.append(f"{source}: identity/provenance provider_ts_code 不一致")
        if identity.get("provider_exchange") != provider_symbol.get("provider_exchange"):
            errors.append(f"{source}: identity/provenance provider_exchange 不一致")
        provider_ts_code = str(identity.get("provider_ts_code") or "")
        if identity.get("provider_listed_member") is True and not provider_ts_code:
            errors.append(f"{source}: provider listed 公司必须记录 provider_ts_code")
        if provider_ts_code.endswith(".BJ"):
            if not PROVIDER_920_BJ_RE.fullmatch(provider_ts_code):
                errors.append(f"{source}: 只允许已证明的920.BJ provider别名")
            if not CANONICAL_920_SH_RE.fullmatch(str(row.get("ts_code") or "")):
                errors.append(f"{source}: 920.BJ 必须反向映射为KAT兼容920.SH")
            if identity.get("provider_exchange") != "BSE":
                errors.append(f"{source}: 920.BJ provider_exchange 必须为BSE")
            if provider_symbol.get("mapping_rule") != PROVIDER_920_ALIAS_RULE:
                errors.append(f"{source}: 920.BJ 缺少明确映射规则")
            if provider_symbol.get("query_alias_used") is not True:
                errors.append(f"{source}: 920.BJ 必须标记query_alias_used")
        for flag_index, flag in enumerate(row.get("derived_flags") or []):
            flag_source = f"{source}.derived_flags[{flag_index}]"
            if not isinstance(flag, dict):
                errors.append(f"{flag_source}: 必须是对象")
                continue
            if flag.get("label_semantics") != "DESCRIPTIVE_MECHANICAL_LABEL":
                errors.append(f"{flag_source}: 必须明确为描述性机械标签")
            if flag.get("investment_judgment") is not False:
                errors.append(f"{flag_source}: 不得表达投资判断")
            if flag.get("initial_recall_trigger") is not False:
                errors.append(f"{flag_source}: 静态标签不得触发首次召回")
        errors.extend(f"{source}: {item}" for item in _forbidden(row))
    if symbols != sorted(set(symbols)):
        errors.append("index.jsonl: ts_code 必须唯一并升序")
    return errors


def build_triggers(output_root: pathlib.Path, as_of: dt.date, destination: pathlib.Path) -> dict[str, Any]:
    rows = _parse_jsonl((output_root / "index.jsonl").read_text(encoding="utf-8"))
    candidates = []
    for row in rows:
        reasons = []
        for flag in row.get("change_flags") or []:
            reason = _recall_change_reason(flag)
            if reason:
                reasons.append(reason)
        if reasons:
            candidates.append({"ts_code": row["ts_code"], "reasons": sorted(set(reasons)), "research_trigger_only": True, "order_instruction": False})
    payload = {
        "schema_version": 1,
        "as_of": as_of.isoformat(),
        "source": "company_fact_index",
        "candidates": candidates,
        "candidate_count": len(candidates),
        "trigger_policy": "POST_BOOTSTRAP_EVENT_CHANGE_OR_NEW_DERIVED_FLAG_ONLY",
        "new_index_entry_is_trigger": False,
        "valuation_snapshot_change_is_trigger": False,
        "order_instruction": False,
    }
    _atomic_write(destination, _json_text(payload), json.loads)
    return payload


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="KAT-Ashare 无模型公司事实索引")
    sub = parser.add_subparsers(dest="command", required=True)
    refresh = sub.add_parser("refresh")
    refresh.add_argument("--as-of", required=True)
    refresh.add_argument("--root", type=pathlib.Path, default=ROOT)
    refresh.add_argument("--output-root", type=pathlib.Path)
    refresh.add_argument("--cache-dir", type=pathlib.Path)
    refresh.add_argument("--symbols-file", type=pathlib.Path)
    refresh.add_argument("--cache-policy", choices=("refresh", "incremental", "prefer", "only"), default="incremental")
    refresh.add_argument("--report-period-count", type=int, default=4)
    refresh.add_argument("--event-lookback-days", type=int, default=120)
    validate = sub.add_parser("validate")
    validate.add_argument("--output-root", type=pathlib.Path, default=ROOT / "research" / "company_fact_index")
    triggers = sub.add_parser("triggers")
    triggers.add_argument("--as-of", required=True)
    triggers.add_argument("--output-root", type=pathlib.Path, default=ROOT / "research" / "company_fact_index")
    triggers.add_argument("--output", type=pathlib.Path, default=ROOT / "research" / "company_fact_index" / "latest_triggers.json")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "validate":
            errors = validate_index(args.output_root)
            print(json.dumps({"ok": not errors, "errors": errors}, ensure_ascii=False, indent=2))
            return int(bool(errors))
        if args.command == "triggers":
            result = build_triggers(args.output_root, dt.date.fromisoformat(args.as_of), args.output)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        output_root = args.output_root or args.root / "research" / "company_fact_index"
        cache_dir = args.cache_dir or output_root / "cache"
        symbols = _load_symbols(args.symbols_file) if args.symbols_file else None
        result = refresh_index(
            root=args.root,
            as_of=dt.date.fromisoformat(args.as_of),
            output_root=output_root,
            cache_dir=cache_dir,
            symbols=symbols,
            cache_policy=args.cache_policy,
            report_period_count=args.report_period_count,
            event_lookback_days=args.event_lookback_days,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") in {"SUCCESS", "PARTIAL_SUCCESS"} else 1
    except (FactIndexError, OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
