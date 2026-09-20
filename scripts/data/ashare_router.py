#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""A-share data router for KAT-Ashare.

Policy:
- KAT-Ashare owns all derived outputs under this repository.
- Daily work is Tushare-first and online-first: live/near-live quotes,
  disclosures, flows, and catalysts should come from Tushare subscription data
  when available, then online fallbacks, before offline snapshots.
- An optional KKQUANT_DATA_DIR is a read-only batch/history/backtest data lake, not the
  primary source for current decisions.
- Tushare is optional and key-gated through TUSHARE_TOKEN; never persist tokens.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

import pandas as pd

try:
    from .tushare_runtime import create_pro_client, tushare_network_scope
except ImportError:  # direct execution: python scripts/data/ashare_router.py
    from tushare_runtime import create_pro_client, tushare_network_scope

ROOT = Path(__file__).resolve().parents[2]

TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="
TENCENT_BATCH_SIZE = 80
TENCENT_HEADERS = {"User-Agent": "Mozilla/5.0 KAT-Ashare data router"}


def _project_env_value(name: str) -> str | None:
    env_path = ROOT / ".env.local"
    if not env_path.exists():
        return None
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == name:
                return value.strip().strip('"').strip("'") or None
    except OSError:
        return None
    return None


def _project_env_token() -> str | None:
    return _project_env_value("TUSHARE_TOKEN")


_configured_kkquant_data = os.environ.get("KKQUANT_DATA_DIR") or _project_env_value(
    "KKQUANT_DATA_DIR"
)
DEFAULT_KKQUANT_DATA = (
    Path(_configured_kkquant_data).expanduser()
    if _configured_kkquant_data
    else ROOT / "research" / "data"
)


def _json_default(obj):
    if isinstance(obj, (pd.Timestamp, datetime)):
        return obj.isoformat()
    return str(obj)


def _read_parquet(path: Path) -> pd.DataFrame:
    return pd.read_parquet(path)


def plain_code(symbol: str) -> str:
    s = str(symbol).strip().upper()
    m = re.search(r"(\d{6})", s)
    if not m:
        raise ValueError(f"not an A-share code: {symbol!r}")
    return m.group(1)


def exchange_for_code(code: str) -> str:
    c = plain_code(code)
    if c.startswith(("6", "5", "9")):
        return "SH"
    if c.startswith(("8", "4")):
        return "BJ"
    return "SZ"


def ts_code(symbol: str) -> str:
    raw = str(symbol).strip().upper()
    explicit = re.fullmatch(r"(\d{6})\.(SH|SZ|BJ)", raw)
    if explicit:
        return f"{explicit.group(1)}.{explicit.group(2)}"
    c = plain_code(raw)
    return f"{c}.{exchange_for_code(c)}"


def akshare_code(symbol: str) -> str:
    return plain_code(symbol)


def code_from_ts(symbol: str) -> str:
    return plain_code(symbol)


def _tencent_symbol(symbol: str) -> str:
    normalized = ts_code(symbol)
    # Dashboard compatibility alias for CSI 300. Tencent's actual index symbol
    # is sh000300, while the historical dashboard alias is 399300.SZ.
    if normalized == "399300.SZ":
        return "sh000300"
    code, exchange = normalized.split(".", 1)
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(exchange)
    if prefix is None:
        raise ValueError(f"unsupported Tencent exchange: {exchange!r}")
    return prefix + code


def _number(value):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if pd.notna(parsed) else None


def _path_stats(path: Path) -> dict:
    if not path.exists():
        return {"exists": False}
    if path.is_file():
        return {
            "exists": True,
            "type": "file",
            "bytes": path.stat().st_size,
            "mtime": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
        }
    parquet_count = sum(1 for _ in path.rglob("*.parquet"))
    return {
        "exists": True,
        "type": "dir",
        "parquet_count": parquet_count,
        "mtime": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
    }


