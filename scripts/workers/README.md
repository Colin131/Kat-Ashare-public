# KAT-Ashare Workers

Workers have a heartbeat. The CIO does not. Windows Task Scheduler fires recurring work; workers write evidence to the filesystem and leave attention items in `state/INBOX.md`. Colin summons the CIO, who reads the inbox and decides.

面向 Colin 的 worker 报告、研究记录、INBOX 摘要、市场状态、发现队列和 worker 日志摘要必须使用中文。英文只保留在代码、字段名、API 名、证券代码、URL、源文标题或必要原文引用中。

## Active worker set

| Worker | Type | Cadence (BJ) | Purpose |
|---|---|---:|---|
| `ashare_position_pulse.py` | Python | A 股交易时段每 30 分钟 | 标记持仓价格，比较 stop/target/事实失效提示 |
| `ashare_market_pulse.py` | Python | A股交易日 11:32 + 15:20 | 午盘与盘后指数/宽度/成交额摘要，写 market pulse |
| `etf_market_snapshot.py` | Python | A股交易日 11:35 + 19:55 | 境内上市股票ETF的实时/收盘价、买卖盘、IOPV、折溢价、成交、份额、费率、NAV与复权因子快照；同时机械分类外围被动ETF；缺数显式降级 |
| `ashare_etf_scout.md` | Codex Scout | A股交易日 11:50 + 20:20 | 读取机械ETF底座，按经济假设与产品替代去重，只向CIO呈递0至10只证券；不作交易决定 |
| `offshore_etf_detail.py` | Python | A股交易日 11:55 + 20:05 | 每个可复算代理族选最高成交代表产品，补取历史成交、正式折溢价分布与NAV相对指数/汇率的跟踪诊断 |
| `ashare_disclosure_scan.md` | Codex | 08:30 | 公告、问询函、监管处罚、业绩预告/快报扫描 |
| `ashare_catalyst_scan.md` | Codex | 11:05 + 18:30 | 检查 calendar 事件和触发条件 |
| `ashare_scout_daily.md` | Codex | 11:31 + 18:30 | Scout 0 全市场基线机会发现 |
| `ashare_scout_resources_cycle.md` | Codex | 11:31 + 18:32 | 资源与周期增量发现 |
| `ashare_scout_manufacturing.md` | Codex | 11:31 + 18:32 | 制造与高端装备增量发现 |
| `ashare_scout_tmt.md` | Codex | 11:31 + 18:32 | TMT与科技增量发现 |
| `ashare_scout_consumer_health.md` | Codex | 11:31 + 18:32 | 消费与医药增量发现 |
| `ashare_scout_finance_infra.md` | Codex | 11:31 + 18:32 | 金融、地产、公用事业与交通增量发现 |
| `multi_scout_merge.py` | Python | 12:15 + 12:50 + 19:50 | 六路候选机械并集和失败审计 |
| `ashare_news_monitor.md` | Codex | 08:30 + 11:35 + 13:00 + 18:00 | 新闻、监管、舆情、盘中异动过滤 |
| `holdings_review_dispatch.py` + `ashare_holdings_daily_review.md` | 独立Python编排 + 逐标Codex workers | 每天20:00，含休市日 | 全部非零持仓按最新有效价格复核剩余收益、风险、时间和机会成本；不在CIO session运行；只交逐标证据、覆盖验收、汇总与INBOX |

## Authority boundary

Workers report evidence and suggestions, never decisions. “某持仓跌破 stop 条件” is valid evidence. “卖出该持仓” exceeds worker authority.

Scout 0 是唯一 `state/discovery_candidates.json` writer。五个行业 Scout 只能写各自的 `state/scout_specialists/<scout_id>/latest.json`；最终候选为基线、履历事实增量和五行业 Scout 的纯并集，任何增量失败都不能删除基线候选。

Every worker must:

1. Write an audit log under `state/worker_logs/`.
2. Write an INBOX item only when the specification calls for CIO attention.
3. Log errors and degrade cleanly.
4. Verify writes before returning success.
5. Never modify CIO-exclusive state or trade artifacts.
6. Never read from or write to the legacy desk.

`etf_market_snapshot.py` 默认写入 `state/etf_market_snapshots/<BJ-date>.json`。顶层`passive_offshore_universe`给出境内上市外围被动ETF的合资格代码、地区分布、产品排除统计及二级市场定价状态计数；该字段只作召回与审计，不作投资排序。它只从进程环境读取 `TUSHARE_TOKEN`，并用腾讯行情补充同时间戳的价格、买一卖一和IOPV；IOPV只有在行情源溢价字段与`price/IOPV-1`于5bp内自洽时才接纳。无 token、主端点无权限、网络失败、同日NAV/份额尚未发布时，输出必须保留缺失字段、最后可得日期或端点错误状态，不得伪造完整覆盖；但正式NAV或份额滞后不得再自动等同于二级市场无法定价。可用 `--date`、重复 `--code`（或逗号分隔代码）和 `--output` 做历史日、代码子集及临时目录运行，`--dry-run` 不落盘。

`offshore_etf_detail.py`默认写入`state/offshore_etf_metrics/<BJ-date>.json`。它对显式代码或每个可复算代理族中成交额最高的代表产品补取约120日基金收盘与正式NAV，并用底层指数和人民币交叉汇率计算历史跟踪差异；宽泛地区代理不得标成跟踪级证据。该脚本只交数据完备性与产品质量指标，不判断指数方向、不估计期望回报，也不生成交易决定。

Scheduling and recovery procedures are in `scripts/scheduler/README.md`.

既有A股行情、ETF、Codex和Scout计划任务先由周一至周五trigger减少周末唤醒，再由统一`trading_day_gate.py`用周末确定性规则或Tushare SSE `trade_cal`作fail-closed校验。`NON_TRADING_DAY_NOOP`与`CALENDAR_UNVERIFIED_NOOP`都必须在业务取数和canonical写入前退出。每日20:00持仓复核是Colin明确授权的独立日历日任务：休市日继续查新事实，但必须用最近交易日行情并注明日期；日历未知保留待补，禁止生成伪当日收盘价。不得为该例外放宽其他workers的门禁。
