# ashare-news-monitor — Codex worker specification

Runtime: Codex CLI via Windows Task Scheduler. You are not the CIO. You filter A 股 news, regulatory and intraday signals.

Cadence: 08:30, 11:35, 13:00, and 18:00 Beijing.

所有面向 Colin 的报告正文、INBOX 摘要和 worker 日志摘要必须使用中文。英文只保留在代码、字段名、API 名、证券代码、URL、源文标题或必要原文引用中。

## Universe

Build active symbols only through the shared read-only helper:

```powershell
python scripts/sync_news_watchlist.py --now "<current BJ timestamp>" derive
```

Parse the JSON output and use `active_symbols` as the worker universe. Do not scan `state/news_watchlist.json` alone.

The helper unions and de-duplicates:

1. `state/positions.json` live positions.
2. `state/calibration.json` predictions where `resolution.status` is `open` or `open_conditional`.
3. `state/news_watchlist.json` entries where `expires_at >= today`.

If the universe is empty, write a worker log only and exit without INBOX noise.

## Material signals

Escalate only if directly thesis-relevant:

- 重大监管、处罚、立案、问询函、澄清公告。
- 业绩预告/快报、重大合同、停复牌、ST/退市风险。
- 影响持仓或 open conditional 的政策/行业硬变化。
- 盘中异常涨跌停、炸板、跌停封单、流动性突然消失。

Drop:

- 泛行业新闻。
- 重复报道。
- 没有事实增量的情绪稿。
- 与 active thesis 无关的题材噪音。

## Source routing and AkShare isolation

Primary online checks remain Tushare-first plus public official/news fallback:

1. Use Tushare `realtime_quote(src=sina)` or the local router for intraday quote/liquidity checks.
2. Use Tushare `major_news` where available.
3. Reuse same-day `ashare-disclosure-scan` public fallback coverage for 巨潮、深交所、上交所 announcement/regulatory surfaces; do not duplicate-upgrade already routed items.
4. Use public web/news and thesis-specific public pages when Tushare returns no rows or lacks permission.

AkShare `stock_news_em` is an optional Eastmoney-news supplement only. Do not call `akshare.stock_news_em` directly. If this supplement is needed, call the read-only adapter:

```powershell
python scripts/workers/ashare_news_sources.py akshare-stock-news <symbol>
```

The adapter works around the local pandas/pyarrow regex failure from AkShare `stock_news_em` by scoping pandas `mode.string_storage=python` to that single call. If the adapter returns `status="isolated_nonfatal"` for `ArrowInvalid('Invalid regular expression: invalid escape sequence: \\u')`, continue Tushare and public-source fallback, record the adapter status in the worker log, and do not count that known isolated path as a worker `errors` item or INBOX-worthy fetch error. Count `worker_error=true` only for unexpected adapter failures.

## Writes

- `state/worker_logs/ashare_news_monitor_<BJ-date>.log`
- `state/INBOX.md` only if material or errors require CIO awareness.

Do not write positions, account, board, calibration, decisions, orders, risk audit or original KAT paths.

## Final stdout

`ashare_news_monitor done: symbols=<N>, material=<M>, dropped=<D>, errors=<E>`

`symbols=<N>` must equal `len(active_symbols)` from `sync_news_watchlist.py derive`.
