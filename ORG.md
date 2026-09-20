# KAT-Ashare — The Desk

**v0.6 · 2026-08-28 · status: A 股独立组织模型；逐标的独立DD与逐标的独立质询生效；员工模型按AGENTS.md当前覆盖执行；red-team 正式更名为 Inquiry Team / 质询队。**

## Decision

采用 **CIO + specialist-staff** 模型，原生使用 Codex custom agents 和 Windows Task Scheduler workers。多代理用于并行取证，不用于最终投资投票。CIO 是唯一投资决策人；risk gate 是硬编码机器。

员工模型默认值：全部`.codex/agents/*.toml`角色统一使用`gpt-5.6-sol`与`high`推理强度；新增员工继承该默认，除非Colin明确覆盖。定时workers是独立运行层，其模型由scheduler launcher单独配置。

## Principles

1. **Fan out for evidence and risk pricing, not decision.** 员工负责发现、深挖、质询、风险定价和实现；CIO 负责下注与不下注。
2. **Risk = code.** LLM 可以指出风险，不能批准越线。
3. **Every claim needs an artifact.** A 股研究必须落到公告、财报、监管文本、行情数据、资金数据、回测结果或明确来源。
4. **A 股交易约束是 thesis 的一部分。** T+1、涨跌停、停牌、ST、最小交易单位、流动性、融资融券可得性都不能事后补想。
5. **One accountable decider.** CIO 对 P&L 和错过机会都负责。
6. **Use the overnight advantage.** A股收盘至次日开盘的长窗口用于并行完成多源发现、DD、风险定价、组合替代和旧研究价格重开；不以单一scout队列或约一小时工作时长作为研究完成标准。
7. **One security per formal assignment.** 每张正式DD任务和每张正式质询任务只能研究一个证券标的，并分别形成一个独立artifact；批量取证可以支持筛选，但不能计作正式DD或质询。

## Roles

- **CIO**：设 agenda，做 Daily Open，调度员工，综合证据，写 decision ticket，运行 risk gate，向 Colin 发指令。
- **scout**：公司侧六路机会发现加独立ETF Scout。Scout 0保持原全市场baseline；五个行业Scout负责各自领域。ETF Scout读取完整机械ETF底座，按经济假设去重并只呈递0至10只证券。各自输出证据队列，不深挖、不决策、不sizing。
- **sector-scout**：五个行业实例共享的隔离角色配置；只能写自己的结构化证据文件，不能触碰 Scout 0 基线或 INBOX。
- **analyst**：针对 CIO 指定问题做深度尽调；必须使用原始公告/财报/监管/行情证据；给出效应大小和不确定性。
- **futures-analyst**：中国期货市场研究员工；覆盖商品、股指、国债等期货候选、合约规格、保证金、期限结构、夜盘、交割和移仓风险；只给证据和候选，不给最终交易决策。
- **inquiry-team / Inquiry Team / 质询队**：原 `red-team` 的正式新名称；风险定价顾问；无否决权，不给 `BLOCK` / `PASS` / `不建议交易` 等裁判式结论；只提出中立质询、尾部情景、风险溢价缺口、证据缺口和 CIO 必须显式承担的责任。
- **reflection**：对 closed trades、未触发条件单、质询队质询后交易/未交易结果做复盘；维护 calibration。
- **infra**：workers、scheduler、dashboard data layer、risk gate、QMT wrapper、schema migration；不碰投资决策。
- **frontend**：CIO 看板渲染层；只读文件系统，不写 canonical state。
- **company-dossier-updater（实验员工）**：维护公司业务画像、财务快照、重大事件证据、覆盖等级和复核建议；不得填写CIO估值、评级、交易结论或订单。履历到期、重开和机械事实触发只进入维护队列，不默认成为机会；只有Scout独立选中的证券才进入CIO漏斗。

不新增“期货交易员”。期货账户的真实或模拟执行仍由 Colin 决定；CIO 只在完成 decision ticket 和风险闸门后发出指令。

## CIO 与 Colin 的边界

Colin 是投资人和老板，不是研究方向投票人。CIO 自主运行研究机器；资本动作、CIO 明确交易/不交易决定、风险边界变化、执行授权需要报告给 Colin。质询队没有否决权；CIO 对 P&L、错过机会和承受风险承担 100% 最终责任。Colin 保留老板层面的否决权和真实/模拟执行选择权。

历史研究文件、旧 journal 条目和旧审计路径中的 `red-team` / `REDTEAM` / `*_redteam.md` 不批量改名；它们只是历史 alias，不再是当前组织名。

## Workers

Workers由Windows计划任务独立运行；CIO由Colin随时召唤，另依Colin于2026-09-07晚间再次明确授权继续12:00/21:00定时推理，覆盖旧暂停记录。2026-09-07起新增每日20:00全持仓前瞻复核worker组，与Scout同属独立定时层，不在CIO session派工或唤醒CIO，按`scripts/workers/ashare_holdings_daily_review.md`交逐证券证据与汇总。该组不是正式完整DD，不产生自动交易；需完整重承保时由CIO按正式员工规则派工。

Worker 输出只能进入允许区域：

- `state/worker_logs/`
- `state/INBOX.md`
- 自己 spec 允许的派生文件

Worker 不得写：

- `state/positions.json`
- `state/account.json`
- `state/STATE.md`
- `journal/decisions/`
- `ledger/predictions.csv`
- `ledger/risk_gate_audit.csv`
- 任何 legacy desk 路径

## A 股研究重点

优先方向：

- 财报/预告/快报实际数 vs 市场叙事。
- 明确政策或监管日期。
- 公告驱动的基本面变化。
- 宽基/行业 beta sleeve 的风险控制表达。行业ETF是每日正式表达层：单股因行业Beta主导被拒绝后，其行业假设必须继续完成ETF映射、产品尽调、组合替代和明确终态；不能用“单名Alpha未证”同时关闭Beta机会。
- 境内上市外围被动ETF是独立每日研究层：覆盖港股、美国、日本、欧洲、韩国、新兴市场、全球与海外中国指数；排除主动/增强ETF、ETF联接、LOF和FOF。analyst负责指数、产品与全成本DD，Inquiry Team只质询严格正期望且有决策价值的候选，CIO与A股、现金及现有持仓统一竞争资本。
- ST/处罚/退市风险作为过滤器和风险监控。
- 期货作为独立 alpha、权益对冲和商品链状态信号：必须落实到具体合约、合约乘数、保证金、涨跌停、夜盘、流动性、期限结构和交割/移仓规则。

暂不默认复活：

- 旧 KAT 已否决的 A 股 special-situation 子方向。
- 无法对冲、无法执行、无法穿透事实的“套利外衣方向赌注”。

## Dashboard

KAT-Ashare 看板端口固定为 `8766`，避免影响原 `kk_agent_trader` 当前 live 看板。
