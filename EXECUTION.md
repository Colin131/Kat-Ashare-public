# EXECUTION.md — KAT-Ashare 交易执行通道

**Active as of 2026-09-07。任何真实下单前必须重新读取，不得凭记忆连接账户。**

## 当前阶段：Phase 1 blind sim/live，CIO 不直接下单

- CIO 发出完整、可执行、已落盘并通过 risk gate 的 A 股交易指令。
- Colin 决定该指令是模拟还是真实执行，并控制实际账户与实际仓位。
- CIO以Colin确认的实际事件维护内部明细，以公开行情独立维护估值。
- 当前仓库没有经过验收的自动下单 wrapper，因此 Codex、员工和 workers 均不得直接提交订单。

## 活跃账户事实源：Colin确认成交与内部明细

自2026-09-07起，按Colin明确指示，不再依赖QMT客户端核验账户。模式开关为`state/account_truth_policy.json`，继承基线为`state/internal_ledger_baseline.json`；`state/account.json`和`state/positions.json`为基于已接受基线及Colin确认事件维护的当前账本。行情估值单列来源和时点，不冒充账户新核验。

- Colin回报实际成交时间、标的、份额和价格，买卖方向从明确描述取得；有歧义再核实。CIO负责落盘唯一成交ID、更新持仓、成本、可卖数量与现金，并回读勾稽。未成交指令不记成交。
- Colin于2026-09-07 16:22明确：回报的成交价格已含佣金和全部税费。后续默认按含费净价记账：买入数量乘回报价是最终支出，卖出数量乘回报价是最终净收入；`fee_status=CONFIRMED`、`fee_cny=0`表示无需额外扣费，不是佣金税费本身为零。不再逐笔索取费用或标待核；仅当Colin明确改报不含费价格且额外费用未知时才保留待核。既存历史券商导入费用不追溯改写。出入金、股息及另行发生的税款/公司行动须有实际事实后单独登记，已包含的费用不得重复登记。重复回报幂等，纠错追加审计，不改写原始历史。
- 日常人民币入金/出金使用统一现金事件入口，CIO一次命令内完成校验、写入与短核对，无需每笔再派infra、跑回归或写独立长报告。外部资本流不算投资盈亏，内部受管资金调拨不重复计本金。固定规则与轻量流程见`memory/routine_cash_events.md`；只有代码变更或账目矛盾等异常才升级处理。
- 切换只继承现有账本，不从历史fills重新由零回放，不改变已有本金/HWM/成本/数量；历史QMT来源保留为历史记录，不重新贴今日核验标签。
- 普通委托与云条件以Colin确认的变化维护，但风险语义分离：已知普通未完成委托、未处理成交回报、持仓/可卖量不足及其他真实账户冲突仍是硬门；云条件已知、未知、存在、待取消、待修改或未获Colin实时确认均只作警告，不得阻断任何研究、成票、风控、授权、发布或goal。未知云条件不得冒充零、已取消或互斥，订单提供的原始事实须保留用于人工执行提醒。不得要求登录QMT或120秒/60秒QMT快照，也不要求每次重复核对整个账户。
- 完整QMT同步已退出活跃事实链，旧接收/同步/worker必须尊重模式开关且不得覆盖canonical。技术历史见`QMT_READONLY_BRIDGE.md`；miniQMT永久退休，不是fallback。未来恢复任何QMT同步必须取得Colin新的明确授权。
- 券商手工执行由Colin掌控；仓库`venue: "qmt"`仅保留历史兼容标签，不表示本轮连接QMT或程序下单。
- 管理范围仍为既已接管的完整组合，S12A/独立量化仓库没有独立实盘授权；不同托管位置不构成独立资金池，内部调拨不记为新增本金或收益。

## 下单前硬门

### 2026-09-10新增：晚间研究发布与订单授权互锁

Colin明确要求：漏斗未完成，不能获得完整晚间最终交易决定的发布许可。这是研究质量与执行的互锁，不是新的投资收益率或DD数量门槛。

