"""
Overnight vs Intraday Anomaly — Rigorous OOS Validation
US equity daily OHLC: SPY, QQQ, AAPL, MSFT, NVDA
Data source: stooq (primary), yfinance (fallback)
Author: analyst thread, 2026-06-24
"""

import os
import sys
import warnings
import requests
import io
from pathlib import Path
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

DATA_DIR = os.environ.get(
    "KAT_ASHARE_RESEARCH_DATA_DIR", str(Path(__file__).resolve().parent / "data" / "us")
)
os.makedirs(DATA_DIR, exist_ok=True)

TICKERS = {
    "SPY":  "spy.us",
    "QQQ":  "qqq.us",
    "AAPL": "aapl.us",
    "MSFT": "msft.us",
    "NVDA": "nvda.us",
}

# ── 1. DATA FETCH ─────────────────────────────────────────────────────────────

def fetch_stooq(ticker_code: str, name: str) -> pd.DataFrame | None:
    url = f"https://stooq.com/q/d/l/?s={ticker_code}&i=d"
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200 or len(r.content) < 500:
            print(f"  stooq {name}: HTTP {r.status_code}, content too short ({len(r.content)} bytes) — skip")
            return None
        df = pd.read_csv(io.StringIO(r.text))
        df.columns = [c.strip().title() for c in df.columns]
        df["Date"] = pd.to_datetime(df["Date"])
        df = df.set_index("Date").sort_index()
        # Stooq returns: Open, High, Low, Close, Volume
        for col in ["Open", "High", "Low", "Close"]:
            if col not in df.columns:
                print(f"  stooq {name}: missing column {col}")
                return None
        df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Open","Close"])
        print(f"  stooq {name}: OK  {df.index[0].date()} → {df.index[-1].date()}  ({len(df)} rows)")
        return df
    except Exception as e:
        print(f"  stooq {name}: exception {e}")
        return None

def fetch_yfinance(name: str) -> pd.DataFrame | None:
    import yfinance as yf
    try:
        ticker = yf.Ticker(name)
        df = ticker.history(start="1993-01-01", end="2026-06-24", auto_adjust=False)
        if df.empty:
            print(f"  yfinance {name}: empty")
            return None
        df.index = pd.to_datetime(df.index).tz_localize(None)
        df = df.sort_index()
        df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Open","Close"])
        print(f"  yfinance {name}: OK  {df.index[0].date()} → {df.index[-1].date()}  ({len(df)} rows)")
        return df
    except Exception as e:
        print(f"  yfinance {name}: exception {e}")
        return None

print("=== STEP 1: DATA FETCH ===")
frames = {}
sources = {}
for name, code in TICKERS.items():
    path = f"{DATA_DIR}/{name}_daily.parquet"
    df = fetch_stooq(code, name)
    if df is None:
        print(f"  stooq failed for {name}, trying yfinance...")
        df = fetch_yfinance(name)
        sources[name] = "yfinance"
    else:
        sources[name] = "stooq"
    if df is not None:
        df.to_parquet(path)
        frames[name] = df
    else:
        print(f"  FAILED both sources for {name}")

print(f"\nLoaded tickers: {list(frames.keys())}")
print(f"Sources used: {sources}")

# ── 2. DECOMPOSE: overnight + intraday ────────────────────────────────────────

print("\n=== STEP 2: DECOMPOSE ===")

def decompose(df: pd.DataFrame, name: str) -> pd.DataFrame:
    df = df.copy().sort_index()
    # overnight: open[t] / close[t-1] - 1
    df["overnight"] = df["Open"] / df["Close"].shift(1) - 1
    # intraday: close[t] / open[t] - 1
    df["intraday"]  = df["Close"] / df["Open"] - 1
    # close-to-close total
    df["total"]     = df["Close"] / df["Close"].shift(1) - 1
    # sanity: (1+ON)(1+ID) should ≈ (1+total)
    df["recon"]     = (1 + df["overnight"]) * (1 + df["intraday"]) - (1 + df["total"])
    df = df.dropna(subset=["overnight", "intraday", "total"])
    # sanity report
    max_recon_err = df["recon"].abs().max()
    mean_recon_err = df["recon"].abs().mean()
    print(f"  {name}: sanity reconstitution max_err={max_recon_err:.2e}  mean_err={mean_recon_err:.2e}")
    df["name"] = name
    return df

decomped = {}
for name, df in frames.items():
    decomped[name] = decompose(df, name)

# ── 3. PERFORMANCE STATS ──────────────────────────────────────────────────────