@dataclass(frozen=True)
class KkquantReadOnlyStore:
    data_dir: Path = DEFAULT_KKQUANT_DATA

    def __post_init__(self):
        resolved = self.data_dir.resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"kkquant data dir not found: {resolved}")
        object.__setattr__(self, "data_dir", resolved)

    def path(self, *parts: str) -> Path:
        p = (self.data_dir.joinpath(*parts)).resolve()
        root = self.data_dir.resolve()
        if not str(p).lower().startswith(str(root).lower()):
            raise ValueError(f"refusing path outside kkquant data dir: {p}")
        return p

    def catalog(self) -> dict:
        keys = {
            "stock_list": self.path("basic", "stock_list.parquet"),
            "st_blacklist": self.path("basic", "st_blacklist.parquet"),
            "industry_sw1": self.path("industry", "sw1.parquet"),
            "industry_sw1_mapping": self.path("industry", "sw1_stock_mapping.parquet"),
            "industry_sw_snapshot": self.path("industry", "sw_stock_mapping.parquet"),
            "daily": self.path("daily"),
            "valuation": self.path("valuation"),
            "limit_updown": self.path("limit_updown"),
            "northbound": self.path("northbound"),
            "margin": self.path("margin"),
            "financials": self.path("financials"),
            "constituents": self.path("constituents"),
        }
        return {k: str(v) for k, v in keys.items()} | {
            "_stats": {k: _path_stats(v) for k, v in keys.items()},
            "_data_dir": str(self.data_dir),
            "_read_only": True,
        }

    def stock_list(self, listed_only: bool = True) -> pd.DataFrame:
        df = _read_parquet(self.path("basic", "stock_list.parquet")).copy()
        if listed_only and "status" in df.columns:
            df = df[df["status"] == "listed"].copy()
        df["code"] = df["code"].astype(str).str.zfill(6)
        df["ts_code"] = df["code"].map(ts_code)
        df["exchange"] = df["code"].map(exchange_for_code)
        return df.reset_index(drop=True)

    def st_blacklist(self) -> pd.DataFrame:
        p = self.path("basic", "st_blacklist.parquet")
        if not p.exists():
            return pd.DataFrame(columns=["code", "start_date", "end_date"])
        df = _read_parquet(p).copy()
        if "code" in df.columns:
            df["code"] = df["code"].astype(str).str.zfill(6)
        return df

    def industry_map(self) -> pd.DataFrame:
        p = self.path("industry", "sw1_stock_mapping.parquet")
        if not p.exists():
            return pd.DataFrame(columns=["code", "name", "industry_code", "industry_name"])
        df = _read_parquet(p).copy()
        if "code" in df.columns:
            df["code"] = df["code"].astype(str).str.zfill(6)
        df = df.rename(columns={
            "industry_code": "sw1_code",
            "industry_name": "sw1_name",
        })
        keep = [c for c in ["code", "name", "sw1_code", "sw1_name"] if c in df.columns]
        return df[keep].drop_duplicates("code")

    def universe(self) -> pd.DataFrame:
        stocks = self.stock_list(listed_only=True)
        industry = self.industry_map()
        if not industry.empty:
            stocks = stocks.merge(industry[["code", "sw1_code", "sw1_name"]], on="code", how="left")
        st = self.st_blacklist()
        active_st = set()
        if not st.empty:
            today = pd.Timestamp.today().normalize()
            start = pd.to_datetime(st.get("start_date"), errors="coerce")
            end = pd.to_datetime(st.get("end_date"), errors="coerce").fillna(pd.Timestamp.max)
            active_st = set(st.loc[(start <= today) & (end >= today), "code"].astype(str).str.zfill(6))
        stocks["is_st_history"] = stocks["code"].isin(set(st.get("code", []))) if not st.empty else False
        stocks["is_active_st_by_blacklist"] = stocks["code"].isin(active_st)
        cols = [
            "ts_code", "code", "exchange", "name", "status", "list_date", "delist_date",
            "sw1_code", "sw1_name", "is_st_history", "is_active_st_by_blacklist",
        ]
        cols = [c for c in cols if c in stocks.columns]
        return stocks[cols].sort_values(["exchange", "code"]).reset_index(drop=True)

    def daily(self, symbol: str, start: str | None = None, end: str | None = None) -> pd.DataFrame:
        code = plain_code(symbol)
        p = self.path("daily", f"{code}.parquet")
        if not p.exists():
            return pd.DataFrame()
        df = _read_parquet(p).copy()
        if df.index.name == "date":
            df = df.reset_index()
        if start:
            df = df[pd.to_datetime(df["date"]) >= pd.to_datetime(start)]
        if end:
            df = df[pd.to_datetime(df["date"]) <= pd.to_datetime(end)]
        df["ts_code"] = ts_code(code)
        return df.reset_index(drop=True)


