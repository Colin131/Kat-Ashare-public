#!/usr/bin/env python
"""Delta-neutral funding-rate carry (long spot / short perp) — pre-registered, no tuning.

Harvest = collect funding when short the perp (positive funding -> shorts receive). Two
variants: ALWAYS-ON (always positioned, pays when funding<0) and SELECTIVE (only symbols
with trailing-30d mean funding > 0). Equal-weight across available perps.

Honest model + caveats:
  - return on capital ~= captured funding, assuming UNIFIED/portfolio margin (~1x notional
    on capital). With SEGREGATED margin (spot + 1x perp) the yield ~halves. Shown: gross,
    and net (minus a 4%/yr cost haircut for fees + periodic re-hedge + slippage at small size).
  - omits basis P&L (delta-neutral -> first-order zero) and liquidation/counterparty risk.
  - this is a STRUCTURAL yield, not a predictive edge; key test = consistency + low corr to BTC.
"""
import sys, io, pathlib, numpy as np, pandas as pd
try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
except Exception:
    pass

DATA = pathlib.Path(__file__).resolve().parent / "data"
FUND = DATA / "funding"
ANN = 365
COST_YR = 0.04          # net haircut: fees + re-hedge + slippage (conservative, small size)


def load_funding():
    out = {}
    for f in sorted(FUND.glob("*.parquet")):
        s = pd.read_parquet(f)["fundingRate"]
        out[f.stem] = s.resample("1D").sum()      # daily total funding (3x 8h)
    return pd.DataFrame(out).sort_index()


def stats(daily):
    r = daily.dropna()
    eq = (1 + r).cumprod()
    return dict(Sharpe=(r.mean() / r.std() * np.sqrt(ANN)) if r.std() > 0 else np.nan,
                AnnRet=eq.iloc[-1] ** (ANN / len(r)) - 1 if len(r) else np.nan,
                MaxDD=(eq / eq.cummax() - 1).min(),
                posDays=(r > 0).mean())


def year_sharpe(daily):
    r = daily.dropna()
    return {y: (g.mean() / g.std() * np.sqrt(ANN)) if g.std() > 0 else np.nan
            for y, g in r.groupby(r.index.year)}


def main():
    F = load_funding()
    avail = F.notna()
    print(f"funding universe: {list(F.columns)}")
    print(f"span {F.index[0].date()} -> {F.index[-1].date()}   cost haircut={COST_YR:.0%}/yr\n")

    print("per-symbol standalone funding (long-spot/short-perp, gross):")
    for c in F.columns:
        st = stats(F[c])
        print(f"  {c:10s} annRet {st['AnnRet']:>6.1%}   Sharpe {st['Sharpe']:>5.2f}   "
              f"MaxDD {st['MaxDD']:>6.1%}   posDays {st['posDays']:>4.0%}")

    w = avail.div(avail.sum(axis=1), axis=0)
    gross = (w * F).sum(axis=1)
    net = gross - COST_YR / ANN
    trail = F.rolling(30, min_periods=10).mean()
    sel = (trail > 0) & avail
    wsel = sel.div(sel.sum(axis=1).replace(0, np.nan), axis=0)
    sel_net = (wsel.fillna(0) * F).sum(axis=1) - COST_YR / ANN

    btc = pd.read_parquet(DATA / "BTCUSDT_1d.parquet")["close"].pct_change()
    corr = pd.concat([net, btc], axis=1).dropna().corr().iloc[0, 1]

    series = {"carry ALWAYS gross": gross, "carry ALWAYS net": net, "carry SELECTIVE net": sel_net}
    years = sorted({y for s in series.values() for y in year_sharpe(s)})
    print("\nper-year SHARPE:")
    hdr = f"{'variant':22s}" + "".join(f"{y%100:>6d}" for y in years) + f"{'| full':>8s}{'AnnRet':>8s}{'MaxDD':>7s}"
    print(hdr); print("-" * len(hdr))
    for name, s in series.items():
        ys = year_sharpe(s); st = stats(s)
        print(f"{name:22s}" + "".join(f"{ys.get(y, float('nan')):>6.2f}" for y in years)
              + f"{st['Sharpe']:>8.2f}{st['AnnRet']:>8.1%}{st['MaxDD']:>7.1%}")
    print(f"\ncorr(carry net, BTC daily) = {corr:+.2f}   (near 0 = genuinely market-neutral / uncorrelated)")


if __name__ == "__main__":
    main()
