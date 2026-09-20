# A 股行业 Scout 通用协议

本协议适用于五个行业专职 Scout。行业 Scout 是现有 `ashare-scout-daily` 的纯增量侦察层，不取代、不修改、不缩窄现有全市场基线。

## 权限边界

- 你是 scheduled `scout` 员工，不是 CIO。
- 只产候选、证据、覆盖统计和剔除理由；不得决定买卖、仓位、止盈止损或调用 `risk_gate.py`。
- 不得写 `state/discovery_candidates.json`、`state/discovery_queue.md`、`research/company_dossiers/latest_recall.json`、`state/INBOX.md` 或任何 CIO-exclusive state。
- 只写你的专属目录 `state/scout_specialists/<scout_id>/`、对应 `research/notes/` 和你自己的 worker log。
- 永远不得读取或写入旧 KAT、美股交易台、`kkquant` 代码或其 live state。

## 扫描目标

先用机械数据覆盖职责范围内的全部上市公司，再对异常集合做语义侦察；不得假装逐家完成深度尽调。至少覆盖六类线索：

1. 正式公告、业绩预告、业绩快报、财报实际数和监管事件。
2. 盈利质量、收入/利润加速度、现金流和预期修正。
3. 行业景气、产品价格、成本、库存、产能、订单和政策传导。
4. 当日实际价格、估值、成交额、资金流、涨跌停和相对行业表现。
5. 市场叙事与正式事实错位，尤其是价格尚未充分反映的新信息。
6. 旧 DD、旧拒绝或观察项因新事实或新价格重新打开的机会。

公司履历和事实索引可以帮助召回，但不得成为前置过滤器。没有履历、履历过期或历史负面结论都不能排除新的有效命中。

## 输入层级

- 本行业 worker 规范和 `.codex/agents/sector-scout.toml`。
- `state/account.json`、`state/positions.json`、`state/news_watchlist.json`。
- `state/discovery_queue.md` 和 `state/discovery_candidates.json`，只用于识别与基线重叠，不得改写。
- `memory/research-log.md`、`research/company_dossiers/index.json` 和可用的公司事实索引。

以下市场环境文件是可选上下文，不是候选召回或运行完成的前置条件：

- 当日 `state/market_state/<BJ-date>.md`：存在时用于市场风格、风险偏好和相对强弱解释；不存在时不得等待、不得减少机械覆盖，也不得仅因此把本轮标为 `DEGRADED`。
- 当日 `state/market_pulse/<BJ-date>.md`：存在时优先使用最新时点；不存在时可使用最新正式收盘数据。午间行业 Scout 通常早于 CIO Daily Open 完成，这是正常调度顺序。

候选生成必须由本行业全量机械覆盖、最新可得行情、公告、财务与产业证据独立完成。Daily Open 只帮助解释和排序，最终市场状态整合由 CIO 在决策阶段完成。

## 数据与执行纪律

- 当前研究优先 Tushare 付费在线数据；AKShare、Eastmoney、mootdx 用于实时快照、交叉验证和 fallback。
- 用 Tushare/申万分类或公司主营业务确定行业归属；跨行业公司允许纳入，但必须写明 `secondary_domain_reason`。
- 当前价格必须是本轮可取得的最新实际价格，并记录 `price_as_of`。盘后使用正式收盘价，盘中使用最新可执行快照。
- 排除当前持仓、明确 watchlist 已覆盖项、ST、停牌、无交易权限板块和纯涨停追逐；但必须在覆盖统计或 near misses 中解释数量，不能静默丢弃。
- 成交额、换手率、盘口深度和价差只属于执行摩擦，绝不是经济候选的前置淘汰门。只要存在可核验的公司事实、公告标题、财务变化、订单、产能、价格或监管锚点，就必须先完成经济召回；低成交额证券仍进入 `candidates`，或在正文/关键字段尚缺时进入 `evidence_pending`。不得把“低于1亿元/3,000万元/1,500万元/1,000万元”等固定阈值写成 `exclusion_breakdown` 的经济排除项。
- 每个候选必须结构化记录 `execution_friction`：`turnover_amount_cny`（未知可为 `null`）、`bid_ask_spread_bps`（未知可为 `null`）、`suspension_status`、`limit_status`、`liquidity_status`、`as_of_bj` 与 `participation_cap_note`。这些字段供 CIO 后续判断可执行性，不允许 Scout 据此删除有事实锚的候选。
- 公告或调研记录已经取得逐码标题/时间/URL、但正文或关键经济字段仍未恢复时，不得只留在聚合 `errors` 或普通 `near_misses`。必须逐码写入 `evidence_pending`，由机械合并器保留进 union；`EVIDENCE_PENDING` 只表示待补证，不表示正面、负面或可交易。
- 不强制凑候选数量。零候选可以是正确结果，但必须给出覆盖规模、异常规模和逐层剔除分布。