def perf_stats(ret_series: pd.Series, label: str, ann_factor: int = 252) -> dict:
    """Return CAGR, ann Sharpe, MaxDD from a daily return series."""
    r = ret_series.dropna()
    if len(r) < 20:
        return {"label": label, "n": len(r), "CAGR": np.nan, "Sharpe": np.nan, "MaxDD": np.nan}
    cum = (1 + r).cumprod()
    n_years = len(r) / ann_factor
    cagr = cum.iloc[-1] ** (1 / n_years) - 1
    sharpe = r.mean() / r.std() * np.sqrt(ann_factor) if r.std() > 0 else np.nan
    roll_max = cum.cummax()
    dd = (cum - roll_max) / roll_max
    maxdd = dd.min()
    return {
        "label":  label,
        "n":      len(r),
        "years":  round(n_years, 1),
        "CAGR":   round(cagr * 100, 2),
        "Sharpe": round(sharpe, 3),
        "MaxDD":  round(maxdd * 100, 2),
        "ann_ret_mean": round(r.mean() * ann_factor * 100, 2),
        "ann_vol":      round(r.std() * np.sqrt(ann_factor) * 100, 2),
    }

def net_cost(ret_series: pd.Series, cost_per_side_bps: float) -> pd.Series:
    """Apply round-trip cost on every bar (overnight-only strategy trades twice daily)."""
    cost_rt = cost_per_side_bps * 2 / 10000
    return ret_series - cost_rt

# ── sub-period boundaries ──────────────────────────────────────────────────────
PERIODS = {
    "pre-2015":   (None,         "2014-12-31"),
    "2015-2020":  ("2015-01-01", "2019-12-31"),
    "2020-now":   ("2020-01-01", None),
    "full":       (None,         None),
}

def slice_period(series: pd.Series, start, end) -> pd.Series:
    if start and end:
        return series.loc[start:end]
    elif start:
        return series.loc[start:]
    elif end:
        return series.loc[:end]
    return series

print("\n=== STEP 3: STATS — SPY (benchmark ticker) ===")

rows = []
for name in ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]:
    if name not in decomped:
        continue
    df = decomped[name]
    for period_name, (s, e) in PERIODS.items():
        on  = slice_period(df["overnight"], s, e)
        iday= slice_period(df["intraday"],  s, e)
        tot = slice_period(df["total"],      s, e)
        rows.append({"ticker": name, "period": period_name, "leg": "overnight",  **perf_stats(on,   f"{name} ON  {period_name}")})
        rows.append({"ticker": name, "period": period_name, "leg": "intraday",   **perf_stats(iday, f"{name} ID  {period_name}")})
        rows.append({"ticker": name, "period": period_name, "leg": "buy_hold",   **perf_stats(tot,  f"{name} BH  {period_name}")})

stats_df = pd.DataFrame(rows)

# Print a pivot: ticker x period x leg
for name in ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"]:
    sub = stats_df[stats_df["ticker"] == name][["period","leg","n","years","CAGR","Sharpe","MaxDD"]]
    print(f"\n--- {name} ---")
    print(sub.to_string(index=False))

# ── 4. COSTS ──────────────────────────────────────────────────────────────────

print("\n=== STEP 4: NET-OF-COST OVERNIGHT (SPY, 2 bps/side) ===")
# Overnight-only strategy: BUY at close, SELL at next open
# Cost model: 2 bps/side commission (liquid ETF) + 1 bp open-auction slippage = 3 bps/side
# Round-trip = 6 bps per trade = 6 bps per day it's active
COST_ASSUMPTIONS = {
    "gross": 0.0,
    "2bps_side (comm only)": 2.0,
    "3bps_side (comm+slippage)": 3.0,
    "5bps_side (conservative)": 5.0,
}

cost_rows = []
if "SPY" in decomped:
    df_spy = decomped["SPY"]
    for period_name, (s, e) in PERIODS.items():
        on_gross = slice_period(df_spy["overnight"], s, e)
        for cost_label, bps in COST_ASSUMPTIONS.items():
            on_net = net_cost(on_gross, bps)
            r = perf_stats(on_net, f"SPY ON net {cost_label} {period_name}")
            cost_rows.append({"period": period_name, "cost_assumption": cost_label, **r})

cost_df = pd.DataFrame(cost_rows)
print(cost_df[["period","cost_assumption","n","CAGR","Sharpe","MaxDD"]].to_string(index=False))

# ── 5. CUMULATIVE EQUITY CURVES ───────────────────────────────────────────────

print("\n=== STEP 5: CUMULATIVE RETURN SUMMARY (SPY, full sample) ===")
if "SPY" in decomped:
    df_spy = decomped["SPY"]
    on  = df_spy["overnight"]
    iday= df_spy["intraday"]
    tot = df_spy["total"]
    on_net3  = net_cost(on, 3.0)

    cum_on   = (1 + on).cumprod()
    cum_id   = (1 + iday).cumprod()
    cum_bh   = (1 + tot).cumprod()
    cum_on3  = (1 + on_net3).cumprod()

    print(f"Full sample: {df_spy.index[1].date()} → {df_spy.index[-1].date()}")
    print(f"  Buy-hold final cum return:    {cum_bh.iloc[-1]:.3f}x")
    print(f"  Overnight-only (gross):       {cum_on.iloc[-1]:.3f}x")
    print(f"  Overnight-only (3bps/side):   {cum_on3.iloc[-1]:.3f}x")
    print(f"  Intraday-only (gross):        {cum_id.iloc[-1]:.3f}x")