- 完整晚间决定（包括零新增买卖、全部持有）必须先通过当前实质漏斗、资本与closure验证，再通过实际发布验收。旧版本PASS文件、手写CLOSED、原始输入数量和已做DD数量不构成许可。schema与命令以实际部署的发布门文档为准，缺失或校验错误则保持研究未完成，不能旁路生成可提交授权。
- 夜间新增风险票必须绑定同一研究日期/run_key的有效研究链，并在risk_gate中重新验当前证据。最终发布还须绑定精确订单票面与实际事前审计；研究证据或订单票面变化须重跑订单门禁和发布，不得复用陈旧APPROVED。质询本身按已审阅风险区间复用：区间内或对既定方向更有利的价格、未超过上限的数量不需要再次派质询；超出价格上界、改变方向、超过数量上限或改变止损/目标结构必须拒绝并重新质询。研究资格验证和订单最终发布分层，不能让risk_gate依赖它自己尚未生成的APPROVED形成循环。
- 紧急减险可采用受控的单独风险处置：只减少已持有风险、不得借卖出包装新增风险或组合替换；写明真实失效/风险事实、证据与例外目的，继续遵守可卖数量、普通委托/未处理成交冲突和订单风险门。云条件仅显示人工执行警告，不构成例外或否决。它不表示整轮机会研究完成，也不能让新增风险票获得同一例外。
- 未通过研究门不影响Colin已确认成交的幂等入账、不撤销既有保护、不要求反向交易以修复流程。研究不充分与成交事实是独立层次。
- 研究与最终发布凭据的依赖清单只绑定当轮不可变研究artifact、最终决定、精确订单和上游定版证据，不绑定会在合法成交后变化的`state/account.json`、`state/positions.json`、活动别名或validator源码。账户和持仓仍由每次新订单的risk gate按当前值重新读取；合法入账不会把历史研究凭据误报为篡改，但任何已绑定研究正文、DD、最终决定或订单文件变化仍会使凭据验证失败。
- 本仓库门禁可拒绝机器发布、风险许可和看板完成状态；无法阻止模型自由文本或劫持平台goal工具。CIO因此必须在最终答复引用实际发布验收记录，没有记录不得宣称完整研究完成，也不得将经济草案说成ARMED。人工最终执行仍由Colin控制，交易API继续禁用。

新run实质漏斗使用`research-funnel-v3`和`research-phase-run-v2`轻量状态机；历史`research-funnel-v1/v2`及`research-phase-run-v1`保持只读兼容。研究资格验收入口为`python scripts/validate_evening_release.py --closure state/research_closure/<research_date>.json --write-receipt state/research_publications/<research_date>_evening_research.json`；它不是交易API，也不是订单已获APPROVED。`--verify-receipt <receipt.json>`用于按当前定版研究证据复核，夜间新增风险票以`metadata.research_release_ref`关联该凭据。订单逐笔通过事前risk_gate之后，使用`--finalize-publication <研究凭据路径>`、逐票`--order <票路径>`以及`--write-receipt state/research_publications/<research_date>_evening_final.json`生成最终发布凭据；零新增订单也走该最终发布入口，只是不传`--order`。正式订单最终发布须满足V2风险区间质询、精确订单文件与事前审计关联，不得把研究凭据替代订单风控。

每个新订单必须按顺序满足：

1. 决策票据已写入 `journal/decisions/`，包含 catalyst、edge、概率、entry、size、stop/事实失效、target、horizon 和 A 股交易约束。
2. `state/positions.json`、`state/account.json` 与内部成交明细已读取并交叉核对。
   对现有持仓的任何SELL/COVER、止损重定价或止盈重定价，还必须核对仓库活动票、Colin已回报的普通未完成委托、未处理成交、当前持仓与当日可卖量。云条件单无论已知或未知均不要求实时补核，只原样记录并显示重复卖出/冻结警告；不得回退QMT或miniQMT。
3. `state/account.json.execution_permissions`已核对；开仓标的所属板块或产品权限必须显式为`true`。新克隆账户的权限默认未确认；前三个特殊板块记录在`ashare_boards`，可转债记录在`products.convertible_bonds`，须由投资人确认后更新。权限开放不替代具体产品交易约束、研究与订单级风险闸门，不扩大直接交易授权。
4. order JSON 使用 `venue: "qmt"`，A 股数量满足适用板块的最小交易单位约束。
5. order JSON 通过：

