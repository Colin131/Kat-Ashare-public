# KAT-Ashare risk_gate SPEC

`scripts/risk_gate.py` is the hard pre-order gate for KAT-Ashare. It is a local validator only; it does not connect to QMT, Alpaca, or any broker.

## Command

```powershell
python scripts/risk_gate.py --order <order.json>
python scripts/risk_gate.py --order <order.json> --state-dir <repository-root>\state
```

The default state directory is `state/` under the current KAT-Ashare checkout.

## Order Schema

Required fields:

| field | type | notes |
| --- | --- | --- |
| `venue` | string | `qmt` for A-share Phase 1 orders; other venues are legacy-compatible but out of default scope |
| `symbol` | string | A-share code such as `600519.SH` or `000001.SZ` |
| `side` | string | `BUY` or `SELL` |
| `shares` | number | A-share orders must be integer board lots: multiples of 100 |
| `estimated_fill_price` | number | expected CNY fill price |
| `fill_currency` | string | `CNY` for A-shares |
| `thesis_ref` | string | decision ticket path for new BUY exposure |

Required for risk-bearing BUY:

| field | type | notes |
| --- | --- | --- |
| `stop_price` | number | price stop or mechanical invalidation proxy |
| `max_loss_cny` | number | optional override; if absent gate uses fill-stop loss |

## Check 0：单轮质询风险区间合同

自`2026-08-29 00:00 BJ`起，所有非终态`venue=qmt`的`BUY`票（包括对现有持仓的ADD，其订单方向仍编码为`BUY`）必须先通过质询合同，随后才会进入原有风险检查。自`2026-09-14 00:00 BJ`起的新票必须使用V2风险区间合同；更早的活动票可继续使用V1精确合同作兼容，终态/历史reconciliation仍不追溯重验。缺少可验证发行时点的活动票不能自称legacy，按V2 fail closed。既有`ledger/risk_gate_audit.csv`不会被回写，历史APPROVED事实不会被伪造或删除。

新票用`metadata.inquiry_risk_envelope_ref`引用当前单标质询；迁移期仍读取`metadata.current_exact_ticket_inquiry_ref`和top-level `inquiry_ref`。多个字段同时存在时必须指向同一文件，否则fail closed。引用必须是仓库内相对路径，不能越出repository root。

V2质询Markdown必须恰好包含一次以下固定区块。它覆盖方向、审阅价格区间、该方向上的更有利价格、最大数量以及不可变的止损/目标结构，不再绑定某一分钱价格或某一个order文件名：

```text
<!-- KAT-ASHARE-INQUIRY-RISK-ENVELOPE-V2:BEGIN -->
{
  "schema": "kat-ashare.inquiry-risk-envelope/v2",
  "role": "inquiry-team",
  "symbol": "600323.SH",
  "side": "BUY",
  "price_range": {"min": 29.90, "max": 30.10, "more_favorable_allowed": true},
  "max_shares": 600,
  "stop_plan": {"type": "fixed_price", "price": 27.40},
  "target_plan": {
    "type": "fixed_price_ladder",
    "prices": [33.00, 38.00],
    "allocation_rule": "positive_partition_total_order_shares"
  },
  "fact_as_of": "2026-09-11 15:00 BJ formal close"
}
<!-- KAT-ASHARE-INQUIRY-RISK-ENVELOPE-V2:END -->
```

V2逐字段规则：

- `symbol`和`side`必须与订单一致；方向改变拒绝。当前Check 0只要求新增风险`BUY/ADD`质询，但携带V2引用后改成其他方向也会因方向不符被拒绝。
- `order.metadata.limit_price`必须等于`order.estimated_fill_price`。BUY价格在`[min,max]`内，或低于`min`而对买方更有利时可复用同一轮质询；高于`max`拒绝。
- `order.shares`必须为正整数且不超过`max_shares`；缩量无需重新质询，超量拒绝。
- `stop_plan`固定为同一`fixed_price`；`target_plan`固定目标价阶梯，订单每个目标必须保持相同顺序和价格、每腿数量为正且合计等于订单数量。改变止损、目标价格、删增目标腿或数量无法闭合均属于风险结构变化并拒绝。
- `fact_as_of`必须逐字匹配订单事实时点。V2顶层和嵌套对象拒绝额外字段，以免同一合同出现互相冲突的解释。

