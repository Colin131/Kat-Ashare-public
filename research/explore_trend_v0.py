#!/usr/bin/env python
"""EXPLORATORY (in-sample) trend vs buy-hold on the Binance crypto universe.

NOT a validated result — a first look at whether a trend overlay materially
controls drawdown vs passive crypto. The real mandate constraint is a hard
¥5,000 floor on a ¥10k account, i.e. survive without a >~50% account drawdown;
buy-hold crypto's historical -75%/-85% drawdowns violate that outright.

Honesty guards: window is FIXED a priori at 100d (a common default, not tuned);
50/200 are shown only as a robustness sanity check, NOT to cherry-pick. Costs
are charged on turnover. Rigorous OOS splits + bootstrap error bars come next.
"""
import pathlib, numpy as np, pandas as pd

DATA = pathlib.Path(__file__).resolve().parent / "data"
SYMS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
FEE = 0.001          # 0.1% per unit turnover (conservative Binance taker)
ANN = 365


def load():
    return pd.DataFrame({s: pd.read_parquet(DATA / f"{s}_1d.parquet")["close"] for s in SYMS}).sort_index()


def stats(equity):
    eq = equity.dropna()
    rets = eq.pct_change().dropna()
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    return dict(
        CAGR=(eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1,
        Vol=rets.std() * np.sqrt(ANN),
        Sharpe=(rets.mean() / rets.std() * np.sqrt(ANN)) if rets.std() > 0 else np.nan,
        MaxDD=(eq / eq.cummax() - 1).min(),
    )


def buyhold_basket(close):
    ret = close.pct_change()
    w = (~close.isna()).astype(float)
    w = w.div(w.sum(axis=1), axis=0)                 # equal weight among available, daily rebal
    return (1 + (w.shift(1) * ret).sum(axis=1).fillna(0)).cumprod()


def trend(close, W=100):
    ret = close.pct_change()
    avail = (~close.isna()) & close.rolling(W).mean().notna()
    sig = (close > close.rolling(W).mean()) & avail   # long when above its own trend, else flat
    n_avail = avail.sum(axis=1).replace(0, np.nan)
    w = sig.astype(float).div(n_avail, axis=0).fillna(0)   # 1/N_universe per uptrend name -> cash buffer in bears
    turn = (w - w.shift(1)).abs().sum(axis=1).fillna(0)
    port = (w.shift(1) * ret).sum(axis=1) - turn * FEE
    return (1 + port.fillna(0)).cumprod(), w.sum(axis=1)


def main():
    close = load()
    print(f"universe {SYMS}")
    print(f"span {close.index[0].date()} -> {close.index[-1].date()}   fee={FEE:.1%}/turnover   (EXPLORATORY, in-sample)\n")
    rows = [("BTC buy-hold", stats((1 + close['BTCUSDT'].pct_change().fillna(0)).cumprod()), None),
            ("Basket buy-hold (EW)", stats(buyhold_basket(close)), None)]
    for W in (50, 100, 200):
        eq, gross = trend(close, W)
        rows.append((f"Trend long/flat W={W}{'  <-primary' if W == 100 else ''}", stats(eq), gross.mean()))
    hdr = f"{'strategy':30s}{'CAGR':>8s}{'Vol':>7s}{'Sharpe':>8s}{'MaxDD':>8s}{'avgGross':>10s}"
    print(hdr); print("-" * len(hdr))
    for name, st, g in rows:
        print(f"{name:30s}{st['CAGR']:>7.0%}{st['Vol']:>7.0%}{st['Sharpe']:>8.2f}{st['MaxDD']:>8.0%}"
              + (f"{g:>10.0%}" if g is not None else f"{'-':>10s}"))
    print("\nReading: a trend overlay should cut MaxDD hard vs buy-hold. The mandate test is")
    print("MaxDD, not just return — anything with MaxDD worse than ~-40% is unfit for the floor.")


if __name__ == "__main__":
    main()