class TushareClient:
    """Small Tushare wrapper. Token is read locally and never printed."""

    def __init__(self, token: str | None = None):
        self.token = token or os.environ.get("TUSHARE_TOKEN") or _project_env_token()
        self._pro = None

    @property
    def available(self) -> bool:
        return bool(self.token)

    def pro(self):
        if not self.token:
            raise RuntimeError("TUSHARE_TOKEN is not set")
        if self._pro is None:
            self._pro = create_pro_client(self.token)
        return self._pro

    def stock_basic(self) -> pd.DataFrame:
        return self.pro().stock_basic(
            list_status="L",
            fields="ts_code,symbol,name,area,industry,market,exchange,list_date",
        )

    def trade_cal(self, start_date: str, end_date: str) -> pd.DataFrame:
        return self.pro().trade_cal(exchange="", start_date=start_date, end_date=end_date)

    def daily_basic(self, trade_date: str) -> pd.DataFrame:
        return self.pro().daily_basic(trade_date=trade_date)

    def query(self, api_name: str, **kwargs) -> pd.DataFrame:
        return getattr(self.pro(), api_name)(**kwargs)

    def daily(
        self,
        ts_code_value: str | None = None,
        trade_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> pd.DataFrame:
        kwargs = {}
        if ts_code_value:
            kwargs["ts_code"] = ts_code_value
        if trade_date:
            kwargs["trade_date"] = trade_date
        if start_date:
            kwargs["start_date"] = start_date
        if end_date:
            kwargs["end_date"] = end_date
        return self.query("daily", **kwargs)

    def realtime_daily(self, symbols: list[str] | None = None) -> pd.DataFrame:
        kwargs = {}
        if symbols:
            kwargs["ts_code"] = ",".join(ts_code(s) for s in symbols)
        return self.query("rt_k", **kwargs)

    def realtime_quote(self, symbols: list[str], src: str = "sina") -> pd.DataFrame:
        if not symbols:
            return pd.DataFrame()
        if not self.token:
            raise RuntimeError("TUSHARE_TOKEN is not set")
        try:
            import tushare as ts
        except ImportError as exc:
            raise RuntimeError("tushare package is not installed") from exc
        # tushare.set_token writes ~/tk.csv. Dashboard processes may not have
        # permission to write the user's home directory, and the token is
        # already available in memory. The realtime permission wrapper reads
        # TUSHARE_TOKEN directly, so expose it only for the duration of the call.
        previous_token = os.environ.get("TUSHARE_TOKEN")
        os.environ["TUSHARE_TOKEN"] = self.token
        try:
            with tushare_network_scope():
                return ts.realtime_quote(
                    ts_code=",".join(ts_code(s) for s in symbols),
                    src=src,
                )
        finally:
            if previous_token is None:
                os.environ.pop("TUSHARE_TOKEN", None)
            else:
                os.environ["TUSHARE_TOKEN"] = previous_token

    def latest_open_trade_date(self, end_date: str | None = None, lookback_days: int = 30) -> str:
        end = datetime.strptime(end_date, "%Y%m%d") if end_date else datetime.now()
        start = end - timedelta(days=lookback_days)
        cal = self.trade_cal(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
        if cal.empty:
            raise RuntimeError("tushare trade_cal returned no rows")
        open_days = cal[cal["is_open"].astype(int) == 1].copy()
        if open_days.empty:
            raise RuntimeError("tushare trade_cal returned no open trading days")
        return str(open_days["cal_date"].max())

    def latest_daily_snapshot(self, symbols: list[str] | None = None) -> pd.DataFrame:
        trade_date = self.latest_open_trade_date()
        if not symbols:
            df = self.daily(trade_date=trade_date).copy()
        else:
            frames = []
            start_date = (
                datetime.strptime(trade_date, "%Y%m%d") - timedelta(days=20)
            ).strftime("%Y%m%d")
            for symbol in symbols:
                one = self.daily(ts_code_value=ts_code(symbol), start_date=start_date, end_date=trade_date).copy()
                if not one.empty:
                    frames.append(one.sort_values("trade_date").tail(1))
            df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        if not df.empty:
            df["source"] = "tushare_subscription_latest_daily"
            df["snapshot_trade_date"] = trade_date
        return df

    def announcements(self, ann_date: str | None = None, ts_code_value: str | None = None) -> pd.DataFrame:
        kwargs = {}
        if ann_date:
            kwargs["ann_date"] = ann_date
        if ts_code_value:
            kwargs["ts_code"] = ts_code_value
        return self.query("anns_d", **kwargs)

    def forecast(self, ann_date: str | None = None, period: str | None = None) -> pd.DataFrame:
        kwargs = {}
        if ann_date:
            kwargs["ann_date"] = ann_date
        if period:
            kwargs["period"] = period
        return self.pro().forecast(**kwargs)

    def moneyflow(self, trade_date: str | None = None, ts_code_value: str | None = None) -> pd.DataFrame:
        kwargs = {}
        if trade_date:
            kwargs["trade_date"] = trade_date
        if ts_code_value:
            kwargs["ts_code"] = ts_code_value
        return self.query("moneyflow", **kwargs)

    def limit_list(self, trade_date: str) -> pd.DataFrame:
        return self.query("limit_list_d", trade_date=trade_date)

    def industry_classify(self, level: str = "L1", src: str = "SW2021") -> pd.DataFrame:
        return self.query("index_classify", level=level, src=src)

    def industry_members(self, index_code: str | None = None, ts_code_value: str | None = None) -> pd.DataFrame:
        kwargs = {}
        if index_code:
            kwargs["index_code"] = index_code
        if ts_code_value:
            kwargs["ts_code"] = ts_code_value
        return self.query("index_member_all", **kwargs)


class AkshareClient:
    """AKShare online public-data wrapper.

    AKShare aggregates public online providers such as Eastmoney/Sina. We use it
    for current research surfaces where freshness matters more than local
    offline completeness.
    """

    @property
    def available(self) -> bool:
        return importlib.util.find_spec("akshare") is not None

    def _ak(self):
        if not self.available:
            raise RuntimeError("akshare package is not installed")
        import akshare as ak
        return ak

    def spot(self, symbols: list[str] | None = None) -> pd.DataFrame:
        ak = self._ak()
        df = ak.stock_zh_a_spot_em().copy()
        if "代码" in df.columns:
            df["code"] = df["代码"].astype(str).str.zfill(6)
            df["ts_code"] = df["code"].map(ts_code)
        if symbols:
            wanted = {plain_code(s) for s in symbols}
            df = df[df["code"].isin(wanted)].copy()
        rename = {
            "名称": "name",
            "最新价": "last",
            "涨跌幅": "pct_change",
            "成交量": "volume",
            "成交额": "turnover",
            "换手率": "turnover_rate",
            "市盈率-动态": "pe_dynamic",
            "市净率": "pb",
            "总市值": "market_cap",
        }
        df = df.rename(columns={k: v for k, v in rename.items() if k in df.columns})
        return df.reset_index(drop=True)

    def daily(self, symbol: str, start: str, end: str, adjust: str = "qfq") -> pd.DataFrame:
        ak = self._ak()
        df = ak.stock_zh_a_hist(
            symbol=akshare_code(symbol),
            period="daily",
            start_date=start.replace("-", ""),
            end_date=end.replace("-", ""),
            adjust=adjust,
        ).copy()
        if "日期" in df.columns:
            df = df.rename(columns={
                "日期": "date",
                "开盘": "open",
                "收盘": "close",
                "最高": "high",
                "最低": "low",
                "成交量": "volume",
                "成交额": "turnover",
                "涨跌幅": "pct_change",
                "换手率": "turnover_rate",
            })
        df["ts_code"] = ts_code(symbol)
        df["source"] = "akshare_online"
        return df.reset_index(drop=True)


class TencentClient:
    """Bounded, proxy-independent A-share realtime quote client.

    Tencent is the first A-share OHLCV route under the project data-routing
    policy. A dedicated opener with an empty ProxyHandler keeps this one data
    source independent from a broken inherited proxy without changing process
    proxy variables or any other HTTP client.
    """

    @property
    def available(self) -> bool:
        return True

    @staticmethod
    def _parse_line(line: str, requested_symbol: str) -> dict | None:
        if '="' not in line:
            return None
        payload = line.split('="', 1)[1].rstrip('";\r\n')
        parts = payload.split("~")
        if len(parts) < 38:
            return None
        price = _number(parts[3])
        prev_close = _number(parts[4])
        quote_time = str(parts[30] or "").strip()
        if price is None or price <= 0 or len(quote_time) < 8:
            return None
        date_text = quote_time[:8]
        time_text = quote_time[8:14].ljust(6, "0")
        return {
            "TS_CODE": requested_symbol,
            "NAME": str(parts[1] or "").strip(),
            "PRICE": price,
            "PRE_CLOSE": prev_close,
            "OPEN": _number(parts[5]),
            "HIGH": _number(parts[33]),
            "LOW": _number(parts[34]),
            "VOLUME": _number(parts[36]),
            "AMOUNT": _number(parts[37]),
            "DATE": date_text,
            "TIME": "{}:{}:{}".format(
                time_text[:2], time_text[2:4], time_text[4:6]
            ),
            "source": "tencent_realtime",
        }

    def quotes(self, symbols: list[str]) -> pd.DataFrame:
        requested_by_feed = {
            _tencent_symbol(symbol): ts_code(symbol) for symbol in symbols
        }
        if not requested_by_feed:
            return pd.DataFrame()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        rows = []
        feeds = sorted(requested_by_feed)
        for start in range(0, len(feeds), TENCENT_BATCH_SIZE):
            batch = feeds[start:start + TENCENT_BATCH_SIZE]
            request = urllib.request.Request(
                TENCENT_QUOTE_URL + ",".join(batch), headers=TENCENT_HEADERS
            )
            with opener.open(request, timeout=8) as response:
                text = response.read().decode("gbk", errors="replace")
            for raw_line in text.split(";"):
                line = raw_line.strip()
                if not line.startswith("v_"):
                    continue
                feed_symbol = line.split("=", 1)[0].removeprefix("v_")
                requested_symbol = requested_by_feed.get(feed_symbol)
                if requested_symbol:
                    parsed = self._parse_line(line, requested_symbol)
                    if parsed:
                        rows.append(parsed)
        return pd.DataFrame(rows)


class MootdxClient:
    """TDX TCP online fallback for A-share quotes/OHLCV."""

    @property
    def available(self) -> bool:
        return importlib.util.find_spec("mootdx") is not None

    def quotes(self, symbols: list[str]) -> pd.DataFrame:
        if not self.available:
            raise RuntimeError("mootdx package is not installed")
        from mootdx.quotes import Quotes

        client = Quotes.factory(
            market="std", timeout=3, auto_retry=False, raise_exception=False
        )
        df = client.quotes(symbol=[plain_code(s) for s in symbols])
        if df is None:
            return pd.DataFrame()
        df = df.copy()
        if "code" in df.columns:
            df["code"] = df["code"].astype(str).str.zfill(6)
            df["ts_code"] = df["code"].map(ts_code)
        df["source"] = "mootdx_online"
        return df.reset_index(drop=True)


@dataclass
class AshareDataRouter:
    local: KkquantReadOnlyStore
    tencent: TencentClient
    tushare: TushareClient
    akshare: AkshareClient
    mootdx: MootdxClient

    @classmethod
    def create(cls, data_dir: Path = DEFAULT_KKQUANT_DATA) -> "AshareDataRouter":
        return cls(
            KkquantReadOnlyStore(data_dir),
            TencentClient(),
            TushareClient(),
            AkshareClient(),
            MootdxClient(),
        )

    def catalog(self) -> dict:
        return {
            "router_version": 2,
            "as_of": datetime.now().isoformat(timespec="seconds"),
            "operating_policy": {
                "current_research": "tencent-or-mootdx-first-for-A-share-OHLCV; Tushare-first-for-official-fields",
                "kkquant_role": "read-only batch/history/backtest fallback, not primary for current decisions",
                "token_policy": "TUSHARE_TOKEN may be used from environment/session but is never persisted",
            },
            "current_research_priority": [
                "tencent_realtime_A-share_quotes",
                "mootdx_online_TDX_quotes",
                "tushare_paid_subscription_online_if_TUSHARE_TOKEN_set",
                "akshare_online_realtime_or_near_realtime",
                "eastmoney_online_surfaces_via_akshare_or_throttled_tools",
                "kkquant_local_readonly_only_for_batch_history_backtest_or_gap_fill",
            ],
            "batch_backtest_priority": [
                "tushare_paid_history_if_TUSHARE_TOKEN_set",
                "kkquant_local_readonly",
                "akshare_or_mootdx_gap_fill",
            ],
            "kkquant": self.local.catalog(),
            "tencent": {
                "available": self.tencent.available,
                "role": "first route for bounded A-share realtime quote batches",
            },
            "akshare": {
                "available": self.akshare.available,
                "role": "online public market data; primary for spot/current scans when usable",
            },
            "mootdx": {
                "available": self.mootdx.available,
                "role": "online TDX fallback for quotes/OHLCV",
            },
            "tushare": {
                "available": self.tushare.available,
                "token_source": "env:TUSHARE_TOKEN" if self.tushare.available else None,
                "role": "primary subscribed online source for A-share official/fundamental/flow/disclosure/history fields",
            },
        }

    def build_universe(self) -> pd.DataFrame:
        df = self.local.universe()
        df["source"] = "kkquant_local_readonly"
        return df

    def spot(self, symbols: list[str] | None = None) -> pd.DataFrame:
        if not symbols:
            if self.akshare.available:
                return self.akshare.spot(None)
            raise RuntimeError("all-market spot requires akshare")

        requested = [ts_code(symbol) for symbol in symbols]
        remaining = set(requested)
        frames = []
        errors = []

        def accept(frame: pd.DataFrame, source: str) -> None:
            nonlocal remaining
            if frame is None or frame.empty:
                return
            current = frame.copy()
            if "TS_CODE" in current.columns and "ts_code" not in current.columns:
                current["ts_code"] = current["TS_CODE"].astype(str).str.upper()
            if "ts_code" not in current.columns:
                return
            current["ts_code"] = current["ts_code"].astype(str).str.upper()
            current = current[current["ts_code"].isin(remaining)].copy()
            if current.empty:
                return
            current["source"] = source
            current = current.drop_duplicates("ts_code", keep="last")
            frames.append(current)
            remaining -= set(current["ts_code"])

        try:
            accept(self.tencent.quotes(sorted(remaining)), "tencent_realtime")
        except Exception as exc:
            errors.append(f"tencent: {exc}")
            print(f"WARN tencent quotes failed; falling back per symbol: {exc}", file=sys.stderr)

        if remaining and self.mootdx.available:
            try:
                accept(self.mootdx.quotes(sorted(remaining)), "mootdx_online")
            except Exception as exc:
                errors.append(f"mootdx: {exc}")
                print(f"WARN mootdx quotes failed; falling back per symbol: {exc}", file=sys.stderr)

        if remaining and self.tushare.available:
            try:
                accept(
                    self.tushare.realtime_quote(sorted(remaining), src="sina"),
                    "tushare_subscription_realtime_quote_sina",
                )
            except Exception as exc:
                errors.append(f"tushare_realtime_quote_sina: {exc}")
                print(f"WARN tushare realtime_quote failed; falling back online providers: {exc}", file=sys.stderr)

        if remaining and self.tushare.available:
            try:
                accept(
                    self.tushare.realtime_daily(sorted(remaining)),
                    "tushare_subscription_rt_k",
                )
            except Exception as exc:
                errors.append(f"tushare_rt_k: {exc}")
                print(f"WARN tushare rt_k failed; falling back online providers: {exc}", file=sys.stderr)

        if remaining and self.akshare.available:
            try:
                accept(self.akshare.spot(sorted(remaining)), "akshare_online")
            except Exception as exc:
                errors.append(f"akshare: {exc}")
                print(f"WARN akshare spot failed; falling back: {exc}", file=sys.stderr)

        if remaining and self.tushare.available:
            try:
                accept(
                    self.tushare.latest_daily_snapshot(sorted(remaining)),
                    "tushare_subscription_latest_daily",
                )
            except Exception as exc:
                errors.append(f"tushare_latest_daily_snapshot: {exc}")
                print(f"WARN tushare latest daily snapshot failed: {exc}", file=sys.stderr)

        if frames:
            result = pd.concat(frames, ignore_index=True, sort=False)
            result.attrs["requested_symbols"] = requested
            result.attrs["missing_symbols"] = sorted(remaining)
            result.attrs["errors"] = errors
            return result.reset_index(drop=True)
        raise RuntimeError("no online spot provider available; errors=" + " | ".join(errors))


def write_universe(router: AshareDataRouter, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    universe = router.build_universe()
    industry = router.local.industry_map()
    catalog = router.catalog()

    universe_csv = out_dir / "ashare_universe.csv"
    universe_json = out_dir / "ashare_universe_summary.json"
    industry_csv = out_dir / "sw1_industry_map.csv"
    catalog_json = out_dir / "data_catalog.json"

    universe.to_csv(universe_csv, index=False, encoding="utf-8-sig")
    industry.to_csv(industry_csv, index=False, encoding="utf-8-sig")
    catalog_json.write_text(json.dumps(catalog, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8")

    summary = {
        "as_of": datetime.now().isoformat(timespec="seconds"),
        "universe_rows": int(len(universe)),
        "industry_mapped": int(universe.get("sw1_name", pd.Series(dtype=object)).notna().sum()) if len(universe) else 0,
        "exchanges": universe["exchange"].value_counts(dropna=False).to_dict() if "exchange" in universe else {},
        "source": "kkquant_local_readonly",
        "source_role": "batch/history/backtest universe seed; current work must refresh online",
        "files": {
            "universe_csv": str(universe_csv),
            "industry_csv": str(industry_csv),
            "catalog_json": str(catalog_json),
        },
    }
    universe_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=_json_default), encoding="utf-8")
    return summary


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="KAT-Ashare A-share data router")
    ap.add_argument("--kkquant-data", default=str(DEFAULT_KKQUANT_DATA))
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("catalog")
    sub.add_parser("validate")
    sub.add_parser("online-health")
    p_uni = sub.add_parser("write-universe")
    p_uni.add_argument("--out", default=str(ROOT / "state" / "universe"))

    p_spot = sub.add_parser("spot")
    p_spot.add_argument("symbols", nargs="*", help="Optional A-share symbols. Empty means all-market spot.")
    p_spot.add_argument("--head", type=int, default=20)

    p_daily = sub.add_parser("daily")
    p_daily.add_argument("symbol")
    p_daily.add_argument("--start")
    p_daily.add_argument("--end")
    p_daily.add_argument("--tail", type=int, default=5)

    args = ap.parse_args(list(argv) if argv is not None else None)
    router = AshareDataRouter.create(Path(args.kkquant_data))

    if args.cmd == "catalog":
        print(json.dumps(router.catalog(), ensure_ascii=False, indent=2, default=_json_default))
        return 0
    if args.cmd == "validate":
        cat = router.catalog()
        stats = cat["kkquant"]["_stats"]
        required = ["stock_list", "daily", "valuation", "industry_sw1_mapping"]
        missing = [k for k in required if not stats.get(k, {}).get("exists")]
        if missing:
            print("DATA_ROUTER_FAIL missing=" + ",".join(missing))
            return 1
        print("DATA_ROUTER_OK tushare_subscription_first=True tushare_available={} akshare_available={} mootdx_available={} kkquant_batch_readonly={}".format(
            cat["tushare"]["available"], cat["akshare"]["available"], cat["mootdx"]["available"], cat["kkquant"]["_data_dir"]
        ))
        return 0
    if args.cmd == "online-health":
        cat = router.catalog()
        print(json.dumps({
            "tushare_subscription_first": True,
            "akshare_available": cat["akshare"]["available"],
            "mootdx_available": cat["mootdx"]["available"],
            "tushare_available": cat["tushare"]["available"],
            "kkquant_role": cat["operating_policy"]["kkquant_role"],
        }, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "write-universe":
        summary = write_universe(router, Path(args.out))
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=_json_default))
        return 0
    if args.cmd == "spot":
        symbols = args.symbols or None
        df = router.spot(symbols)
        print(df.head(args.head).to_string(index=False))
        return 0
    if args.cmd == "daily":
        df = router.local.daily(args.symbol, args.start, args.end)
        print(df.tail(args.tail).to_string(index=False))
        return 0
    raise AssertionError(args.cmd)


if __name__ == "__main__":
    raise SystemExit(main())
