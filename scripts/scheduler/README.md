# KAT-Ashare workers — Codex scheduling

证据workers由Windows Task Scheduler独立运行，与原KAT项目独立。2026-09-07新增每日20:00全持仓前瞻复核`ashare-holdings-daily-review`，与Scout同层，独立逐标取证并机械验收，不在CIO session运行或唤醒CIO。规范见`scripts/workers/ashare_holdings_daily_review.md`；该任务不恢复已暂停的12:00/21:00完整推理。

Hard isolation:

- Root: scheduler scripts resolve the current repository root from their own location.
- Elevated task path: `\KAT-Ashare\`
- Non-elevated worker fallback prefix: `KAT_Ashare_codex_`
- Never touch: `\kk_agent_trader\` or `kk_agent_trader_codex_*`

## Deployed task design

| Task | Cadence (Beijing) | Runtime | Contract |
|---|---:|---|---|
| `ashare-dashboard-supervisor` | at user logon; 1-minute watchdog trigger | PowerShell + Python | keep the KAT-Ashare dashboard on exclusive port 8766; probe `/healthz` every 5 seconds and restart its exact child after 3 consecutive failures; never inspect or stop another project |
| `ashare-qmt-readonly-bridge` | every 5 min, 09:15-17:15 + daily 22:55 | Python | accept supported full-QMT built-in query-only snapshots, fail-closed sync current broker facts, write bridge health; the extended close window verifies producer v7 heartbeats and reconciles cached QMT detail marks to complete same-day formal-close marks |
| `ashare-position-pulse` | every 30 min, 09:35-15:05 on Monday-Friday, then calendar-gated | Python | mark live A-share positions vs stop/target |
| `ashare-market-pulse` | Monday-Friday 11:32 + 15:20, then calendar-gated | Python | midday and post-close market pulse |
| `ashare-etf-market-snapshot` | Monday-Friday 11:35 + 19:55, then calendar-gated | Python | listed ETF quote/IOPV/spread/turnover/share/NAV/fee snapshot with explicit degradation |
| `ashare-etf-scout` | Monday-Friday 11:50 + 20:20, then calendar-gated | Codex Scout | deduplicate ETF economic hypotheses and present at most 10 securities to CIO |
| `ashare-offshore-etf-detail` | Monday-Friday 11:55 + 20:05, then calendar-gated | Python | representative offshore ETF liquidity, premium distribution and tracking diagnostics |
| `ashare-disclosure-scan` | Monday-Friday 08:30 + 20:30, then calendar-gated | Codex | pre-open disclosure/regulatory scan plus trade-day late-disclosure increment from 18:30 to the nightly cutoff |
| `ashare-catalyst-scan` | Monday-Friday 11:05 + 18:30, then calendar-gated | Codex | dated catalyst checks |
| `ashare-scout-daily` | Monday-Friday 11:31 + 18:30, then calendar-gated | Codex | Scout 0 immutable broad-market baseline, then additive dossier/fact union |
| `ashare-scout-resources-cycle` | Monday-Friday 11:31 + 18:32, then calendar-gated | Codex | additive resources and cyclicals discovery |
| `ashare-scout-manufacturing` | Monday-Friday 11:31 + 18:32, then calendar-gated | Codex | additive manufacturing and equipment discovery |
| `ashare-scout-tmt` | Monday-Friday 11:31 + 18:32, then calendar-gated | Codex | additive TMT and technology discovery |
| `ashare-scout-consumer-health` | Monday-Friday 11:31 + 18:32, then calendar-gated | Codex | additive consumer and health-care discovery |
| `ashare-scout-finance-infra` | Monday-Friday 11:31 + 18:32, then calendar-gated | Codex | additive finance, property, utility and transport discovery |
| `ashare-scout-merge` | Monday-Friday 12:15 + 12:50 + 19:50, then calendar-gated | Python | staged/final mechanical union and failure audit; each Scout also attempts an immediate merge |
| `ashare-news-monitor` | Monday-Friday 08:30 + 11:35 + 13:00 + 18:00, then calendar-gated | Codex | material news/regulatory/intraday scan |
| `ashare-holdings-daily-review` | 每天20:00 BJ，含休市日 | 独立Python编排 + 逐标Codex | 动态复核全部非零持仓的剩余收益、风险、期限与机会成本；休市日用最近交易日价格，不唤醒CIO |

Specs live in `scripts/workers/`. Scheduled-task actions contain no investment logic.

## Install or reconcile tasks

Run only after Colin approves scheduling:

```powershell
Set-Location <repository-root>
powershell -ExecutionPolicy Bypass -File scripts\scheduler\install_tasks.ps1
```

只安装或修复看板监督任务时，使用精确任务名定向安装器；它不枚举或修改其他任务：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\scheduler\install_dashboard_supervisor_task.ps1
```