```powershell
python scripts/risk_gate.py --order <order.json>
```

6. `ledger/risk_gate_audit.csv` 出现对应 `APPROVED`，且 thesis ref 存在。任何账户权限变更都会使旧审计失效，必须重新运行。
   待提交的SELL/COVER票若已有云条件信息，可在`broker_condition_reconciliation`原样保留；缺失、未知、已知存在、待取消或待修改均只产生`WARNING_ONLY`，不影响APPROVED。普通未完成委托与未处理成交使用独立`ordinary_order_reconciliation`或兼容字段记录；已知非零、显式未知/待确认冲突、票面数量超过当前持仓或当日可卖量仍由Check 11硬阻断。
7. Phase 1：把指令交给 Colin，不调用 QMT order API。
8. 只有 Phase 2 明确批准并完成 execution-wrapper 验收后，CIO 才能自动执行。

## Phase 1 人工订单单次授权握手

自2026-08-31起，任何Phase 1人工订单除上述硬门外，还必须完成以下一次性授权握手。该规则用于区分“当前经济参数”与“已经取得提交权限”，不替代decision ticket、内部账本勾稽、精确order JSON或`risk_gate.py`。

1. 在decision ticket和事前risk gate尚未全部完成时，任何包含完整证券代码、方向、数量和价格的对话消息都必须首尾标记`WAIT_GATE｜不可提交`，并称为经济参数草案。没有后续`ARMED`和`MATCHED`时，无论参数多么精确，Colin均不得据此提交券商。
2. 只有旧活动普通委托冲突已经对账、内部账本无未处理成交回报及相关数量/现金冲突、decision ticket与order JSON已落盘、`ledger/risk_gate_audit.csv`已有对应的事前`APPROVED`后，CIO才可生成一次性`AUTH_ID`。云条件不需要Colin实时回复或先行撤改；系统须把其已知或未知状态作为人工执行警告展示。授权消息必须同时列明`symbol`、`side`、`shares`、`limit`、`expires_at`、`order_ref`和`risk_gate_timestamp_bj`，并标记`ARMED｜可提交`。
3. Colin在提交前必须回读`AUTH_ID`及精确证券、方向、数量、限价和到期时间。CIO逐字段完全一致时只回复`MATCHED｜SUBMIT BEFORE <time>`；任何差异回复`MISMATCH｜DO NOT SUBMIT`。没有`MATCHED`不得提交。
4. 任一票面字段变化、价格重估、授权过期、旧活动单重新出现或新成交回报改变账户状态，原`AUTH_ID`立即失效，必须重新落盘、重新过门并重新握手。授权令牌不得复用。若变化后的价格与数量仍在同一有效V2质询风险区间内且止损/目标结构未变，可复用该单轮质询artifact；这不豁免新的精确order hash、资金检查或ARMED/MATCHED。
5. Colin回报的实际提交时间必须严格晚于对应的事前risk-gate时间；未提供时保留时序待核，不伪造成交时间等于提交时间；明确早于时登记为`PRE_GATE_EXECUTION_DEVIATION`。成交后运行的risk gate只能标记`POST_TRADE_AUDIT`，不得追溯授权或计入事前门禁覆盖率。

首轮验收：连续下一批5张人工订单逐张核对授权令牌、Colin回读、CIO `MATCHED`、Colin回报的订单时间和risk-gate时间；任一订单缺失互锁即重开流程复盘。

## Phase 1 盘前限价单

### 2026-09-08 00:42 Colin新授权：高于最近收盘限价的触达率豁免

固定买入限价高于最近已完成交易日的收盘价时，不再要求历史60交易日触达率验收，也不强制隔夜折价；这只豁免成交可达性统计，不保证成交，不豁免严格正净期望、单轮风险区间质询、资金风险闸门及ARMED/MATCHED。不得为了取得豁免无经济依据大幅抬价，跳空高于限价则不成交，到期撤余单。以下旧触达率/折价条款仅在不属于本豁免时适用。

