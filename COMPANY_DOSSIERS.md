# 公司履历系统（Company Dossiers）

## 目的与边界

公司系统由“全市场机械事实索引”和“人工研究履历目录”组成，是机会召回补充层，不是行情仓库、排他性选股器、订单系统或投资决策代理。事实索引不使用模型，不逐家公司推理；研究履历只保留人工/CIO研究字段。两层都不得修改 dashboard，不生成买卖方向、数量、价格限制或订单。

严禁在本仓库持久化 K 线、OHLCV、逐笔、分钟线、日线序列或其变体。无 `--symbols-file` 的全市场事实索引以 Tushare `stock_basic(list_status=L)` 当前上市集合为目标；`state/universe/ashare_universe.csv` 只补充 SW1、旧名称和旧身份字段，不决定当前上市集合，也不得由事实索引修改。事实索引只允许按一个交易日批量获取并保存每家公司最多一个 `daily_basic` 单点，用于记录 `close`、PE/PB/PS、股息率、换手与市值等当日估值事实；人工 dossier 的 `price_anchor` 仍只由人工/CIO确认。任何层都不得累积或变相保存价格历史序列。

## 四层架构

1. 全市场公司事实索引：`research/company_fact_index/index.jsonl`。`scripts/company_fact_index.py` 无显式 symbols 时逐行覆盖 Tushare 当前 listed 集合；显式 benchmark 时严格覆盖 manifest 子集，并允许其中存在本地旧目标。它批量读取 Tushare 身份、公司注册信息、最新财务快照、单日 `daily_basic` 估值快照和 `forecast_vip`、`express_vip`、`dividend` 事件，不读取研究结论，也不写人工履历。
2. 研究身份与覆盖目录：`research/company_dossiers/index.jsonl`。每行严格对应 universe 的一个证券，记录正式研究引用统计、持仓/watchlist 标记、覆盖状态和可选 current 路径。该层是机械派生物，不保存估值结论。
3. 当前人工结构化履历：`research/company_dossiers/current/<TS_CODE>.json`。只为持仓、watchlist、顶层正式研究对象及已经存在的人工履历建卡。历史模型实验写入的六个员工扩展字段只作为实验快照保留，不再由生产流程更新，也不作为事实索引源。
4. 证据原文层：`research/notes` 顶层正式 Markdown 与其中引用的公告、财报和决策审计文件。原文保留完整论证，current 只做可追溯快照和引用，不从长文本抽取或臆测估值、催化剂、失效条件和交易结论。

## 公司事实索引 schema

每行必须明确分层：

- `facts`：原始结构化事实，包括身份、最新财务四表/指标快照、单点估值快照和最近结构化事件；
- `derived_flags`：只允许带规则、适用行业、观测值和源字段的描述性机械标签；每条固定声明不是投资判断、不是首次召回触发，不得写商业模式、竞争力、合理估值或推荐；
- `change_flags`：新条目或事实分区哈希变化，不把“发生变化”解释为利好或利空；
- `freshness`：各事实分区的参考日期、状态和年龄；
- `provenance`：Tushare 端点、抓取批次和本地 universe 来源，不含 token；
- `research_state`：固定声明 `facts_only=true`、`llm_used=false`、`dd_complete=false`、`investment_judgment=false`、`order_instruction=false`。

完整机器约束见 `research/company_fact_index/schema.json`。索引和缓存不得出现 K 线、OHLCV、逐笔、分钟或日线序列。`daily_basic.close` 只允许作为同一证券的一个带 `trade_date` 单点估值锚，不得累积成历史序列。

KAT 当前兼容代码将北交所新代码表示为 `920xxx.SH`，而 Tushare 使用 `920xxx.BJ`。事实索引只在 `stock_basic` 同时证明 `exchange=BSE`、`market=北交所` 时建立 `TUSHARE_BSE_920_BJ_TO_KAT_COMPAT_SH_V1` 查询别名；索引主键继续写 KAT canonical `920xxx.SH`，`facts.identity` 与 `provenance.provider_symbol` 明确保存 `provider_ts_code=920xxx.BJ`、`provider_exchange=BSE`。缓存保留 provider 原始代码，聚合时统一反向映射，不修改 canonical universe。

## 批量、增量与失败语义

