# Data Resources

KAT-Ashare may use these external resources:

- Tushare paid subscription: primary online source for A-share research, disclosures, flows, fundamentals, official calendars, daily/minute market data where available, and specialty fields. Use freely when useful; it is subscription-based and not a quota resource to conserve.
- AKShare / Eastmoney / mootdx: online realtime snapshot, cross-check, and fallback surfaces. Eastmoney-backed endpoints can IP-limit and must be throttled.
- `KKQUANT_DATA_DIR`: optional daily-updated offline data from a separate quant research system. Treat as read-only and use mainly for large historical scans, backtests, and gap fills.
- `KKQUANT_ROOT`: optional reference for the other system's dataset update flow. Do not edit or run destructive updates from KAT-Ashare unless Colin explicitly asks.
- kkquant backtest engine: may be used as an external research tool when useful, but outputs for KAT-Ashare must be written under this repository, not into kkquant.
- Tushare token discipline: do not write the plaintext token into tracked files; use `TUSHARE_TOKEN` environment variable or an in-memory session value when calls are needed.
- KAT-Ashare router: `scripts/data/ashare_router.py` is Tushare-subscription-first for current work, with AKShare/Eastmoney/mootdx online fallbacks and kkquant read-only batch/history support.
- Canonical universe outputs: `state/universe/ashare_universe.csv`, `state/universe/sw1_industry_map.csv`, `state/universe/data_catalog.json`, and `state/universe/ashare_universe_summary.json`.
- Backtest bridge: `scripts/backtest/kkquant_bridge.py` only runs KAT-Ashare-local scripts and forces run artifacts into `research/backtests/<run_id>/`.

Boundary:

- Never change kkquant code, scheduler state, datasets, broker config, or live trading state from KAT-Ashare.
- If a research task needs kkquant, prefer read-only inspection first and write derived artifacts to the current repository's `research\` directory.
- Do not default to kkquant for Daily Open, candidate discovery, or trade decisions just because it is convenient. Current-decision work must refresh online data first.
- Do not treat QMT as enabled by default. As of 2026-07-04, Colin will execute manually after CIO reports decisions; QMT read-only wrapper validation is deferred.