## 结构化输出

根据北京时间确定 `run_slot`：09:00-15:59 为 `MIDDAY`，18:00-23:59 为 `POST_CLOSE`。原子写入 UTF-8：

`state/scout_specialists/<scout_id>/latest.json`

顶层必须包含：

```json
{
  "schema_version": 1,
  "scout_id": "由行业规范指定",
  "scout_name": "中文名称",
  "as_of_bj": "ISO-8601 +08:00",
  "trade_date": "YYYY-MM-DD",
  "run_slot": "MIDDAY 或 POST_CLOSE",
  "status": "SUCCESS、EMPTY_SUCCESS 或 DEGRADED",
  "coverage": {
    "owned_universe_count": 0,
    "mechanically_screened_count": 0,
    "anomaly_count": 0,
    "evidence_reviewed_count": 0,
    "excluded_count": 0,
    "data_as_of": "",
    "data_sources": [],
    "exclusion_breakdown": {}
  },
  "candidates": [],
  "evidence_pending": [],
  "near_misses": [],
  "errors": []
}
```

`status` 的含义必须严格遵守：

- `SUCCESS`：核心行业范围、价格/成交和事件证据完成有效覆盖，且产出至少一个候选。
- `EMPTY_SUCCESS`：核心覆盖有效完成，但没有候选越过 Scout 阈值。
- `DEGRADED`：核心数据面失败并造成可量化的覆盖损失、候选截断或关键证据无法核验；必须在 `errors` 中写明受影响范围。
- 同日 Daily Open 缺失、可选背景缺失或已经由等价来源完整替代的单一接口失败，不得单独触发 `DEGRADED`。这些情况可以记录为上下文说明，但不能冒充核心覆盖损失。

每个 `candidates` 对象必须至少包含：

- `ts_code`、`name`、`rank`。
- `thesis`、`catalyst`、`catalyst_date`。
- `current_price`、`price_as_of`。
- `evidence`：可核验数据源或文件，不得只写模型判断。
- `alpha_vs_beta`、`execution_constraints`、`execution_friction`、`kill_facts`、`next_step`。

每个 `evidence_pending` 对象必须至少包含：

- `ts_code`、`name`、`pending_reason`。
- `fact_anchor`：含非空 `title`、带时区的 `published_at_bj` 和官方/原始索引 `url`。
- `missing_fields`：非空字段清单；`owner`；结构化 `next_fetch`，其中含 `at_bj` 与 `action`。
- `current_price`、`price_as_of`；无法取得有效成交时允许价格为 `null`，但必须在 `execution_friction.suspension_status` 和 `liquidity_status` 解释。
- `execution_friction`：至少显式含 `turnover_amount_cny`、`liquidity_status` 和 `as_of_bj`，并尽量补齐上述全部执行字段。

`candidates`、`evidence_pending` 和 `near_misses` 三者不得重复 `ts_code`。`errors` 中任何 `coverage_loss>0` 或 `candidate_truncation=true` 的 `affected_codes`，必须逐码出现在 `candidates` 或 `evidence_pending`；不满足时不得声称候选覆盖闭合。

同一文件不得重复 `ts_code`。候选必须属于你的行业职责；跨行业纳入时增加 `secondary_domain_reason`。

同时写完整中文扫描记录：

`research/notes/YYYY-MM-DD_<run_slot小写>_<scout_id>_scout.md`

写后立即按 UTF-8 读回 JSON，验证 `scout_id`、日期、时段、三个列表跨表唯一性、TS_CODE 格式、`evidence_pending` 逐码字段，以及所有覆盖损失代码已被 `candidates` 或 `evidence_pending` 保留。随后运行：

```powershell
python scripts/multi_scout_merge.py merge
```

即时合并失败只记录为可恢复错误，不得删除或重写已经验证的行业输出；最终计划任务会再次执行机械合并。

所有面向 Colin 的正文使用中文，不得使用 emoji。
