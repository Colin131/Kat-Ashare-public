"""
Weekend-Hold Overnight Anomaly — Full Analysis
===============================================
IS/OOS firewall: IS <= 2014-12-31, OOS 2015-01-01 -> 2026-06-23
Sub-periods: pre-2015, 2015-2019, 2020-2026

Ticker: SPY (primary), QQQ as cross-check.

Methodology:
 - Weekend hold: buy at close of LAST trading day of week (isoweekday 5=Fri,
   but if Fri is holiday use the actual last session of that week), sell at
   open of FIRST trading day of NEXT week (normally Mon).
 - We identify weekend boundaries by rolling over the calendar: consecutive
   dates i, i+1 where i is the LAST day of its ISO week and i+1 is the FIRST
   day of the NEXT ISO week (week number jump OR year jump).
 - Weekday overnight: close[t] -> open[t+1] where BOTH t and t+1 are within
   the SAME ISO week (excludes the weekend cross).
 - All-overnight: every consecutive close[t] -> open[t+1].
"""

import numpy as np
import os
import pandas as pd
from pathlib import Path
import warnings
warnings.filterwarnings("ignore")

RESEARCH_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("KAT_ASHARE_RESEARCH_DATA_DIR", RESEARCH_ROOT / "data" / "us"))
NOTES_DIR = RESEARCH_ROOT / "notes"
NOTES_DIR.mkdir(parents=True, exist_ok=True)

IS_END   = pd.Timestamp("2014-12-31")
OOS_START = pd.Timestamp("2015-01-01")
SUB1_END  = pd.Timestamp("2014-12-31")
SUB2_START = pd.Timestamp("2015-01-01")
SUB2_END   = pd.Timestamp("2019-12-31")
SUB3_START = pd.Timestamp("2020-01-01")

BPS_SCENARIOS = [2, 5]  # per side in bps


def load_ticker(ticker: str) -> pd.DataFrame:
    path = DATA_DIR / f"{ticker}_daily.parquet"
    df = pd.read_parquet(path)[["Open", "Close"]].copy()
    df.index = pd.to_datetime(df.index)
    df = df.sort_index()
    df = df[df["Open"].notna() & df["Close"].notna()]
    return df


def build_overnight_series(df: pd.DataFrame):
    """
    Returns a DataFrame with one row per overnight pair (t=close day, t1=open day):
      close_date, open_date, ret (raw), is_weekend
    """
    closes = df["Close"]
    opens  = df["Open"]
    dates  = df.index

    rows = []
    for i in range(len(dates) - 1):
        d0 = dates[i]   # close date
        d1 = dates[i+1] # open date
        ret = opens[d1] / closes[d0] - 1.0

        # weekend cross: d0 and d1 are in DIFFERENT ISO weeks
        # (handles holidays automatically — we just use actual consecutive trading days)
        week0 = d0.isocalendar()[1]
        year0 = d0.isocalendar()[0]
        week1 = d1.isocalendar()[1]
        year1 = d1.isocalendar()[0]

        is_weekend = (week0 != week1) or (year0 != year1)

        rows.append({
            "close_date": d0,
            "open_date":  d1,
            "ret":        ret,
            "is_weekend": is_weekend,
        })

    return pd.DataFrame(rows).set_index("close_date")


def stats(rets: pd.Series, trades_per_year: float) -> dict:
    """Annualised stats assuming full capital deployed."""
    n = len(rets)
    if n == 0:
        return {"n": 0}
    mean = rets.mean()
    std  = rets.std(ddof=1)
    ann_ret = (1 + mean) ** trades_per_year - 1
    ann_vol = std * np.sqrt(trades_per_year)
    sharpe  = ann_ret / ann_vol if ann_vol > 0 else np.nan
    win_rate = (rets > 0).mean()
    cum = (1 + rets).prod()
    # max drawdown on cumulative product
    cumvec = (1 + rets).cumprod()
    roll_max = cumvec.cummax()
    mdd = ((cumvec - roll_max) / roll_max).min()
    return {
        "n": n,
        "mean_per_trade_%": round(mean * 100, 4),
        "std_per_trade_%":  round(std  * 100, 4),
        "ann_ret_%":        round(ann_ret * 100, 3),
        "ann_vol_%":        round(ann_vol * 100, 3),
        "sharpe":           round(sharpe, 3),
        "win_rate":         round(win_rate, 3),
        "cum_ret_%":        round((cum - 1) * 100, 2),
        "max_drawdown_%":   round(mdd * 100, 2),
    }


def apply_cost(rets: pd.Series, bps_per_side: float) -> pd.Series:
    """Deduct 2*bps_per_side round-trip from each trade return."""
    cost = 2 * bps_per_side / 10_000
    return rets - cost


