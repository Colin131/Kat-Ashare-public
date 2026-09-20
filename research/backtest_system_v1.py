#!/usr/bin/env python
"""Integrated ACCOUNT-LEVEL backtest v1 (in-sample / exploratory).

Trend signal + vol-targeting + per-position trailing/trend stop + a TWO-TIER risk
governor on a 10,000 CNY account:
  - hard floor 5,000  (mandate failure line; static)
  - ratcheting drawdown brake: de-risk relative to the running high-water mark,
    so accumulated gains are protected (a professional max-DD budget), NOT just
    the static floor. governor cushion = E - max(soft_floor, HWM*(1-maxdd_brake)).

Modes:
  (default)   3-variant comparison (governor OFF / ON with no brake)
  --frontier  sweep the drawdown brake {none,40%,30%,20%}: CAGR vs MaxDD vs floor-safety
  --stress    multi-start floor stress for a single config

Lookahead-free: weights decided at close[t] earn return[t+1]. Costs on turnover.
"""
import sys, io, argparse, pathlib, numpy as np, pandas as pd
try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
except Exception:
    pass

DATA = pathlib.Path(__file__).resolve().parent / "data"
SYMS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]

E0 = 10_000.0
F = 5_000.0          # hard floor (mandate failure line, static)
FP = 5_500.0         # soft floor
M = 3.0
GROSS_CAP = 1.0
TGT_VOL = 0.30
WCAP = 0.50
SLOW = 100
TRAIL = 0.20
VOLW = 30
FEE = 0.001
ANN = 365


def load():
    return pd.DataFrame({s: pd.read_parquet(DATA / f"{s}_1d.parquet")["close"] for s in SYMS}).sort_index()


def stats(eq):
    eq = eq.dropna(); r = eq.pct_change().dropna()
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    return dict(final=eq.iloc[-1],
                CAGR=(eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1 if yrs > 0 else np.nan,
                Vol=r.std() * np.sqrt(ANN),
                Sharpe=(r.mean() / r.std() * np.sqrt(ANN)) if r.std() > 0 else np.nan,
                MaxDD=(eq / eq.cummax() - 1).min(),
                minE=eq.min())


def run_system(close, governor=True, start=None, maxdd_brake=None, end=None):
    C = close.to_numpy()
    R = close.pct_change().to_numpy()
    SMA = close.rolling(SLOW).mean().to_numpy()
    VOL = (close.pct_change().rolling(VOLW).std() * np.sqrt(ANN)).to_numpy()
    dates = close.index
    n, k = C.shape
    active = np.zeros(k, bool); peak = np.zeros(k); w_prev = np.zeros(k)
    E = E0; hwm = E0
    eq, gr, idx = [], [], []
    start_i = 0 if start is None else int(dates.searchsorted(start))
    seen = False
    for t in range(start_i, n):
        if end is not None and dates[t] > end:
            break
        if seen:
            E *= 1.0 + float((w_prev * np.nan_to_num(R[t])).sum())
        seen = True
        if E > hwm:
            hwm = E
        c, sm, v = C[t], SMA[t], VOL[t]
        w_raw = np.zeros(k)
        for j in range(k):
            cj, smj, vj = c[j], sm[j], v[j]
            if np.isnan(cj) or np.isnan(smj) or np.isnan(vj):
                active[j] = False; continue
            if not active[j] and cj > smj:
                active[j] = True; peak[j] = cj
            if active[j]:
                if cj > peak[j]:
                    peak[j] = cj
                if cj < smj or cj < peak[j] * (1 - TRAIL):
                    active[j] = False
            if active[j]:
                w_raw[j] = min(WCAP, TGT_VOL / vj)
        gross_raw = w_raw.sum()
        ref = FP if maxdd_brake is None else max(FP, hwm * (1 - maxdd_brake))
        cap = GROSS_CAP
        if governor:
            cushion = max(0.0, E - ref)
            cap = min(GROSS_CAP, M * cushion / E)
        w_new = w_raw * (cap / gross_raw) if (gross_raw > cap and gross_raw > 0) else w_raw
        E *= 1.0 - float(np.abs(w_new - w_prev).sum()) * FEE
        eq.append(E); gr.append(float(w_new.sum())); idx.append(dates[t])
        w_prev = w_new
    return pd.Series(eq, index=idx), pd.Series(gr, index=idx)


def stress(close, maxdd_brake):
    dates = close.index
    mins, mdds, mults = [], [], []
    for s in dates[130::21]:
        e2, _ = run_system(close, True, start=s, maxdd_brake=maxdd_brake)
        if len(e2) < 60:
            continue
        st = stats(e2); mins.append(st['minE']); mdds.append(st['MaxDD']); mults.append(st['final'] / E0)
    return min(mins), min(mdds), float(np.median(mults)), sum(1 for m in mins if m < F), len(mins)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--frontier", action="store_true")
    ap.add_argument("--stress", action="store_true")
    a = ap.parse_args()
    close = load()

    if a.frontier:
        print(f"Drawdown-brake frontier (in-sample, governed). E0={E0:,.0f}, hard floor={F:,.0f}")
        print("brake = max tolerated drawdown from the running peak (None = static floor only)\n")
        hdr = (f"{'brake':>7s}{'CAGR':>8s}{'MaxDD':>8s}{'Sharpe':>8s}{'finalMult':>11s}"
               f"{'|  worstStart:minE':>20s}{'startMaxDD':>12s}{'medMult':>9s}{'breach':>8s}")
        print(hdr); print("-" * len(hdr))
        for b in [None, 0.40, 0.30, 0.20]:
            eq, _ = run_system(close, governor=True, maxdd_brake=b)
            st = stats(eq)
            wmin, wmdd, medmult, nbr, ntot = stress(close, b)
            lab = "none" if b is None else f"{b:.0%}"
            print(f"{lab:>7s}{st['CAGR']:>8.0%}{st['MaxDD']:>8.0%}{st['Sharpe']:>8.2f}{st['final']/E0:>10.1f}x"
                  f"{wmin:>18,.0f}{wmdd:>12.0%}{medmult:>8.1f}x{f'{nbr}/{ntot}':>8s}")
        print("\nRead: 'MaxDD' is the full-path peak-to-trough; 'startMaxDD' worst is across 139 starts.")
        print("Lower brake -> shallower drawdowns; watch what it costs in CAGR/finalMult.")
        return

    if a.stress:
        wmin, wmdd, medmult, nbr, ntot = stress(close, None)
        print(f"static-floor stress: breaches {nbr}/{ntot}, worst minE {wmin:,.0f}, worst startMaxDD {wmdd:.0%}, medMult {medmult:.1f}x")
        return

    eq_off, g_off = run_system(close, governor=False)
    eq_on, g_on = run_system(close, governor=True)
    bh = E0 * (1 + close['BTCUSDT'].pct_change().fillna(0)).cumprod()
    print(f"span {close.index[0].date()} -> {close.index[-1].date()}  (in-sample, static floor only)\n")
    hdr = f"{'variant':24s}{'finalCNY':>10s}{'CAGR':>7s}{'Sharpe':>8s}{'MaxDD':>8s}{'minEq':>9s}"
    print(hdr); print("-" * len(hdr))
    for name, eq in [("BTC buy-hold", bh), ("System gov OFF", eq_off), ("System gov ON", eq_on)]:
        st = stats(eq)
        print(f"{name:24s}{st['final']:>9,.0f}{st['CAGR']:>7.0%}{st['Sharpe']:>8.2f}{st['MaxDD']:>8.0%}{st['minE']:>9,.0f}")


if __name__ == "__main__":
    main()
