# KAT-Ashare Data Layer

This folder owns KAT-Ashare's A-share data routing.

Current routing:

1. Tushare subscription via `TUSHARE_TOKEN` as the primary online source for A-share research, disclosures, flows, fundamentals, official calendars, daily bars, and paid specialty fields.
2. AKShare / Eastmoney / mootdx as online realtime snapshot, cross-check, and fallback surfaces. Eastmoney-backed surfaces must be throttled because they can IP-limit.
3. `KKQUANT_DATA_DIR` as an optional read-only batch/history/backtest data lake. Use it for large historical scans, backtests, and gap fills, not as the default current-decision source.

Operational note: if a specific Tushare realtime endpoint is not enabled on the token, the router falls back to Tushare latest official daily snapshot first, then other online providers when available.

All production and reusable research Pro clients go through
`scripts.data.tushare_runtime.create_pro_client`. The default
`KAT_TUSHARE_PROXY_POLICY=auto` preserves normal and real user proxies and
fails closed whenever a selected scheme points at the confirmed loopback
discard proxy `127.0.0.1:9`. It never guesses that a missing sandbox flag makes
that discard endpoint safe to bypass. On the production Windows host, the
system proxy remains enabled and Clash Verge owns the two exact rules
`DOMAIN,api.tushare.pro,DIRECT` and `DOMAIN,api.waditu.com,DIRECT`; all other
traffic continues through the normal Clash rule set. `inherit` forces normal
proxy inheritance; `direct` is an explicit exact-host override and is refused
inside a network-disabled sandbox.

Formal employees must use the strict read-only allowlist entrypoint instead of
direct `ts.pro_api`. It accepts only allowlisted endpoints and scalar parameters,
never accepts or prints a token, and confines optional JSON output below
`research/notes/_scratch/tushare_queries/`. Run it through an explicitly
approved outside-sandbox `exec` when the Codex sandbox disables network:

```powershell
python scripts\tushare_query.py --endpoint top_list --param trade_date=20260826
python scripts\tushare_query.py --endpoint daily --param ts_code=600519.SH --param start_date=20260801 --param end_date=20260826 --output research\notes\_scratch\tushare_queries\600519_daily.json
python scripts\tushare_query.py --describe
python scripts\tushare_smoke.py --trade-date 20260826
```

Commands:

```powershell
python scripts\data\ashare_router.py validate
python scripts\data\ashare_router.py online-health
python scripts\data\ashare_router.py spot 600519.SH 000001.SZ
python scripts\data\ashare_router.py write-universe
python scripts\data\ashare_router.py daily 600519.SH --tail 5
```

Do not write to the optional `KKQUANT_ROOT` from this repository.