def block_bootstrap_sharpe(rets: pd.Series, n_boot: int = 2000,
                            block_size: int = 6,
                            trades_per_year: float = 52) -> dict:
    """
    Stationary block bootstrap CI on annualised Sharpe.
    block_size in units of trades (6 trades ~ 6 weeks for weekly series).
    """
    rng = np.random.default_rng(42)
    arr = rets.values
    n   = len(arr)
    sharpes = []
    for _ in range(n_boot):
        # circular block bootstrap
        starts = rng.integers(0, n, size=int(np.ceil(n / block_size)))
        sample = np.concatenate([
            arr[s: s + block_size] if s + block_size <= n
            else np.concatenate([arr[s:], arr[:block_size - (n - s)]])
            for s in starts
        ])[:n]
        m = sample.mean()
        s = sample.std(ddof=1)
        ann_r = (1 + m) ** trades_per_year - 1
        ann_v = s * np.sqrt(trades_per_year)
        sharpes.append(ann_r / ann_v if ann_v > 0 else np.nan)

    sharpes = np.array([x for x in sharpes if not np.isnan(x)])
    ci_lo = np.percentile(sharpes, 2.5)
    ci_hi = np.percentile(sharpes, 97.5)
    return {
        "bs_sharpe_mean": round(float(np.mean(sharpes)), 3),
        "bs_ci_lo_95":    round(float(ci_lo), 3),
        "bs_ci_hi_95":    round(float(ci_hi), 3),
        "straddles_zero": bool(ci_lo < 0 < ci_hi),
    }


def analyse_ticker(ticker: str) -> dict:
    df   = load_ticker(ticker)
    ons  = build_overnight_series(df)

    we   = ons[ons["is_weekend"]]["ret"]
    wd   = ons[~ons["is_weekend"]]["ret"]
    all_ = ons["ret"]

    # Approx trades per year
    total_years = (df.index[-1] - df.index[0]).days / 365.25
    we_tpy  = len(we)  / total_years
    wd_tpy  = len(wd)  / total_years
    all_tpy = len(all_) / total_years

    print(f"\n{'='*60}")
    print(f"TICKER: {ticker}  |  {df.index[0].date()} to {df.index[-1].date()}")
    print(f"  Total overnight pairs: {len(all_):,}")
    print(f"  Weekend pairs: {len(we):,}  ({we_tpy:.1f}/yr)  Weekday: {len(wd):,}  ({wd_tpy:.1f}/yr)")

    results = {"ticker": ticker, "full_sample": {}, "IS": {}, "OOS": {},
               "sub_pre2015": {}, "sub_2015_2019": {}, "sub_2020_now": {}}

    def run_window(label: str, we_s: pd.Series, wd_s: pd.Series, all_s: pd.Series,
                   we_tpy_: float, wd_tpy_: float, all_tpy_: float):
        yrs = (we_s.index[-1] - we_s.index[0]).days / 365.25 if len(we_s) > 1 else 1
        print(f"\n  [{label}]  n_weekend={len(we_s)}  yrs={yrs:.1f}")

        r = {
            "weekend_gross":       stats(we_s, we_tpy_),
            "weekday_gross":       stats(wd_s, wd_tpy_),
            "all_overnight_gross": stats(all_s, all_tpy_),
        }

        # Buy-and-hold on same sample
        df_sub = df.loc[we_s.index[0]:we_s.index[-1]]
        bh_ret = df_sub["Close"].iloc[-1] / df_sub["Close"].iloc[0] - 1
        bh_years = (df_sub.index[-1] - df_sub.index[0]).days / 365.25
        bh_cagr  = (1 + bh_ret) ** (1 / bh_years) - 1 if bh_years > 0 else np.nan
        r["buy_hold_cagr_%"] = round(bh_cagr * 100, 2)

        # Cost scenarios
        for bps in BPS_SCENARIOS:
            k = f"weekend_net_{bps}bps"
            r[k] = stats(apply_cost(we_s, bps), we_tpy_)

        # Capital efficiency note (hold only Fri-close to Mon-open ≈ 2/5 of weekdays)
        # Full-capital-equivalent: annualise by we_tpy (already done above)
        # But if capital is idle Mon-Fri during weekday hours → actual weekly return lower
        # Approx: invested fraction ~ 2 days out of 5 per week = 40% of time
        # Capital-efficiency-adjusted = (1+mean)^(we_tpy) - 1 already captures this
        # because we compound at trade frequency; BUT Sharpe is on a full-capital basis.
        # Add a "capital idle" Sharpe: annualise by 52 (calendar weeks) not by we_tpy
        # to show what 52wk investor sees if capital sits cash otherwise
        r["weekend_gross_cap_eff_sharpe"] = None
        if len(we_s) > 10:
            mean_t = we_s.mean()
            std_t  = we_s.std(ddof=1)
            # annualise at 52 calendar weeks regardless of actual trade count
            cal_ann_ret = mean_t * 52  # approx (small returns)
            cal_ann_vol = std_t  * np.sqrt(52)
            r["weekend_gross_cap_eff_sharpe"] = round(cal_ann_ret / cal_ann_vol, 3) if cal_ann_vol > 0 else None

        # Block bootstrap (weekend series only)
        if len(we_s) > 50:
            r["bootstrap_CI"] = block_bootstrap_sharpe(we_s, trades_per_year=we_tpy_)
        else:
            r["bootstrap_CI"] = {"note": "insufficient obs"}

        for k, v in r.items():
            if isinstance(v, dict):
                print(f"    {k}: {v}")
            else:
                print(f"    {k}: {v}")

        return r

    # Define windows
    def mask(series, start=None, end=None):
        s = series
        if start: s = s[s.index >= start]
        if end:   s = s[s.index <= end]
        return s

    # Full sample
    results["full_sample"] = run_window(
        "FULL", we, wd, all_,
        we_tpy, wd_tpy, all_tpy)

    # IS
    we_is = mask(we, end=IS_END); wd_is = mask(wd, end=IS_END); all_is = mask(all_, end=IS_END)
    yrs_is = (we_is.index[-1] - we_is.index[0]).days / 365.25 if len(we_is) > 1 else 1
    results["IS"] = run_window(
        "IS<=2014",
        we_is, wd_is, all_is,
        len(we_is)/yrs_is if yrs_is>0 else 52,
        len(wd_is)/yrs_is if yrs_is>0 else 260,
        len(all_is)/yrs_is if yrs_is>0 else 365)

    # OOS
    we_oos = mask(we, start=OOS_START); wd_oos = mask(wd, start=OOS_START); all_oos = mask(all_, start=OOS_START)
    yrs_oos = (we_oos.index[-1] - we_oos.index[0]).days / 365.25 if len(we_oos) > 1 else 1
    results["OOS"] = run_window(
        "OOS 2015-2026",
        we_oos, wd_oos, all_oos,
        len(we_oos)/yrs_oos if yrs_oos>0 else 52,
        len(wd_oos)/yrs_oos if yrs_oos>0 else 260,
        len(all_oos)/yrs_oos if yrs_oos>0 else 365)

    # Sub-periods
    we_s1 = mask(we, end=SUB1_END); wd_s1 = mask(wd, end=SUB1_END)
    yrs_s1 = (we_s1.index[-1] - we_s1.index[0]).days / 365.25 if len(we_s1) > 1 else 1
    results["sub_pre2015"] = run_window(
        "sub pre-2015", we_s1, wd_s1, mask(all_, end=SUB1_END),
        len(we_s1)/yrs_s1, len(wd_s1)/yrs_s1, len(mask(all_, end=SUB1_END))/yrs_s1)

    we_s2 = mask(we, start=SUB2_START, end=SUB2_END)
    wd_s2 = mask(wd, start=SUB2_START, end=SUB2_END)
    yrs_s2 = (we_s2.index[-1] - we_s2.index[0]).days / 365.25 if len(we_s2) > 1 else 1
    results["sub_2015_2019"] = run_window(
        "sub 2015-2019", we_s2, wd_s2, mask(all_, start=SUB2_START, end=SUB2_END),
        len(we_s2)/yrs_s2, len(wd_s2)/yrs_s2, len(mask(all_, start=SUB2_START, end=SUB2_END))/yrs_s2)

    we_s3 = mask(we, start=SUB3_START)
    wd_s3 = mask(wd, start=SUB3_START)
    yrs_s3 = (we_s3.index[-1] - we_s3.index[0]).days / 365.25 if len(we_s3) > 1 else 1
    results["sub_2020_now"] = run_window(
        "sub 2020-now", we_s3, wd_s3, mask(all_, start=SUB3_START),
        len(we_s3)/yrs_s3, len(wd_s3)/yrs_s3, len(mask(all_, start=SUB3_START))/yrs_s3)

    return results