以下V1合同仅用于2026-09-14前已发行活动票的兼容复核；新票不能用V1绕过V2：

质询Markdown必须恰好包含一次以下固定区块。BEGIN/END之间是单一JSON对象，不再增加Markdown代码围栏：

```text
<!-- KAT-ASHARE-EXACT-TICKET-INQUIRY-CONTRACT-V1:BEGIN -->
{
  "schema": "kat-ashare.exact-ticket-inquiry/v1",
  "role": "inquiry-team",
  "symbol": "600323.SH",
  "side": "BUY",
  "shares": 600,
  "limit_price": 30.10,
  "stop_price": 27.40,
  "targets": [
    {"price": 33.00, "shares": 300},
    {"price": 38.00, "shares": 300}
  ],
  "order_ref": "journal/orders/2026-08-29_example_buy.json",
  "fact_as_of": "2026-08-28 15:00 BJ formal close"
}
<!-- KAT-ASHARE-EXACT-TICKET-INQUIRY-CONTRACT-V1:END -->
```

逐字段规则：

- `schema`必须精确为`kat-ashare.exact-ticket-inquiry/v1`，`role`必须精确为`inquiry-team`。
- `symbol`、`side`、`shares`、`stop_price`必须与当前order JSON一致。
- `limit_price`必须同时与`order.estimated_fill_price`及`order.metadata.limit_price`数值一致；订单自身两者冲突也会失败。
- `targets`必须按顺序、按完整长度覆盖order声明的每一组目标价格和目标数量。当前兼容`first_target_*`至任意`*_target_price/*_target_shares`成对字段；新schema可用`metadata.targets`显式数组。缺价、缺数量、顺序或数量不一致均失败。
- `order_ref`必须等于当前实际订单文件的仓库相对路径，并统一使用`/`。因此旧票合同即使其他经济字段碰巧相同，也不能复用。
- `fact_as_of`必须逐字等于`metadata.inquiry_fact_as_of_bj`；若订单未提供该新字段，则逐字等于`metadata.reference_quote_time_bj`。
- 合同缺文件、缺字段、损坏JSON、重复/缺少sentinel、错误角色或任一字段不匹配均以Check 0、exit 1阻断，并在输出中报告第一项错误。Check 0通过只表示质询覆盖了当前风险区间，不代表CIO投资决定、其余资金风险检查或Colin提交选择已经通过。

Optional fields:

| field | type | notes |
| --- | --- | --- |
| `fx_usdcny` | number | only for non-CNY compatibility paths |
| `tag` | string | audit label |
| `status` | string | order lifecycle status; missing or unrecognized status is treated as a new/active ticket for the A-share close-order overlap gate |
| `metadata` | object | audit data; active QMT A-share `SELL/COVER` tickets may carry the separate cloud-warning and ordinary-order structures below |

### Active A-share SELL/COVER: hard conflicts and cloud warnings

`metadata.broker_condition_reconciliation` is optional and warning-only. If an
order supplies cloud-condition facts, the gate preserves and prints the object
as supplied in a `WARNING_ONLY` message. Missing, unknown, active,
pending-cancel, pending-amend, or unconfirmed broker cloud conditions do not
fail the gate and do not block order creation, risk approval, `ARMED`,
`MATCHED`, publication, or goal completion. Colin does not need to reply about
cloud conditions in real time. Unknown cloud state must not be represented as
zero, canceled, or mutually exclusive; duplicate-sell and broker-freeze risk
remains an explicit manual-execution warning.

Ordinary broker orders and unprocessed fills are a separate hard-conflict
surface. New tickets should use
`metadata.ordinary_order_reconciliation`; migration tickets may retain the
legacy `ordinary_open_sell_orders` field inside
`metadata.broker_condition_reconciliation`, which the gate still reads.

Supported independent fields:

| field | type | notes |
| --- | --- | --- |
| `confirmation_status` or `status` | string | explicit `PENDING`, `UNKNOWN`, `UNCONFIRMED`, or `UNRESOLVED` ordinary-order state fails closed |
| `ordinary_open_sell_orders` | non-negative integer or array | any known non-zero ordinary open sell order count fails closed |
| `ordinary_open_sell_shares` | non-negative integer | any known non-zero ordinary open sell shares fail closed |
| `unprocessed_fill_reports` | non-negative integer or array | any known non-zero unprocessed fill count fails closed |

The gate also accepts the compatibility aliases
`ordinary_open_sell_order_count`, `ordinary_possible_sell_shares`,
`pending_fill_reports`, `unbooked_fills`, and `unsettled_fills`. An explicitly
present null, malformed, or unresolved ordinary-order/fill value fails closed.
An absent ordinary field is not silently rewritten to zero; it simply means no
specific ordinary conflict was supplied to this local validator.

Regardless of cloud state, the current ticket quantity itself must not exceed
the canonical matching position or the effective current sellable quantity.
Known ordinary-order conflicts, unprocessed fills, invalid quantities, current
position insufficiency, T+1/current-sellable insufficiency, and explicit
suspension or withdrawal remain hard blocks.

The overlap gate is intentionally not retroactive. Tickets with terminal
statuses such as `FILLED*`, `WITHDRAWN*`, `SUPERSEDED*`, `CANCELED*`,
`CANCELLED*`, `EXPIRED*`, `REJECTED*`, `CLOSED*`, or `COMPLETED*`, and
explicit historical/post-trade reconciliation statuses or artifacts whose
top-level `schema` is a reconciliation schema, skip this check. This preserves
already-filled orders and historical broker reconciliations.

## Checks

0. Post-rollout live QMT BUY/ADD inquiry risk-envelope contract.
1. Schema and numeric validity.
2. Venue and currency compatibility.
3. A-share board-lot check for `venue=qmt`.
4. Stop / worst-case loss exists for BUY orders that add exposure.
5. Account hard floor, maximum MDD reference floor, CPPI, and any explicitly configured optional gross cap from `state/account.json`.
6. Existing `state/positions.json` plus proposed order against any `portfolio_caps`.
7. `thesis_ref` exists for new exposure.
8. Active QMT A-share `SELL/COVER` ticket quantity, canonical position/current sellable quantity, ordinary open-order and unprocessed-fill hard conflicts; cloud conditions are warning-only and printed as supplied.
9. Audit row written to `ledger/risk_gate_audit.csv`.

`APPROVED` means the order passed the coded risk constraints. It is not a CIO investment decision and not broker execution authorization by itself.

## Leverage policy

Colin 2026-07-06 canceled the Phase 1 no-leverage hard rule. Colin 2026-07-16 confirmed the fixed account-level gross cap has been removed. `risk_gate.py` no longer has a hidden 1x gross cap or a default 40% gross cap. Opening gross is constrained by:

- CPPI cushion logic.
- `state/account.json.phase1_gross_cap` only when explicitly set to a numeric value. Missing or `null` means no fixed account-level gross cap.
- Hard floor and 50% maximum MDD reference floor.
- Per-trade loss cap and portfolio caps.

The current live account uses `phase1_gross_cap = null`; this removes the fixed gross-cap hard blocker, but does not remove CPPI, hard floor, maximum MDD, stop-loss, liquidity, correlation, portfolio-cap, futures-sleeve, and audit requirements.

If CIO deliberately reinstates a numeric `phase1_gross_cap`, it may exceed 1.0 when leverage is authorized, but values above `3.0` fail closed as invalid state until the risk code is deliberately upgraded.

## Futures order schema

Futures orders use the same CLI and audit log. Use `venue=futures`, `venue=ctp`, `venue=qmt_futures`, `venue=sim_futures`, or `asset_class=futures`.

Additional required fields for futures opening exposure:

| field | type | notes |
| --- | --- | --- |
| `contract_multiplier` | number | contract unit multiplier used for notional and P&L |
| `initial_margin_cny` or `margin_rate` | number | initial margin amount or rate; `initial_margin_cny` wins when both are present |
| `adverse_limit_price` or `limit_move_pct` | number | one-session adverse limit price / limit-move pressure |
| `holding_period` | string | default mandate prefers `swing`, `position`, `medium_term`, or `long_term`; `intraday` is allowed only with explicit TP/SL |
| `monitoring_plan` | string | one of `summoned_intraday` / `point_in_time` style point-in-time CIO decision, `nightly_eod` style daily review, `continuous_intraday`, or approved automated worker monitoring |

Additional risk checks:

8. Futures holding plan / intraday TP-SL:
   - If `state/futures_sleeve.json.policy.new_orders_enabled=false`, every opening futures order fails immediately. Closing or reducing orders remain permitted so legacy exposure can be exited.
   - Opening futures orders must declare `holding_period`.
   - Opening futures orders must declare `monitoring_plan`.
   - `summoned_intraday`, `point_in_time`, `point_in_time_manual`, `cio_summoned`, and `盘中点状决策` mean Colin has summoned CIO for a point-in-time intraday decision using current information. This is allowed even when continuous intraday monitoring is unavailable.
   - `continuous_intraday`, `intraday_manual`, `manual_intraday`, `discretionary_intraday`, `盘中连续盯盘`, and `盘中人工盯盘` mean a strategy depends on continuous discretionary watching. These must fail unless `state/futures_sleeve.json.policy.continuous_intraday_monitoring_available=true`.
   - `nightly`, `nightly_eod`, `eod`, `daily_eod`, and `夜间复盘` mean daily review rather than active monitoring. These require an accepted `protective_stop_mechanism` and `state/futures_sleeve.json.policy.broker_protective_orders_verified=true`.
   - Automated monitoring plans require `state/futures_sleeve.json.policy.futures_intraday_worker_enabled=true`.
   - If `holding_period` is `intraday`, `day_trade`, `day-trade`, `day`, or `日内`, the order must include both `stop_price` and `take_profit_price`.
   - For long intraday trades, `take_profit_price` must be above fill and `stop_price` must be below fill. For short intraday trades, `take_profit_price` must be below fill and `stop_price` must be above fill.

9. Futures margin pool / liquidation buffer:
   - `state/futures_sleeve.json` is required for futures orders.
   - Futures notional is `contracts × price × contract_multiplier`.
   - The current ¥20,000 futures pool includes initial margin, planned stop loss, margin-call buffer, and one-limit adverse pressure. It is not a loss budget in addition to margin.
   - Initial margin must fit the sleeve margin cap.
   - Initial margin + planned stop loss, and initial margin + one-limit adverse loss, must fit the futures pool.

10. Account market permission:
   - Opening QMT A-share orders are mapped to `main_board`, `star_market`, `chi_next`, or `beijing_stock_exchange` from the security code.
   - When `state/account.json.execution_permissions.ashare_boards` exists, the matching permission must be exactly `true`; `false`, `null`, and missing keys fail closed.
   - `688*` and `689*` symbols require `star_market=true`; `300*` and `301*` require `chi_next=true`; `.BJ` symbols require `beijing_stock_exchange=true`.
   - Closing `SELL/COVER` actions are not blocked by an opening-permission check.
   - Archived account snapshots without the entire `execution_permissions` object retain backward-compatible behavior; the live account must carry the explicit map.

Futures orders remain manual after approval. `APPROVED` is a local risk-gate verdict only; Colin still chooses sim or live execution.

## Example

```json
{
  "venue": "qmt",
  "symbol": "600519.SH",
  "side": "BUY",
  "shares": 100,
  "estimated_fill_price": 500.0,
  "fill_currency": "CNY",
  "stop_price": 450.0,
  "thesis_ref": "journal/decisions/2026-07-04_example_ashare_long.md",
  "tag": "example"
}
```

For Phase 1, even an approved order remains manual: Colin decides whether to execute in sim or live. KAT-Ashare must not route orders through the original KAT/kk_agent_trader infrastructure.