### 2026-09-08现行澄清：夜间完成，定时执行

Colin再次明确：夜间决定以当时已知信息定价，当晚完成精确票、资金及持仓冲突核对、历史触达率检查、订单级risk gate与ARMED/MATCHED，再由Colin配置券商端定时限价单。配置自动触发真实委托的定时单也属于执行流程，不能先挂后补风控。CIO、员工和worker仍不得代为设置或提交交易订单。

固定限价与数量在指定时段执行，不要求次日新价重算、不要求CIO再次作完整决定，也不例行重复已通过的风险闸门。未达限价即不成交，到期撤销余单。仅票面改变、账户/相关委托冲突、权限变化、授权过期或原票明确的重大事实失效才撤销原授权；不是用盘前股价涨跌临时替换夜间决定。

下述08:30 worker完成度与09:12至09:18负面保护仍是执行安全条件，不是第二轮估值。不得假设券商定时功能能自动读取本仓库INBOX或动态取消委托；Colin须能在触发前按原票执行禁止触发/撤销要求。功能不支持时明确其限制，不假称已实现无人值守。提交窗口、不可撤单阶段、撤单截止和部分成交处理必须写在当晚票据中，不能留待明早决定。

Phase 1 允许 CIO 在前一晚完成完整研究、决策票和订单级风险闸门后，授权 Colin 于次日开盘集合竞价前手工提交限价单。该授权只适用于 order JSON 明确标记 `preopen_unattended_limit_allowed=true` 的订单；历史上标记为 `false` 的订单仍不得盘前提交或复用。

只有`ACTIVE_BUY`可以进入盘前执行面：交易在最新可执行参考价本身必须仍有正的风险调整期望，且最近不少于60个交易日的开盘至撤单时点历史触达率默认不得低于`60%`。低于门槛的深折价只属于`OPPORTUNISTIC_PULLBACK`观察，不得记录为有效买单、不得进入`armed`、不得计入待部署资金。

默认操作顺序：

1. `09:12-09:18`是负面事件保护窗口，不是已知定时公告窗口；订单不得依赖不存在或未经证实的定时公告。
2. 确认`08:30` disclosure worker与`08:30` news-monitor均已完成，再读取`state/INBOX.md`；若任一worker截至`09:18`仍未完成、`URGENT`不为空或出现订单列明的直接失效事项，当日不提交。
3. 在 `09:15-09:18` 手工提交原证券代码、原数量、原限价的 DAY 限价单；不得改市价、不得抬价、不得扩量。
4. `09:20-09:25` 交易所不接受开盘集合竞价撤单，提交前必须接受该不可撤回窗口。
5. 开盘集合竞价或连续竞价成交后，Colin 回报成交价格和数量；未成交部分按订单指定时间撤销，默认不晚于 `09:50`。

盘前限价单的价格折让用于补偿无法在开盘前完成完整 CIO 推理的逆向选择风险。`risk_gate.py APPROVED` 仍只代表代码化风险约束通过；是否真实或模拟提交仍由 Colin 决定。

## 自动执行层最低验收标准

Phase 2 之前必须实现并单独验收：

- query-only 对账不会提交订单。
- dry-run 生成完整 order payload 但不调用 broker。
- live 模式必须显式启用，默认关闭。
- `order_id > 0` 不等于成交；必须轮询订单状态或消费 fill callback。
- 支持 partial fill、reject、cancel、断线恢复和幂等 client order id。
- 成交后原子更新 fills、positions、account 和 decision audit，并写后验证。
- 任何 execution agent 只能执行 CIO 已批准且 risk-gate APPROVED 的 order；不能生成投资决策。

## 隔离规则

- KAT-Ashare 不得连接、注册、停止或修改 legacy desk 的 worker、看板或计划任务。
- KAT-Ashare scheduler 只能使用当前仓库根目录和 `\KAT-Ashare\`。
- KAT-Ashare dashboard 只能使用端口 `8766`，除非 Colin 明确指定其他端口。