# ---- MAIN ----
all_results = {}
for tk in ["SPY", "QQQ"]:
    all_results[tk] = analyse_ticker(tk)

# Print summary comparison table
print("\n" + "="*70)
print("SUMMARY — WEEKEND HOLD vs COMPARATORS (SPY, gross & net)")
print("="*70)
for window in ["full_sample", "IS", "OOS", "sub_pre2015", "sub_2015_2019", "sub_2020_now"]:
    r = all_results["SPY"][window]
    if "weekend_gross" not in r:
        continue
    wg = r["weekend_gross"]
    wn2 = r.get("weekend_net_2bps", {})
    wn5 = r.get("weekend_net_5bps", {})
    wd  = r.get("weekday_gross", {})
    ao  = r.get("all_overnight_gross", {})
    bh  = r.get("buy_hold_cagr_%", "N/A")
    bs  = r.get("bootstrap_CI", {})
    print(f"\n  {window.upper()}")
    print(f"    weekend gross:   ann={wg.get('ann_ret_%')}%  sharpe={wg.get('sharpe')}  n={wg.get('n')}")
    print(f"    weekend 2bps:    ann={wn2.get('ann_ret_%')}%  sharpe={wn2.get('sharpe')}")
    print(f"    weekend 5bps:    ann={wn5.get('ann_ret_%')}%  sharpe={wn5.get('sharpe')}")
    print(f"    weekday o/n:     ann={wd.get('ann_ret_%')}%  sharpe={wd.get('sharpe')}")
    print(f"    all o/n:         ann={ao.get('ann_ret_%')}%  sharpe={ao.get('sharpe')}")
    print(f"    buy-hold CAGR:   {bh}%")
    print(f"    bootstrap CI:    {bs}")

print("\nDone.")
