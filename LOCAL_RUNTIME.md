# Local runtime and privacy boundary

This repository publishes reusable code, worker specifications, scheduler source,
tests, agent configuration, and public operating documentation. It never publishes
live account state, broker records, order tickets, decision artifacts, research
evidence, raw data, backtest outputs, worker logs, caches, QMT snapshots, or local
secrets.

Copy `.env.example` to `.env.local` for machine-specific configuration. Keep API
tokens and optional read-only external data paths only in `.env.local` or process
environment variables. `KKQUANT_ROOT` and `KKQUANT_DATA_DIR` are optional; the
repository never writes to either path.

The full-QMT built-in exporter receives its account context only from the QMT
strategy-trading screen. KAT-Ashare does not require or read any external
xtquant path, userdata path, or miniQMT account environment variable. The
account identifier is persisted only in masked form in accepted snapshots.
Machine-specific full-QMT deployment paths remain outside tracked runtime
configuration; tracked documents use placeholders only.

The scheduler launchers resolve the repository root from their own location. To use
a non-default Python interpreter, set `KAT_ASHARE_PYTHON` in the scheduled-task
environment. Do not commit local execution state to work around an ignore rule.
