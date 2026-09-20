#!/usr/bin/env python
"""Walk-forward / per-regime evaluation of PRE-REGISTERED candidates (no tuning).

Universe: ~20 liquid Binance USDT pairs (some delist mid-sample: EOS 2025-05,
MATIC 2024-09 -> forced to cash when not trading, no lookahead, no delisted-hold).

Pre-registered (declared BEFORE looking at results; a-priori params):
  BENCH  BTC buy-hold                      (the bar: beat holding BTC, risk-adjusted)
  BENCH  EW basket (equal-weight available, daily rebal)
  (a)    Governed long-biased core         = EW basket raw edge (value-add is the governor)
  (b1)   XS momentum LONG-ONLY  top5, 60d lookback, 7d rebal
  (b2)   XS momentum LONG-SHORT top5/bot5, 60d lookback, 7d rebal (dollar-neutral; market-
         neutral alpha test; ignores funding/borrow -> optimistic, flagged)

Metric: per-CALENDAR-YEAR Sharpe (regime consistency) + full-period Sharpe/CAGR/MaxDD,
all after turnover costs. A robust edge = positive & decent across most regimes AND beats
BTC. Lookahead-free: weights at close[t] earn ret[t+1].
"""
import sys, io, pathlib, numpy as np, pandas as pd
try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
except Exception:
    pass

DATA = pathlib.Path(__file__).resolve().parent / "data"
FEE = 0.001
ANN = 365
LB = 60
K = 5
REBAL = 7


def load():
    files = sorted(DATA.glob("*_1d.parquet"))
    df = pd.DataFrame({f.name.replace("_1d.parquet", ""): pd.read_parquet(f)["close"] for f in files})
    return df.sort_index()


def perf(daily):
    r = daily.dropna()
    eq = (1 + r).cumprod()
    return dict(Sharpe=(r.mean() / r.std() * np.sqrt(ANN)) if r.std() > 0 else np.nan,
                CAGR=eq.iloc[-1] ** (ANN / len(r)) - 1 if len(r) else np.nan,
                MaxDD=(eq / eq.cummax() - 1).min())


def year_sharpe(daily):
    r = daily.dropna()
    return {y: (g.mean() / g.std() * np.sqrt(ANN)) if g.std() > 0 else np.nan
            for y, g in r.groupby(r.index.year)}


def ew_basket(close, ret):
    w = (~close.isna()).astype(float)
    w = w.div(w.sum(axis=1), axis=0).fillna(0.0)
    return (w.shift(1) * ret).sum(axis=1) - (w - w.shift(1)).abs().sum(axis=1) * FEE


def xs_mom(close, ret, long_short):
    mom = close.pct_change(LB)
    dates, cols = close.index, close.columns
    W = pd.DataFrame(np.nan, index=dates, columns=cols)
    for t in range(0, len(dates), REBAL):
        m = mom.iloc[t].dropna()
        m = m[[c for c in m.index if not np.isnan(close.iat[t, cols.get_loc(c)])]]   # trading at t
        need = 2 * K if long_short else K
        w = pd.Series(0.0, index=cols)
        if len(m) >= need:
            rk = m.sort_values()
            w[rk.index[-K:]] = 1.0 / K
            if long_short:
                w[rk.index[:K]] = -1.0 / K
        W.iloc[t] = w.values
    W = W.ffill().fillna(0.0)
    W = W.where(close.notna(), 0.0)                      # forced to cash when not trading / delisted
    return (W.shift(1) * ret).sum(axis=1) - (W - W.shift(1)).abs().sum(axis=1) * FEE


def main():
    close = load()
    ret = close.pct_change()
    print(f"universe: {len(close.columns)} pairs, {close.index[0].date()} -> {close.index[-1].date()}")
    print(f"pre-registered, no tuning. LB={LB} K={K} rebal={REBAL}d fee={FEE:.1%}/turnover\n")

    series = {
        "BTC hold":        ret['BTCUSDT'],
        "EW basket (a)":   ew_basket(close, ret),
        "XSmom LONG (b1)": xs_mom(close, ret, False),
        "XSmom L/S (b2)":  xs_mom(close, ret, True),
    }
    years = sorted({y for s in series.values() for y in year_sharpe(s)})
    print("Per-year SHARPE (regime consistency):")
    hdr = f"{'candidate':18s}" + "".join(f"{y%100:>6d}" for y in years) + f"{'| full':>8s}{'CAGR':>7s}{'MaxDD':>7s}"
    print(hdr); print("-" * len(hdr))
    for name, s in series.items():
        ys = year_sharpe(s); p = perf(s)
        row = f"{name:18s}" + "".join(f"{ys.get(y, float('nan')):>6.2f}" for y in years)
        print(row + f"{p['Sharpe']:>8.2f}{p['CAGR']:>7.0%}{p['MaxDD']:>7.0%}")
    print("\nbar = beat 'BTC hold' risk-adjusted, consistently across years. "
          "L/S is market-neutral (should not need a bull).")


if __name__ == "__main__":
    main()
