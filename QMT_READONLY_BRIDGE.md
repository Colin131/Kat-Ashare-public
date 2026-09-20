# 完整 QMT 内置只读账户桥运行手册

## 当前事实链

账户核验不依赖QMT。`state/account_truth_policy.json`的内部账本模式关闭QMT同步；以下内容仅为可选的只读技术说明，不能据此恢复同步、要求QMT登录或阻断研究。恢复必须有投资人的明确授权。当前制度见`EXECUTION.md`。

## 只读技术边界

完整 QMT 在客户端内部调用官方 `get_trade_detail_data`，可只读查询股票账户资金、持仓以及当前客户端缓存中的普通委托和成交。该链路不是 KAT-Ashare 活跃账户事实源，不包含任何下单、撤单、改单或算法交易函数。

当前客户端委托与成交缓存不等于全券商历史。历史成交接口不可用，券商云条件单库存不可见；两类事实继续以券商交割记录、券商端确认或 Colin 权威回报为准。已退休接口不得作为 fallback。

## 文件与数据流

1. 完整 QMT 内置策略：`scripts/qmt_builtin_readonly_exporter.py`
2. 原始交换文件：`state/qmt_bridge/incoming/qmt_builtin_snapshot.json`
3. 接收校验：`scripts/qmt_builtin_snapshot_accept.py`
4. accepted latest：`state/qmt_builtin_readonly_latest.json`
5. accepted 归档：`state/qmt_readonly_snapshots/*_qmt_builtin.json`
6. canonical 同步：`scripts/qmt_builtin_canonical_sync.py`
7. 接收、同步与健康编排：`scripts/qmt_bridge_worker.py`
8. 健康状态：`state/qmt_bridge/health.json`
9. 调度入口：`scripts/scheduler/run_qmt_builtin_bridge.ps1`

`scripts/qmt_readonly_snapshot.py`、`scripts/qmt_probe.py`和`scripts/qmt_snapshot_reconcile.py`只是无副作用退休入口，固定返回`MINIQMT_INTERFACE_RETIRED`，不导入外置broker库、不读取秘密环境变量、不建立连接。

## 完整 QMT 端部署

1. 使用完整 QMT 的 Python 策略编辑器编译仓库源文件；QMT编译会生成模型密文，升级时使用可审计的新版本文件名。
2. 在“策略交易”界面添加策略并选择正确股票资金账户。账号必须由完整QMT注入；代码、环境变量和`.env.local`均不得提供账号fallback。
3. 仓库当前部署候选为`scripts/qmt_builtin_readonly_exporter.py`，版本`2026-08-28.7`。必须通过完整QMT策略编辑器编译到现有`QMT_BUILTIN_READONLY_EXPORTER`模型，并只重启该只读策略；不能把仓库源文件复制到客户端目录后就视为已部署。启动后应出现`KAT_QMT_QUERY_OK version=2026-08-28.7`；出现`KAT_QMT_QUERY_FAILED`时本次快照无效。
4. exporter只允许`get_trade_detail_data`及历史查询探测白名单，不含交易函数。

### 查询心跳与行情生命周期隔离

- exporter在`init`中通过完整QMT内置`ContextInfo.run_time`注册60秒查询心跳。账户事实刷新不能依赖所选基准证券的行情历史回调或`handlebar`。
- `after_init`保留一次强制启动快照；`handlebar`只作冗余触发。三条路径共享20秒最短导出间隔，均只调用查询函数。
- 若QMT行情订阅停在`historyArrived:0`，定时回调仍必须继续产生新快照。若只有启动快照而没有后续60秒心跳，视为策略源码未更新、定时器未注册或策略实例未重新编译运行，仓库消费端必须继续fail closed。
- QMT源码修改只有在策略编辑器编译、保存并重新运行该策略实例后才生效；检查incoming里的`exporter_version`，不得用客户端目录文件时间或复制成功代替运行态验收。

## 仓库接收与同步

常规生产入口：

```powershell
python scripts/qmt_bridge_worker.py
```

默认只接受5分钟内的原始快照。处理顺序固定为：

1. 解析JSON并验证schema、受支持exporter版本契约（当前生产版本`2026-08-28.7`）、来源、时区、账号掩码、禁止字段和`QUERY_ONLY`安全标记。
2. 验证账户登录、非负有限数值及资产恒等式。QMT盘中若`ACCOUNT`汇总、资产分类与`POSITION`明细处于不同价格缓存时点，只在两组明细各自严格闭合时将有符号差额分类为`account_position_valuation_timing_residual`；它不是未分类资产。存在当前未成交买单时，还必须逐单勾稽冻结资金=`剩余数量×限价+有限费用预留`，并以`total_asset-net_asset-entrust_asset`三方一致证明账户总额。不得把负差额夹为0，也不得扩大通用资产恒等式容差。
3. accepted snapshot原子写入latest及归档。
4. 重新读取canonical账户与持仓，要求账号掩码、持仓集合与每个代码数量一致。
5. 只更新当前broker事实；保留本金、资本事件、HWM、双地板、daily/intraday绩效、成本、fill来源、论点、保护、目标、概率和授权。
6. 两个canonical文件采用成对临时文件、替换失败回滚和写后重读断言；任一步失败即`FAIL_CLOSED`。

人工重放已验收历史快照时可显式扩大`--max-age-seconds`，但生产worker不得扩大默认5分钟窗口。

## Fail-closed 矩阵

| 场景 | 行为 |
|---|---|
| QMT未运行、incoming缺失或时间过旧 | 不写canonical；health=`FAIL_CLOSED` |
| JSON损坏、schema/version/source错误 | 不写canonical |
| 账号掩码不匹配或未登录 | 不写canonical |
| 现金、账户市值、总资产为负或恒等式失败 | 不写canonical |
| ACCOUNT/POSITION有符号估值差，但任一明细身份、交易日、活动买单冻结或总资产别名不闭合 | 不写canonical；不得冒充未分类资产或粗暴归零 |
| 未知代码、缺仓、数量冲突 | 不增删仓，不写任何一半 |
| 持仓合计或估值时点残差勾稽失败 | 不写canonical |
| 历史成交或云条件不可见 | 明确标记不可用，转人工权威源；禁止接口回退 |

交易时段快照保持5分钟严格窗口。盘后accepted快照只表示其明确查询时点的broker事实；看板必须显示时间，不得把旧快照标成实时。价格新鲜度另按交易时段、午休、当日正式收盘锚、周末/休市和跨交易日分别显示，不能用无限TTL掩盖盘中断流。

## 调度与核验

定向安装：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\scheduler\install_qmt_bridge_task.ps1
```

管理员任务位于`\KAT-Ashare\ashare-qmt-readonly-bridge`；非管理员fallback只能是根路径下`KAT_Ashare_codex_ashare-qmt-readonly-bridge`。安装器只触碰这一精确任务，不读取或修改legacy namespace。

核验：

```powershell
python scripts/dashboard_sync_check.py --write-health
python -m pytest -q tests/test_qmt_builtin_readonly_bridge.py tests/test_dashboard.py tests/test_dashboard_sync_check.py
```

回滚仅允许停用KAT-Ashare自己的bridge task，并将canonical恢复到切换前已验证备份或Git中经审计的前一版本；回滚后broker事实状态必须显式标为不可用，不能重新启用退休接口。历史accepted快照与历史审计记录不删除、不改写。
