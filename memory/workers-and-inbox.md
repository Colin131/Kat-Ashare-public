# Workers And INBOX

Active worker design after reset:

- Python: `ashare-position-pulse`, `ashare-market-pulse`.
- Codex: `ashare-disclosure-scan`, `ashare-catalyst-scan`, `ashare-scout-daily`, `ashare-news-monitor`.

Workers write evidence to allowed files and `state/INBOX.md`. They never decide buy, sell, size, hold, exit, or risk approval.

所有面向 Colin 的 worker 报告、研究记录、市场状态、发现队列、INBOX 摘要和 worker 日志摘要必须使用中文。英文只保留在代码、字段名、API 名、证券代码、URL、源文标题或必要原文引用中。

Colin于2026-09-07晚间再次明确授权：CIO的12:00/21:00定时推理继续有效，覆盖此前暂停记录；Colin仍可随时召唤。每次session开始运行`python scripts/desk.py boot`，随后读取INBOX与当日北京时间市场状态。20:00独立持仓worker只生产证据，不替代或自行触发CIO。

## 2026-09-08恢复时序教训

20:53准备压缩已于20:57完成，21:02夜间研究开始；研究中自动压缩后，CIO误把已完成的20:53请求重放，21:22错误中断5名员工。21:26已纠正并恢复。不是Colin再次暂停、不是数据待补或员工故障。恢复时先识别当前未完成请求和已完成请求的时间线；自动压缩不产生新用户指令。中断运行任务必须有晚于任务启动的有效暂停/替换指令，不能只取可见历史中最后一句用户文字。已完成的压缩准备不重做；错误21:22交接仅作历史快照，以STATE后续纠错为准。这是执行已有连续性原则的具体教训，不增加DD、质询、账户核验或用户确认步骤。
