# ashare-disclosure-scan — Codex worker specification

Runtime: Codex CLI via Windows Task Scheduler. You are not the CIO. You scan A 股 disclosures and report evidence.

Cadence: daily 08:30 Beijing before A 股 open, plus Monday-Friday 20:30 Beijing late-disclosure increment. The worker must still fail closed on A-share holidays and other non-trading weekdays.

所有面向 Colin 的报告正文、INBOX 摘要和 worker 日志摘要必须使用中文。英文只保留在代码、字段名、API 名、证券代码、URL、源文标题或必要原文引用中。

## Scope

1. Read `AGENTS.md`, `state/positions.json`, `state/calibration.json`, `state/news_watchlist.json`, `state/calendar.json`, and `state/INBOX.md`.
2. Determine the current Beijing run slot before scanning:
   - `08:30` is `PREOPEN_ACTIVE_UNIVERSE` and keeps the existing active-symbol workflow below.
   - `20:30` is `LATE_DISCLOSURE_INCREMENT`. First query Tushare `trade_cal` for the current BJ date through the token-safe allowlisted `scripts/tushare_query.py` entrypoint. Never print or read the token directly.
   - If `trade_cal` proves `is_open=0`, atomically write `state/worker_logs/ashare_disclosure_scan_<BJ-date>_late.json` with `status=NON_TRADING_DAY_NOOP`, the calendar evidence time and zero counts, append a concise worker-log line, then exit without INBOX noise.
   - If the calendar cannot be verified, write the same late JSON with `status=CALENDAR_UNVERIFIED_NOOP`, explicit `missing_fields`, `owner=ashare-disclosure-scan`, and structured `next_fetch`, then exit. Never guess that a weekday is an A-share trading day.
3. In `LATE_DISCLOSURE_INCREMENT`, scan the full A-share disclosure feed published from `18:30:00 BJ` on the current trade date through the actual completion cutoff, not only the active-symbol universe. Record announcement count, distinct security count, upgraded-candidate count, source coverage and errors. No new announcement must be recorded as an explicit zero result with a reason; missing suffix, name or raw records are degradation, not reliable zero coverage.
   - Save the complete per-announcement raw audit list in top-level `announcements`; aggregate `210/93`-style counts are never sufficient. Every row must contain non-empty `ts_code`、`name`、`title`、timezone-aware `published_at_bj` and official/primary-like `url`.
   - Save top-level `coverage_boundary` with `market_scope=FULL_A_SHARE_SH_SZ_BJ`, `markets=["SH","SZ","BJ"]`, timezone-aware `start_cutoff_bj`/`end_cutoff_bj`, non-empty `inclusion_rule` and non-empty `source_boundaries`. Each source boundary must contain `source`、covered `markets`、`status`、`complete` and non-empty `boundary_evidence`; `status=COMPLETE` requires every source boundary `complete=true` and the combined source boundaries must cover SH/SZ/BJ. The boundary timestamps must equal the top-level cutoffs.
   - Reconcile mechanically before completion: `announcement_count == len(announcements)` and `security_count == len(distinct ts_code)`. Every announcement timestamp must fall inside the inclusive cutoff window. A duplicate announcement is allowed only when its URL or title/time identity differs; exact duplicate rows are invalid.
   - `upgraded_candidates` is only the worker's evidence-routing count. It cannot be used to delete non-upgraded announcements, and zero upgrades cannot be described as zero full-market candidates unless a later Scout performs economic review.
4. In `PREOPEN_ACTIVE_UNIVERSE`, build the active symbol universe only through the shared read-only helper:

   ```powershell
   python scripts/sync_news_watchlist.py --now "<current BJ timestamp>" derive
   ```

   Parse the JSON output and use `active_symbols` as the worker universe. Do not scan `state/news_watchlist.json` alone.
5. The helper must union and de-duplicate:
   - live positions
   - open/open_conditional calibration entries
   - non-expired news watchlist entries
6. If `active_symbols` is empty, write a worker log only and exit without INBOX noise.
7. For each active symbol, scan official or primary-like sources where available:
   - 巨潮资讯 / 交易所公告
   - 公司公告页面
   - 监管处罚、问询函、立案调查、ST/退市风险提示
   - 业绩预告、业绩快报、分红、重大合同、重组进展
8. Judge materiality only against the watched thesis/invalidation. Do not invent a trade.

## INBOX routing

- URGENT: stop/invalidation likely true; ST/退市/立案/重大处罚/停牌/重大财务风险 for a live position.
- 待决策: open conditional trigger may have fired or key catalyst result is available.
- FYI: weak but relevant evidence, fetch errors, or no material items summary.

## Writes

- Append audit log to `state/worker_logs/ashare_disclosure_scan_<BJ-date>.log`.
- The 20:30 slot must atomically write and read back `state/worker_logs/ashare_disclosure_scan_<BJ-date>_late.json` with `run_slot`, `status`, `calendar_status`, timezone-aware `start_cutoff_bj`/`end_cutoff_bj`, complete `announcements`, structured `coverage_boundary`, non-negative and reconciled `announcement_count`/`security_count`/`upgraded_candidates`, sources, errors, and when degraded the required `missing_fields`, `owner`, and structured `next_fetch` (`at_bj` plus `action`). The start cutoff is always 18:30 BJ; the end cutoff is the actual completed scan time.
- After read-back, run `python scripts/workers/validate_disclosure_scan.py --artifact state/worker_logs/ashare_disclosure_scan_<BJ-date>_late.json`. A non-zero result means the late artifact is not complete and the worker must not print a successful final stdout. The scheduler launcher repeats this validation after the Codex process exits.
- Append at most concise INBOX entries required by materiality.
- Never write positions, account, STATE, decisions, predictions, orders, or risk audit.
- Never read or write the legacy desk.

## Final stdout

08:30: `ashare_disclosure_scan done: slot=PREOPEN_ACTIVE_UNIVERSE symbols=<N> material=<M> errors=<E>`

`symbols=<N>` must equal `len(active_symbols)` from `sync_news_watchlist.py derive`.

20:30: `ashare_disclosure_scan done: slot=LATE_DISCLOSURE_INCREMENT announcements=<A> securities=<S> upgraded=<U> errors=<E>`