- `stock_basic(list_status=L)` 先以独立全市场批次发现 provider universe，再决定目标：无显式 symbols 时目标就是该集合；显式 benchmark 时目标严格等于 manifest 规范化后的代码。身份继续按 `stock_company` 交易所批次获取，禁止逐股调用。
- 财务按报告期调用 `income_vip`、`balancesheet_vip`、`cashflow_vip`、`fina_indicator_vip` 后本地筛选；预告和快报同样按报告期批取。
- 分红接口按 `ann_date` 增量扫描；历史日期命中缓存后不重取，当日批次允许刷新。
- `--cache-policy incremental` 只重取身份底表、最近两个报告期和当日事件；历史报告期/公告日复用成功缓存。`refresh` 用于固定 benchmark，`prefer` 用于完全复现已有缓存，`only` 禁止网络。
- 每个端点缓存、索引和 run metadata 都以同目录临时文件加 `os.replace` 原子写入，并在返回前按 UTF-8 读回解析。
- 单端点失败时使用该查询上次成功缓存并在 `last_run.json` 记录错误；若所有 API 调用都失败且无可用缓存，已有 `index.jsonl` 保持字节不变，只更新失败 run metadata。
- `last_run.json` 记录 provider/local universe 对账：`provider_only_not_local_universe` 必须进入无 symbols 索引，`local_only_not_provider_listed` 不进入当前 listed 索引；两边都记录代码列表和数量。显式 benchmark 可继续包含 local-only 历史目标。
- 首次建库的 `NEW_INDEX_ENTRY`、每日估值点变化和静态异常标签本身不进入召回。`triggers` 只输出首次建库之后的结构化事件变化，或相对上次成功索引新出现的机械异常标签，避免把全市场初始化或每日价格变化灌入 Scout 候选。
- 资产负债率和经营现金流符号不作为银行、保险、证券、非银金融或多元金融公司的通用标签；这类行业的报表结构必须由专用规则处理，不能套用一般工商企业阈值。

## 机会召回与现有 scout 的关系

公司履历召回只能补充现有全市场发现，不能取代、前置过滤或缩窄它。交易研究入口的候选集合始终是：

`existing broad-market discovery UNION dossier due/reopen triggers UNION company fact change triggers`

禁止改成取交集。没有 dossier 的证券仍必须完整保留 broad-market scout 对它的命中。stale dossier 只触发刷新，不构成排除；事实索引缺失、过期、交易日判断失败、刷新失败或 triggers 失败也只能让事实增量变为空集；历史 `REJECT`、`NO_TRADE`、`WATCH_ONLY` 或其他负面研究终态只描述旧时点，不得阻断新的 broad-market 命中、dossier 重开或事实变化触发。

`ashare-scout-daily` 是 Scout 0 和唯一 broad-market baseline writer。它必须先独立原子写入并读回 `state/discovery_candidates.json`，再调用 `scripts/company_scout_integration.py`。公司履历与事实变化仍是可失败纯增量层；新增五个行业 Scout 也各写独立文件，并由 `scripts/multi_scout_merge.py` 与基线取并集。任何可选面失败都不能删减、重写或阻止已经验证的 broad baseline。若需要检查漏检，可另提供独立 expected 候选集；未提供时必须明确记录“没有独立漏检基准”，不得把空漏检清单表述为已证明零漏检。

事实增量上线验证从 2026-08-12 开始，以 Tushare `trade_cal` 给出的前 10 个实际交易日为唯一日历。独立状态写入 `state/company_fact_index_scout_rollout.json`，独立逐日记录写入 `research/company_fact_index/scout_parallel_validation.jsonl`。每个交易日只有一行，11:31 与 18:30 分别写入该行的两个 `observations`，因此同日不会重复计数。每个 observation 分开记录 broad、dossier due、fact triggers、`scout_only`、`fact_only`、`common` 和 `final_union`；第 10 日后默认继续使用纯并集，任何策略改变仍需另行评审。

时段规则由代码机械判断，不交给 worker 自由推断：

- 09:00-15:59 BJ，包括 11:31：不调用事实索引刷新，不读取旧 triggers，事实增量固定为空；
- 18:00-23:59 BJ，包括 18:30：仅在 Tushare 证明当天开市时运行 `refresh --cache-policy incremental`，成功写入索引后再生成同日 triggers；
- 其他时段、非交易日、Tushare 日历失败、刷新失败或 triggers 失败：事实增量为空，不复用更早日期文件；
- 初始化 `NEW_INDEX_ENTRY`、单纯 `VALUATION_SNAPSHOT_CHANGED` 和索引里已有的静态 `derived_flags` 不触发召回；仅 `STRUCTURED_EVENTS_CHANGED` 或新出现的 `DERIVED_FLAG_ADDED` 进入事实 triggers。

## 字段所有权

`scripts/company_dossier.py build-index` 拥有并可重复刷新以下机械字段：

