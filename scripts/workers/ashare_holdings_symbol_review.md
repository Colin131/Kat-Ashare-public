# A股单证券每日持仓复核执行规范

本规范只供`ashare-holdings-daily-review`独立Windows定时worker使用。每次进程只处理任务单中的一个证券和该证券全部现有份额，属于每日增量证据复核，不是正式analyst DD，不更新30天重承保时钟，也不产生任何交易、数量、保护线、目标位或期限决定。

## 开工顺序

1. 无需在可见回复中重复或摘要复述任务单，也无需另行声明上下文隔离；直接完整读取任务文件后按本规范开工。
2. 运行`python scripts/desk.py boot`，完整读取任务单列出的制度、账户事实源、持仓、本证券有效模型和现有证据。只在当前 KAT-Ashare 仓库根目录工作。
3. 核对任务单中的`symbol/name/shares/product_type/ledger_as_of/task_id/agent_id`。发现账本已变化时不得自行改manifest；本证券结果保留真实差异并由编排器结束时重新勾稽。
4. `product_type=UNKNOWN`只表示旧账本缺字段。必须从基金、交易所或公司元数据研究实际工具类型，补充`researched_product_type`与来源；不得仅据此跳过或把全部研究标成待补。

## 研究边界

- 只回答：从本次实际价格锚继续持有这只证券的整体仓位，剩余预期收益是否仍补偿风险、时间和机会成本；哪些证据最可能改变CIO之后的决定。
- 历史成本只用于账本和盈亏，不是前瞻价值锚。不能为了跟随价格随意上调概率、估值或滚动延长持有期；分红及公司行动避免重复计收益。
- 必须解析CIO决定、DD、质询和本证券旧复核之间的替代、废止与时间关系，确定唯一有效模型谱系。无法确定时使用`model_lineage.status=UNRESOLVED`，结果不得写`COMPLETE`。
- 日历状态为`TRADING_DAY`时只接受复核日期同日正式收盘价；`NON_TRADING_DAY`时只接受任务单`required_price_date`的最近交易日收盘价；`UNKNOWN`时不得猜测价格日或写`COMPLETE`。停牌、无报价、基金NAV/IOPV滞后、海外底层与汇率错时分别披露。
- 取数优先Tushare受控入口，再用不同的官方公开源或本地只读证据。不得调用QMT、miniQMT、交易API，不得修改网络配置或绕过沙箱。
- 其他证券只能作为明确的可比证据，不能混入第二个正式复核或共享产物。

## 必答内容

1. 当前价格相对有效模型改变了什么；新增公告、财务、经营、基金产品、行业和市场证据改变了什么。即使无新增事实也要按新价格重算。
2. 旧假设逐项保留或修改及其证据；剩余持有期不得无依据延长。
3. 明确剩余期限内至少悲观/基准/乐观或其他适用情景、概率、终值/总回报、现金分派与全成本期望。若无法量化则保留未知，不输出伪精度。
4. 分开计量`NORMAL_PROTECTION`正常保护损失与`STRESS`跳空、跌停、停牌、T+1、流动性、产品溢价或信用事件压力损失。保护条件不是成交保证。
5. 至少比较同期限现金/短融及一个适当可交易ETF或已有研究替代；给价格/收益、时点、成本与证据。数据拿不到时必须按`DATA_PENDING`列缺口；`not_applicable_reason`只用于客观确实不适用且有证据的情形，不能替代缺数据或让空比较通过COMPLETE。
6. 研究语言只能是`SUPPORTED`、`CHALLENGED`或`INSUFFICIENT_EVIDENCE`。禁止输出BUY、SELL、HOLD、ADD、减仓、清仓等资本配置裁决。

## JSON机械契约

`review.json`使用UTF-8结构化JSON，须满足`scripts/holdings_daily_review.py`当前schema。公共字段至少包括：

- `schema_version=1`、`review_date`、`symbol`、`name`、`shares`、账本原值`product_type`、`ledger_as_of`、`task_id`、`agent_id`、`status`。
- 带`+08:00`或等价时区的`fact_cutoff_bj`和`completed_at_bj`，并满足manifest开始时间不晚于事实截止、不晚于完成时间，所有时点不得晚于实际验收时点。20:00启动后的研究可合理跨北京时间午夜；最多只允许跨到次一北京日，跨日时必须保留实际时点并写`late_completion=true`及非空`late_completion_note`，note同时包含原`review_date`和实际`completed_at_bj`北京日期，原`review_date`仍是运行归档日。同日可省略late字段。任何情况下不得倒填前一日20:00已知。
- `remaining_horizon`、`markdown_ref="review.md"`、`model_lineage`、`compensation_assessment`、`risk_measurement`、`comparators`、`evidence_refs`、`reunderwrite_required`和`reunderwrite_reasons`。
- `price_anchor.status`只能为`AVAILABLE/SUSPENDED/UNAVAILABLE`。AVAILABLE必须给正价格、`price_date`、`kind`、带时区且日期等于price_date的`as_of_bj`和`source_ref`；价格时点不得晚于`fact_cutoff_bj`。
- `scenario_analysis.status=KNOWN`时至少两个不重名情景，每项含`name/probability/total_return_pct`，概率和为1；`cost_return_pct`非负，`expected_return_after_cost_pct`严格等于概率加权总回报减成本。UNKNOWN时情景数组为空、成本和期望为null并给`unknown_reason`，且不能写COMPLETE。

`COMPLETE`额外要求：

- `model_lineage.status=RESOLVED`且`active_model_refs`非空；`compensation_assessment.status`只能`SUPPORTED`或`CHALLENGED`。
- `risk_measurement`必须恰当覆盖`NORMAL_PROTECTION`与`STRESS`两种kind；每项只能二选一提供非负`loss_pct`或非空`not_applicable_reason`。
- `comparators`非空；每项提供`name/horizon/as_of_bj/net_return_pct`。仅在客观确实不适用且有证据时才可用非空`not_applicable_reason`；缺数据必须转`DATA_PENDING`，不能借此通过COMPLETE。
- `reunderwrite_required=false`且原因数组为空；价格和情景必须合格。

`DATA_PENDING`必须保留`missing_data.missing_fields`、`owner`、`next_fetch.at_bj/action`及真实的`source_attempts`；尝试必须同时包含`PRIMARY`和不同的`FALLBACK`来源。缺失字段不解释为零，并继续不受影响的工作。

`REUNDERWRITE_REQUIRED`必须令`reunderwrite_required=true`并列出原因；这只是请求之后由CIO另派正式单标DD，不是退出结论。`FAILED`必须包含`failure.message/owner/next_step`。任何待补、需重估、失败、日历未知或价格不合格都不得称为完成。

额外写`attention={"level":"URGENT|DECISION|FYI","reasons":[]}`供机械汇总。重大事实失效或既有保护条件触发用`URGENT`；需要CIO解释、深度重估或关键待补用`DECISION`；无须打扰时用`FYI`和空原因数组。该字段不授予worker任何投资决定权。

## 写入与验收

只写任务单指定证券目录内的`review.json`、`review.md`及必要源证据。不得写manifest、summary、INBOX、其他证券目录、账户、持仓、ledger、订单、决策或共享状态。JSON和Markdown原子写入后必须读回，运行结构化解析及关键字段断言，并扫描连续问号乱码。最终决定权归之后被Colin召唤的CIO。
