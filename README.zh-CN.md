# KAT-Ashare

KAT-Ashare 是以文件系统为事实源的 A 股研究与人工执行交易台。Scout 发现机会，CIO 依次完成经济筛选、单标的尽调、必要的独立风险质询、资本比较和发布验收；任何真实订单都必须经过风险闸门，并由投资人手工执行。员工、worker 和看板不代替 CIO 作投资决定，程序不直接调用交易 API。

## 从零启动

建议使用 Windows、PowerShell 与 Python 3.11+。克隆后在仓库根目录运行：

```powershell
python -m pip install -r requirements.txt
python scripts/bootstrap_public.py
python scripts/desk.py boot
python scripts/dashboard_sync_check.py
```

`bootstrap_public.py` 只在文件不存在时建立零资金、零持仓、权限未确认的本地初始状态；重复运行不会覆盖现有账户。既有私有交易台不需要重建状态。刚启动时尚无当日市场报告和 Scout 证据，`boot` 会明确提示待生成；这不是成交或持仓事实。配置数据源时，将 `.env.example` 复制为不受 Git 跟踪的 `.env.local`，只填写本机所需配置。所有真实本金、账户、持仓、成交、委托、密钥和研究产物都留在本地，不能提交到源码仓库。

## 核心文件

| 文件 | 用途 |
| --- | --- |
| `AGENTS.md`、`CHARTER.md`、`PLAYBOOK.md`、`ORG.md`、`EXECUTION.md` | 角色、风险、研究与人工执行制度 |
| `.codex/agents/`、`.codex/hooks.json` | 正式员工角色和会话恢复提示 |
| `scripts/research_phase.py`、`scripts/validate_research_funnel.py` | 研究阶段与机会漏斗门禁 |
| `scripts/risk_gate.py` | 精确订单的事前风险审计 |
| `scripts/workers/`、`scripts/scheduler/` | 只产证据的 worker 与独立调度 |
| `scripts/dashboard.py` | 读取本地状态的 CIO 看板，默认端口 `8766` |
| `state/`、`ledger/`、`journal/`、`research/notes/` | 本地事实、审计与研究产物，不随公开源码分发 |

完整组织与门禁规则请读上述制度文件。Tushare 是主要在线数据源；其他公开源用于交叉验证和降级取证。数据接口不可用时要记录缺口与影响范围，不能把未知当作零。账户事实以投资人确认事件和内部明细为准；QMT 不作为账户核验前提，已退休的 miniQMT 不得使用。

## 运行与验证

```powershell
python scripts/desk.py boot
python scripts/dashboard.py
python -m pip install pytest
python -m pytest -q
```

看板地址为 `http://127.0.0.1:8766/`。worker 规范见 `scripts/workers/README.md`，Windows 计划任务安装与隔离要求见 `scripts/scheduler/README.md`。安装调度前先核对本机路径、Python 环境和数据源；不要把公开空账户误认为已获真实交易授权。

公开仓库与私有交易台使用同一决策系统源码和制度。公开版不分发实盘账户事实、执行与决策历史，也不携带私有 Git 历史；它不能凭空恢复另一台机器上的真实账户。首次接入真实账户时必须由投资人独立确认本金、权限、持仓和未完成委托，之后才能考虑执行。本仓库自有内容采用 [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE)。第三方材料仍适用各自的许可条款。