- `schema_version`、`ts_code`、`identity`；
- `coverage` 中的活动标记、机械覆盖状态和“研究触发不是订单”声明；
- `research_snapshot` 的研究文件数、最新引用和日期；
- `refs.auto`；
- `audit.builder`、`audit.source_fingerprint` 和系统字段所有权声明。

以下字段由人工/CIO拥有：`valuation_snapshot`、`catalysts`、`invalidation`、`review_schedule`、`refs.manual`，以及未被 schema 保留给系统的扩展字段。首次建卡时，builder 可从结构化 positions/watchlist 字段机械播种这些字段；一旦字段存在，后续 build 不覆盖、清空或重写。禁止从 Markdown 长文本自动填充估值。

## 更新频率

- universe 身份变化、positions/watchlist 变化、顶层正式研究新增或改名后运行 `build-index`；正常至少每日研究批次结束后运行一次。
- current 的估值、催化剂、失效条件和复核计划由相应研究/CIO流程在事实变化时更新，不由定时行情抓取覆盖。
- `due` 可每日运行，只产生到期研究触发清单，不写订单、不改变 coverage、不执行交易。
- `recall` 在交易日研究入口运行，分开读取 broad-market、dossier due/reopen 和可选 fact triggers，并输出兼容字段 `broad_only`、`dossier_only`、`candidate_union`，以及三路审计字段 `scout_only`、`fact_only`、`common`、`final_union`。
- 每次写入必须使用 UTF-8、同目录临时文件加原子替换，并在返回成功前读回解析验证。相同输入重复运行应保持字节稳定。

## 覆盖状态与触发分离

机械覆盖状态按优先级为 `POSITION`、`WATCHLIST`、`RESEARCHED`、`UNCOVERED`。它只描述为什么该证券有履历，不表达看多、看空或可交易性。

`review_schedule.research_trigger=true` 或 `due` 命中只表示需要补充或复核证据。任何 research trigger 都不是订单、不是交易许可、不是仓位建议，也不得绕过 decision ticket、`risk_gate.py` 和执行授权。

## 标准命令

事实索引仍可手动benchmark；生产 worker 只通过时段受控的 `company_scout_integration.py` 调用：

```powershell
python scripts/company_fact_index.py refresh --as-of 2026-08-11 --cache-policy incremental
python scripts/company_fact_index.py validate
python scripts/company_fact_index.py triggers --as-of 2026-08-11
python scripts/company_scout_integration.py run --broad-market state/discovery_candidates.json
python scripts/company_scout_integration.py validate
python scripts/company_dossier.py build-index
python scripts/company_dossier.py lookup 600150.SH
python scripts/company_dossier.py due --as-of 2026-08-11
python scripts/company_dossier.py recall --trade-date 2026-08-11 --broad-market path/to/scout_candidates.json --expected path/to/independent_expected.json
python scripts/company_dossier.py validate
```

920 映射和目标集合口径变更后的第一次全量重建应显式刷新批量缓存：

```powershell
python scripts/company_fact_index.py refresh --as-of 2026-08-11 --cache-policy refresh
python scripts/company_fact_index.py validate
```

后续补洞使用同一命令入口改为 `--cache-policy incremental`；它会刷新当前 listed 身份、最近报告期和当日事件，并复用其余成功缓存。新上市公司由新的 `stock_basic(list_status=L)` 集合自动纳入，退市或不再 listed 的本地旧代码自动从无 symbols 当前索引移出，但仍保留在未修改的本地 universe 供兼容流程使用。

## 固定100家公司 benchmark

固定 manifest 仍为 `state/company_dossier_benchmarks/benchmark_100_manifest.json`，必须保持100个唯一 TS_CODE 及原17/43/40分层。运行：

```powershell
python scripts/benchmarks/run_company_fact_index_100.py --as-of 2026-08-11 --cache-policy refresh
```

历史入口 `scripts/benchmarks/run_company_dossier_100.ps1` 保持HEAD原样，不由事实索引实验复用或改写。无模型事实索引只使用新增的 `run_company_fact_index_100.py`。结果保存在本地 `state/company_fact_index_benchmarks/<run-id>/`：`index.jsonl`、`last_run.json`、`metrics.json` 和共享端点缓存。metrics 分别记录描述性标签公司数、事实变化公司数和真正的 `recall_triggered_companies`；不得把静态derived标签或任意事实变化统称为触发。

原 `company-dossier-updater` 的 2026-08-11 模型实验及其六个扩展字段作为历史 benchmark 证据保留，但已退出生产更新路径，未加入 scheduler。事实索引不得读取这些字段作为数据源，也不得把其 `SCREENED` 等文字转换为 `DD_COMPLETE` 或投资判断。
