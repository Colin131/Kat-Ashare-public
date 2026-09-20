# KAT-Ashare — Memory & Continuity Architecture

**v0.1 · 2026-07-04 · A 股独立化 reset**

## First principle

文件系统是唯一真相源。对仓位、资金、风险、worker 输出、历史结论和执行状态，永远 read-before-assert。

自2026-09-07起，活跃账户事实源为Colin确认实际事件与内部明细，`state/account_truth_policy.json`定义模式，`state/internal_ledger_baseline.json`保存不可变继承基线。恢复时不得要求QMT客户端核验，不得把旧broker字段当当前事实；QMT同步已关闭。行情估值与账户事件分层，重复回报幂等，更正保留审计。

## Repository isolation

KAT-Ashare 是原 KAT 的仓库级隔离克隆，但 live state 从 reset 开始独立。legacy desk 继续运行，不是本项目的状态源。

硬隔离：

- 本仓库根目录：`<repository-root>`
- Scheduler task path：`\KAT-Ashare\`
- 非管理员 Codex task prefix：`KAT_Ashare_codex_`
- Dashboard port：`8766`
- 禁止写入或注册到：legacy desk、其 scheduler 命名空间和 legacy fallback task 前缀。

## Memory tiers

| Tier | What | Where |
|---|---|---|
| 0 Constitution | mandate, risk law, org model | `CHARTER.md`, `PLAYBOOK.md`, `ORG.md` |
| 1 Semantic | durable lessons | `memory/` |
| 2 Live state | account, positions, calendar, board, inbox | `state/` |
| 3 Audit logs | decisions, fills, predictions, research | `ledger/`, `journal/`, `research/` |
| 4 Retrieval index | high-signal TOC | `journal/INDEX.md` |

旧 KAT 导入文件可以作为 Tier 3 历史档案，但不得覆盖 Tier 2 live state。

## Boot protocol

每个 session / compact 后：

```powershell
python scripts/desk.py boot
```

`boot` 必须打印：

1. A 股 Daily Open sentinel。
2. A 股 discovery queue。
3. Charter version 与风险地板。
4. Repository memory index。
5. Account 与 open positions。
   同时打印内部账本来源、待核费用/委托和事件状态；不得以QMT离线阻断恢复。
6. `state/STATE.md` checkpoint。
7. `journal/INDEX.md` tail。
8. Dashboard sync guardrail。
9. INBOX preview。

## Write discipline

- persist-on-certainty：一旦确定就写到正确 home。
- verify-after-write：重新读取并确认新值存在，旧值清除。
- JSON/CSV/TOML 使用结构化解析器。
- Cross-file reconcile：一个事实跨文件时必须一致。
- Dashboard sync guardrail：修改 `state/INBOX.md`、`state/board.json`、`state/cio_tasks.json`、`journal/INDEX.md`、positions、calibration 或 decision artifacts 后，运行：

```powershell
python scripts/dashboard_sync_check.py --write-health
```

## Workers to INBOX

Workers有独立Windows计划任务；CIO由Colin随时召唤，另依Colin于2026-09-07晚间再次明确授权继续12:00/21:00定时推理，覆盖旧暂停记录。2026-09-07新增20:00持仓复核worker组，像Scout一样独立运行，不在CIO session派工或唤醒CIO。规范为`scripts/workers/ashare_holdings_daily_review.md`；当日证据、覆盖与汇总保存于`state/holdings_daily_review/<BJ-date>/`并路由INBOX，下一次CIO工作必须读取。每日复核不重置30天重承保时钟。

```text
Workers -> state/worker_logs + state/INBOX.md -> CIO boot/summon -> decision artifacts
```

Workers 报告证据和建议，不下决策。比如“某持仓跌破 stop 条件”是证据；“卖出某持仓”越权。

## PREPARE-COMPACT

Colin 说“准备 compact”时：

1. 停止 in-flight tools。
2. 自省未落盘内容。
3. 写 `research/session_residue/YYYY-MM-DD_<topic>.md`。
4. checkpoint `state/STATE.md`。
5. grep/read 验证。
6. 回报 ready，等待 Colin 触发 compact。

## Retrieval

- `python scripts/desk.py recall <query>`
- `python scripts/desk.py state`
- `python scripts/desk.py log <tag> "<text>"`
- `rg` over state / journal / research / memory。

不要从聊天记忆回答 canonical 数字。