# ── 6. DECAY ANALYSIS: rolling 3-year CAGR ────────────────────────────────────

print("\n=== STEP 6: DECAY — Rolling 3-year CAGR of overnight (SPY) ===")
if "SPY" in decomped:
    roll_window = 252 * 3  # 3 years
    on = decomped["SPY"]["overnight"]
    # Rolling cumulative return annualised
    def rolling_cagr(series, window):
        results = []
        for i in range(window, len(series) + 1):
            chunk = series.iloc[i - window:i]
            n_yrs = window / 252
            cum_r = (1 + chunk).prod()
            cagr  = cum_r ** (1 / n_yrs) - 1
            results.append((series.index[i - 1], cagr))
        return pd.Series(dict(results))

    roll_cagr = rolling_cagr(on, roll_window)
    # Print at 1-year intervals
    checkpoints = roll_cagr.resample("YE").last()
    print("  End-of-year 3yr rolling CAGR for overnight leg:")
    for dt, val in checkpoints.items():
        mark = " <-- " if val < 0 else ""
        print(f"    {dt.year}: {val*100:+.2f}%{mark}")

# ── 7. OOS DISCIPLINE ─────────────────────────────────────────────────────────

print("\n=== STEP 7: OOS SPLIT (IS: up to 2014 / OOS: 2015-present) ===")
# The academic papers were published mainly 2008-2015; anything post-2015 is OOS
IS_END   = "2014-12-31"
OOS_START= "2015-01-01"

for name in ["SPY", "QQQ"]:
    if name not in decomped:
        continue
    df = decomped[name]
    on_is   = df["overnight"].loc[:IS_END]
    on_oos  = df["overnight"].loc[OOS_START:]
    id_is   = df["intraday"].loc[:IS_END]
    id_oos  = df["intraday"].loc[OOS_START:]
    bh_oos  = df["total"].loc[OOS_START:]

    print(f"\n  {name}:")
    print(f"    IS (to {IS_END}):")
    s = perf_stats(on_is, "")
    print(f"      Overnight: CAGR={s['CAGR']}%  Sharpe={s['Sharpe']}  MaxDD={s['MaxDD']}%")
    s = perf_stats(id_is, "")
    print(f"      Intraday:  CAGR={s['CAGR']}%  Sharpe={s['Sharpe']}  MaxDD={s['MaxDD']}%")

    print(f"    OOS ({OOS_START}→ present):")
    s = perf_stats(on_oos, "")
    print(f"      Overnight (gross): CAGR={s['CAGR']}%  Sharpe={s['Sharpe']}  MaxDD={s['MaxDD']}%")
    on_oos_net3 = net_cost(on_oos, 3.0)
    s = perf_stats(on_oos_net3, "")
    print(f"      Overnight (3bps/side net): CAGR={s['CAGR']}%  Sharpe={s['Sharpe']}  MaxDD={s['MaxDD']}%")
    s = perf_stats(id_oos, "")
    print(f"      Intraday (gross): CAGR={s['CAGR']}%  Sharpe={s['Sharpe']}  MaxDD={s['MaxDD']}%")
    s = perf_stats(bh_oos, "")
    print(f"      Buy-hold: CAGR={s['CAGR']}%  Sharpe={s['Sharpe']}  MaxDD={s['MaxDD']}%")

# ── 8. ALPACA / ¥10K FEASIBILITY ──────────────────────────────────────────────

print("\n=== STEP 8: ¥10K ACCOUNT FEASIBILITY NOTES ===")
print("""
  Assumptions for a ¥10,000 (~$70 at 143¥/$) account at Alpaca:
  - SPY ~$570/share (Jun 2026 est.) → fractional share trading required
  - Alpaca supports fractional shares for SPY/QQQ
  - Commission: Alpaca charges $0 commission BUT uses payment-for-order-flow routing
    → real effective spread cost ~1-2 bps/side (estimated from PFOF internalization)
  - Open-auction slippage for a $70 account: NEGLIGIBLE impact on market, but
    the bid-ask spread at the open IS the cost → for SPY ~1-2 bps typical
  - Alpaca 24/5 access: covers overnight holds from US close → US open ✓
  - Tax/FX: ¥→$ conversion cost ~0.5-1 bps, applies once (not per trade)
  - Capital at risk per period: essentially 100% of the small account on each overnight

  Net assessment at $70 AUM:
  - Fixed costs (subscription, FX) dominate; per-trade costs are proportionally large
  - Realistic round-trip cost: 4-6 bps (spread + PFOF slippage)
""")

print("\n=== DONE ===")
