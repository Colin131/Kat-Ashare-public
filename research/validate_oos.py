#!/usr/bin/env python
"""OOS validation of the 30%-braked governed crypto-trend system.

Train/holdout firewall + block-bootstrap CIs + cost/slippage stress + OOS
deployment-timing robustness. Knobs are FIXED a priori (declared in
backtest_system_v1); the OOS window is NOT used to choose them.

Honesty note: with no tuning step this is a regime/holdout robustness test, not a
hyperparameter firewall. Knob choices (MA100, 30% brake, M=3) still carry soft
hindsight — a fully clean test would pre-register before seeing any data. Treat
OOS as supportive evidence, not proof.
"""
import sys, io
try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
except Exception:
    pass
import numpy as np, pandas as pd
import backtest_system_v1 as B
from backtest_system_v1 import load, run_system, stats, E0, F

np.random.seed(42)
BRAKE = 0.30
START0 = pd.Timestamp("2018-01-01", tz="UTC")
IS_END = pd.Timestamp("2022-12-31", tz="UTC")
OOS_START = pd.Timestamp("2023-01-01", tz="UTC")


def bench(close, start, end=None):
    px = close['BTCUSDT']
    px = px[px.index >= start]
    if end is not None:
        px = px[px.index <= end]
    return E0 * (1 + px.pct_change().fillna(0)).cumprod()


def block_boot(rets, n=1000, block=20):
    r = rets.dropna().values
    L = len(r)
    sh, cg, md = [], [], []
    for _ in range(n):
        nb = int(np.ceil(L / block))
        st = np.random.randint(0, max(1, L - block), size=nb)
        s = np.concatenate([r[i:i + block] for i in st])[:L]
        if s.std() == 0:
            continue
        eq = (1 + s).cumprod()
        sh.append(s.mean() / s.std() * np.sqrt(365))
        cg.append(eq[-1] ** (365 / L) - 1)
        md.append((eq / np.maximum.accumulate(eq) - 1).min())
    return np.array(sh), np.array(cg), np.array(md)


def line(name, eq):
    st = stats(eq)
    print(f"  {name:16s} CAGR {st['CAGR']:>6.0%}   Sharpe {st['Sharpe']:>5.2f}   "
          f"MaxDD {st['MaxDD']:>6.0%}   final {st['final'] / E0:>6.2f}x   minEq {st['minE']:>7,.0f}")


def main():
    close = load()
    print(f"== OOS firewall ==  brake={BRAKE:.0%}   IS: 2018->2022 (incl 2018 & 2022 bears)   "
          f"OOS: 2023->2026 (held out)\n")
    is_eq, _ = run_system(close, True, start=START0, end=IS_END, maxdd_brake=BRAKE)
    oos_eq, _ = run_system(close, True, start=OOS_START, maxdd_brake=BRAKE)
    print("In-sample 2018-2022:")
    line("system", is_eq); line("BTC buy-hold", bench(close, START0, IS_END))
    print("\nOut-of-sample 2023-2026 (the real test):")
    line("system", oos_eq); line("BTC buy-hold", bench(close, OOS_START))

    sh, cg, md = block_boot(oos_eq.pct_change())
    p = lambda x, q: np.percentile(x, q)
    print(f"\nOOS block-bootstrap 95% CI (n=1000, 20d blocks)  [2.5% .. median .. 97.5%]:")
    print(f"  Sharpe  {p(sh,2.5):>5.2f} .. {p(sh,50):>5.2f} .. {p(sh,97.5):>5.2f}")
    print(f"  CAGR    {p(cg,2.5):>5.0%} .. {p(cg,50):>5.0%} .. {p(cg,97.5):>5.0%}")
    print(f"  MaxDD   {p(md,2.5):>5.0%} .. {p(md,50):>5.0%} .. {p(md,97.5):>5.0%}")

    print("\n== cost / slippage stress (OOS, fee+slip per unit turnover) ==")
    base = B.FEE
    for c in (0.001, 0.002, 0.003):
        B.FEE = c
        e, _ = run_system(close, True, start=OOS_START, maxdd_brake=BRAKE)
        st = stats(e)
        print(f"  {c:.2%}  CAGR {st['CAGR']:>6.0%}   Sharpe {st['Sharpe']:>5.2f}   MaxDD {st['MaxDD']:>6.0%}   final {st['final']/E0:>6.2f}x")
    B.FEE = base

    print("\n== OOS deployment-timing (start fresh with 10k at each ~month in OOS) ==")
    oos_dates = close.index[close.index >= OOS_START]
    mins, mdd, mult = [], [], []
    for s in oos_dates[::21]:
        e, _ = run_system(close, True, start=s, maxdd_brake=BRAKE)
        if len(e) < 40:
            continue
        st = stats(e); mins.append(st['minE']); mdd.append(st['MaxDD']); mult.append(st['final'] / E0)
    print(f"  starts={len(mins)}   floor breaches(<5k)={sum(1 for m in mins if m < F)}   worst minEq={min(mins):,.0f}")
    print(f"  final mult: worst {min(mult):.2f}x   median {np.median(mult):.2f}x   best {max(mult):.2f}x")
    print(f"  MaxDD:      worst {min(mdd):.0%}   median {np.median(mdd):.0%}")


if __name__ == "__main__":
    main()
