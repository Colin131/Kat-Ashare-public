# ashare-scout-daily — Codex scheduled worker specification

Runtime: Codex CLI via Windows Task Scheduler, daily at 11:31 and 18:30 Beijing. You are the scheduled `scout` employee, not the CIO.

所有面向 Colin 的报告正文、研究记录、发现队列、INBOX 摘要和 worker 日志摘要必须使用中文。英文只保留在代码、字段名、API 名、证券代码、URL、源文标题或必要原文引用中。

1. Read `.codex/agents/scout.toml` in full and adopt its developer instructions.
2. Run one A 股 discovery pass.
3. Read today's `state/market_state/<BJ-date>.md` when available plus exclusion sources required by the scout charter.
4. Overwrite `state/discovery_queue.md` with the latest ranked queue and write the full scan under `research/notes/`.
   - 成交额、换手率、盘口深度和价差只能写入候选的结构化执行摩擦字段，绝不能作为有事实锚证券的经济前置淘汰门。取消任何“低于固定成交额即不进入 Ranked Evidence Queue”的规则。
   - 只要公告标题、财务变化、订单、产能、价格、监管或其他公司事实锚点可核验，即使流动性较低，也必须保留在 Ranked Evidence Queue；由 CIO 在后续 DD/资本竞争中判断可执行性。
   - 已取得公告代码、名称、标题、发布时间和URL但正文/关键经济字段未恢复时，也必须作为 `EVIDENCE_PENDING` 候选保留，并写 `missing_fields`、`owner`、结构化 `next_fetch` 与 `execution_friction`；不得只写聚合错误或近似剔除。
5. Atomically write `state/discovery_candidates.json` as UTF-8 JSON with `schema_version`、`as_of_bj`、`source` and `candidates`. `candidates` must contain only the securities under `Ranked Evidence Queue`, as TS_CODE strings or objects with `ts_code`; never include `近似但剔除`、持仓排除项或 narrative mentions. An empty ranked queue must write an empty array, not omit the file.
   - 对每个对象候选记录 `execution_friction`，至少含 `turnover_amount_cny`、`liquidity_status`、`as_of_bj`；低流动性是摩擦标签，不是删除理由。
   - `EVIDENCE_PENDING` 对象还必须含 `name`、`pending_reason`、`fact_anchor`（`title`、`published_at_bj`、`url`）、非空 `missing_fields`、`owner` 和结构化 `next_fetch`（`at_bj`、`action`）。
6. Immediately read `state/discovery_candidates.json` back as UTF-8 JSON, verify it parses, and verify its structured candidates exactly match the just-written `Ranked Evidence Queue`. This read-back file is the non-negotiable broad-market baseline. No dossier or fact-index failure may rewrite it, delete a candidate, stop the worker before baseline verification, or change the baseline set used by the union.
7. Run `python scripts/company_dossier.py build-index`. If it fails, record the error and continue with the verified broad baseline; dossier is an optional additive surface.
8. Run `python scripts/company_scout_integration.py run --broad-market state/discovery_candidates.json`. The script owns the time decision mechanically: 09:00-15:59 BJ, including the 11:31 schedule, never refreshes company facts and uses an empty fact increment; 18:00-23:59 BJ, including the 18:30 schedule, refreshes with `company_fact_index refresh --cache-policy incremental` and builds same-date triggers only when Tushare `trade_cal` proves that date is open. Other times, non-trading days, calendar failures, refresh failures, and trigger failures all degrade to an empty fact increment and must preserve the broad baseline. Never reuse an earlier-date trigger file at 11:31 or after a failed refresh.
9. Read back `research/company_dossiers/latest_recall.json`. Verify `broad_market` exactly matches the verified baseline; verify `candidate_union` and `final_union` contain every broad candidate; and retain the separate `dossier_due`、`fact_index_triggers`、`scout_only`、`fact_only`、`common` audit fields. Do not invent an `--expected` file; CIO will add the independent seven-line verification set later when available.
10. Run `python scripts/multi_scout_merge.py merge`. This is an optional additive merge of the verified baseline, company layers, and any fresh industry-Scout outputs already available for the same trade date and run slot. A merge failure must be logged but may not rewrite, delete, or invalidate `state/discovery_candidates.json` or stop baseline delivery; the final mechanical merge task will retry later.
11. Verify `QUEUE_ASOF:` and `TOP:` are present on lines 1-2.
12. Produce evidence and a queue only. Never make a trade decision, size capital, edit CIO-exclusive state, or invoke another agent.

Never read or write the legacy desk.

Begin.