只把现有行情、ETF、Codex和Scout任务改为周一至周五触发并安装统一交易日门禁时，使用精确任务名定向脚本；它不触碰QMT桥或任何legacy任务：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\scheduler\install_trading_day_gates.ps1
```

只修复或重装ETF两项任务时，使用不会触碰其他任务的定向安装器：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\scheduler\install_etf_pipeline_tasks.ps1
```

只安装或重装完整QMT内置只读桥时，使用只触碰精确bridge任务的定向安装器：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\scheduler\install_qmt_bridge_task.ps1
```

## Verify

只安装或修复每日20:00独立持仓复核任务，使用定向安装器：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\scheduler\install_holdings_daily_review_task.ps1
```

该任务不经过既有worker的“休市即退出”launcher，而由独立编排器核对日历并选择当日收盘或最近交易日价格。它不放宽其他worker门禁，不恢复已暂停的CIO定时推理。完整数据、价格时点与缺口验收见`scripts/holdings_daily_review.py`。

```powershell
Get-ScheduledTask -TaskPath '\KAT-Ashare\'
Get-ScheduledTask -TaskPath '\' -TaskName 'KAT_Ashare_codex_*' -ErrorAction SilentlyContinue
```

Validate a Codex worker without executing its spec or writing project files:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\scheduler\run_codex_worker.ps1 `
  -WorkerName ashare-scout-daily `
  -SpecPath scripts/workers/ashare_scout_daily.md `
  -ValidateOnly
```

Manually run a live task. Use the elevated namespace when installed there:

```powershell
Start-ScheduledTask -TaskPath '\KAT-Ashare\' -TaskName 'ashare-scout-daily'
```

Use the non-elevated fallback when the Codex task is registered with the project prefix:

```powershell
Start-ScheduledTask -TaskPath '\' -TaskName 'KAT_Ashare_codex_ashare-scout-daily'
```

## Logs

- Worker audit log: `state/worker_logs/<worker>_YYYY-MM-DD.log`
- Scheduler/CLI log: `state/worker_logs/scheduler_<worker>_YYYY-MM-DD.log`
- CIO attention queue: `state/INBOX.md`
- Six-Scout union: `state/scout_union/latest.json` and `state/discovery_union_queue.md`
- ETF market snapshots: `state/etf_market_snapshots/<BJ-date>.json`，其中`passive_offshore_universe`是外围被动ETF独立研究层的机械入口
- Offshore ETF detail metrics: `state/offshore_etf_metrics/<BJ-date>.json`，包含代表产品的20日成交、历史正式折溢价和NAV相对底层指数/汇率的跟踪诊断
- Full-QMT bridge health: `state/qmt_bridge/health.json`；当前普通委托只代表当前客户端可见缓存，历史成交与云条件单不可见时必须显式保留人工权威来源

Workers report evidence and suggestions only. They never decide, size, enter, exit, or alter CIO-exclusive state.

## Operational constraints

- The machine must be powered on and the user must be logged in; missed tasks use `StartWhenAvailable`.
- 行情、ETF、Codex和Scout任务的第一层门禁是周一至周五Weekly trigger；第二层由launcher调用`scripts/workers/trading_day_gate.py`。周末按确定性规则安全退出，工作日必须由Tushare SSE `trade_cal`证明`is_open=1`；法定休市日或日历不可验证时写`NON_TRADING_DAY_NOOP`/`CALENDAR_UNVERIFIED_NOOP`到`state/worker_health/trading_calendar_gate/<worker>.json`并在启动业务逻辑前退出。`ashare-position-pulse`、`ashare-market-pulse`和`multi_scout_merge.py`另有进程内同源门禁，防止绕过launcher的直接运行写入marks、INBOX或Scout并集。
- ChatGPT/Codex authentication must remain valid.
- Codex workers need outbound network access.
- `ashare-disclosure-scan`的08:30与20:30两档均为周一至周五Weekly触发，并在Codex启动前统一校验Tushare `trade_cal`。非交易日或日历不可验证时不得扫描或制造候选；20:30档除统一门禁health外，规范内仍保留当日late JSON审计契约。交易日20:30档扫描18:30主扫描截止之后的全市场新增公告，并原子写`state/worker_logs/ashare_disclosure_scan_<BJ-date>_late.json`，供21:00 closure的`late_disclosure`层引用。该JSON必须保存逐公告`ts_code/name/title/published_at_bj/url`、沪深北覆盖边界，并使公告数及去重证券数与逐条清单勾稽；Codex退出后launcher会调用`scripts/workers/validate_disclosure_scan.py`，契约失败时任务返回非零，不能把聚合计数当作完整交付。
- The ETF snapshot reads `TUSHARE_TOKEN` only from the scheduled user's environment. It also obtains Tencent quote-time price, bid/ask, IOPV and a mechanically reconciled IOPV premium, then classifies mainland-listed passive offshore equity ETFs and explicitly excludes active/enhanced ETFs, ETF-linked funds, LOFs and FOFs. Delayed formal NAV/share publication remains explicit, but formal NAV lag alone no longer blocks the independent secondary-market pricing path when current IOPV is reconciled.
- Tushare Pro clients use `scripts.data.tushare_runtime.create_pro_client`. `KAT_TUSHARE_PROXY_POLICY=auto` inherits normal/real proxies and fails closed whenever a selected scheme points at the confirmed loopback discard endpoint `127.0.0.1:9`; repository code never bypasses that boundary. On the production Windows host, the system proxy remains enabled and Clash Verge owns only the exact `api.tushare.pro` and `api.waditu.com` `DIRECT` rules, leaving every other destination under the existing Clash policy. `inherit` forces normal proxy inheritance; `direct` is explicit but is refused inside a network-disabled sandbox. Formal employees use the allowlisted `scripts/tushare_query.py` through an explicitly approved outside-sandbox `exec`; it accepts no URL, token, arbitrary endpoint or code, and emits a token-free audit envelope. `python scripts/tushare_smoke.py --trade-date YYYYMMDD` separates network, permission and empty-data outcomes; `python scripts/tushare_route_audit.py --require-runtime-evidence` verifies persistent and active Clash rules plus one Tushare-DIRECT and one non-Tushare-proxy log observation.
- `INBOX.md` is still a shared read-mutate-write surface. `ashare-catalyst-scan` and `ashare-scout-daily` intentionally both have an 18:30 run per CIO/Colin schedule; future higher-frequency designs should move to append-only events plus a derived inbox.
- Company fact changes do not have a separate task. Scout 0 keeps the 11:31 fact increment empty and may refresh same-date fact triggers at 18:30 only after the broad baseline is safely written and read back.
- Five sector Scouts never write the baseline or INBOX. Each writes `state/scout_specialists/<scout_id>/latest.json`; `multi_scout_merge.py` accepts only same-date, same-slot valid outputs and ignores missing, stale or invalid specialists while retaining the complete baseline.
- All scheduled Codex employees use `gpt-5.6-sol` with `high` reasoning through `run_codex_worker.ps1`.
- The local dashboard is not an evidence worker. Its only persistent runtime is
  the exact KAT-Ashare dashboard supervisor task, which owns port 8766,
  starts at interactive user logon, probes `/healthz` every five seconds,
  restarts only its own Python child after three consecutive failures, and has
  a one-minute watchdog trigger for the launcher itself.
  The application uses an exclusive socket bind so manual duplicate starts fail
  instead of sharing the port.
- The full-QMT bridge worker never imports external xtquant, never reads `MINI_QMT_*`, and never falls back to a retired interface. Missing/stale/invalid input, account mismatch, asset-identity failure, or position set/quantity mismatch fails closed before canonical writes.

## PowerShell UTF-8 guardrail

Root cause of prior mojibake risk: Windows PowerShell can capture child-process stdout/stderr with the console code page before `Add-Content -Encoding utf8` writes the log. That means the final file can be UTF-8 while already containing corrupted Chinese text.

Current launchers set `[Console]::InputEncoding`, `[Console]::OutputEncoding`, `$OutputEncoding`, `$PSDefaultParameterValues['*:Encoding']`, `PYTHONUTF8`, and `PYTHONIOENCODING` before running Python or Codex. Keep this in every scheduler launcher. Do not pipe Chinese literals through PowerShell into `python -`; use UTF-8 files, structured JSON/CSV/TOML parsers, or `apply_patch`, then read back with `Get-Content -Encoding UTF8` and scan for consecutive question-mark mojibake.

## Uninstall KAT-Ashare tasks only

```powershell
Get-ScheduledTask -TaskPath '\KAT-Ashare\' | Unregister-ScheduledTask -Confirm:$false
Get-ScheduledTask -TaskPath '\' -TaskName 'KAT_Ashare_codex_*' -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false
```
