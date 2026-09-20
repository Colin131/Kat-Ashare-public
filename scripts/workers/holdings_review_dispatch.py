#!/usr/bin/env python3
"""Dispatch the independent 20:00 per-security holdings review workers.

This is orchestration only.  It owns the daily manifest, task audit files,
summary and the single merged INBOX notification.  Each Codex invocation gets
exactly one security and may write only below that security's review directory.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import uuid


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.holdings_daily_review import (  # noqa: E402
    _aware_datetime,
    _validate_calendar,
    _validate_review,
    load_holdings_snapshot,
    validate_review_dir,
)


BJ = timezone(timedelta(hours=8))
WORKER_NAME = "ashare-holdings-daily-review"
MODEL = "gpt-5.6-sol"
REASONING_EFFORT = "high"
FINAL_STATUSES = {"COMPLETE", "DATA_PENDING", "REUNDERWRITE_REQUIRED", "FAILED"}
TERMINAL_FOR_DAY = {"COMPLETE", "REUNDERWRITE_REQUIRED"}
MAX_RECONCILIATION_PASSES = 3


@dataclass(frozen=True)
class TaskRun:
    root: Path
    review_dir: Path
    symbol_dir: Path
    task_path: Path
    holding: dict[str, Any]
    ledger_snapshot: dict[str, Any]
    market_calendar: dict[str, Any]
    review_date: str
    task_id: str
    agent_id: str


Runner = Callable[[TaskRun], int]
CalendarResolver = Callable[[date, datetime], dict[str, Any]]


def bj_now() -> datetime:
    return datetime.now(BJ)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(raw_temp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temp.read_text(encoding="utf-8")
        os.replace(temp, path)
        if path.read_text(encoding="utf-8") != text:
            raise RuntimeError(f"read-back verification failed: {path}")
    finally:
        temp.unlink(missing_ok=True)


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    json.loads(text)
    _atomic_write_text(path, text)
    json.loads(path.read_text(encoding="utf-8"))


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON object required: {path}")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_codex_cli() -> Path:
    configured = os.environ.get("CODEX_CLI_PATH")
    if configured:
        candidate = Path(configured)
        if candidate.is_file():
            return candidate.resolve()
        raise FileNotFoundError(f"CODEX_CLI_PATH does not exist: {candidate}")
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        bin_root = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
        candidates = list(bin_root.rglob("codex.exe")) if bin_root.is_dir() else []
        if candidates:
            return max(candidates, key=lambda item: item.stat().st_mtime).resolve()
    located = shutil.which("codex") or shutil.which("codex.exe")
    if located:
        return Path(located).resolve()
    raise FileNotFoundError("Codex CLI was not found")


def _calendar_rows(value: Any) -> list[dict[str, Any]]:
    if hasattr(value, "to_dict"):
        value = value.to_dict(orient="records")
    if not isinstance(value, list):
        raise RuntimeError("Tushare trade_cal returned an unsupported result")
    return [dict(row) for row in value if isinstance(row, dict)]


def _calendar_health_fallback(root: Path, review_date: date, checked_at: datetime, primary_error: Exception) -> dict[str, Any] | None:
    candidates = sorted(
        (root / "state" / "worker_health" / "trading_calendar_gate").glob("*.json"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    for path in candidates:
        try:
            evidence = _read_json(path)
            evidence_checked = datetime.fromisoformat(str(evidence["checked_at_bj"]).replace("Z", "+00:00"))
            calendar_evidence = evidence.get("calendar_evidence") or {}
            if (
                evidence.get("trade_date") != review_date.isoformat()
                or evidence.get("calendar_source") != "Tushare.trade_cal"
                or evidence_checked > checked_at
                or str(calendar_evidence.get("cal_date")) != review_date.strftime("%Y%m%d")
            ):
                continue
            status = evidence.get("status")
            if status == "TRADING_DAY_OPEN" and int(calendar_evidence.get("is_open")) == 1:
                required = review_date
                normalized = "TRADING_DAY"
            elif status == "NON_TRADING_DAY_NOOP" and int(calendar_evidence.get("is_open")) == 0:
                raw_pretrade = str(calendar_evidence.get("pretrade_date") or "")
                if len(raw_pretrade) != 8 or not raw_pretrade.isdigit():
                    continue
                required = date.fromisoformat(f"{raw_pretrade[:4]}-{raw_pretrade[4:6]}-{raw_pretrade[6:8]}")
                normalized = "NON_TRADING_DAY"
            else:
                continue
            return {
                "status": normalized,
                "required_price_date": required.isoformat(),
                "source_ref": path.relative_to(root).as_posix(),
                "checked_at_bj": checked_at.isoformat(timespec="seconds"),
                "fallback_calendar_evidence": evidence,
                "primary_error": {"type": type(primary_error).__name__, "message": str(primary_error)[:500]},
            }
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue
    return None


def resolve_market_calendar(review_date: date, checked_at: datetime, root: Path = ROOT) -> dict[str, Any]:
    """Resolve today's status and the exact required close date, fail-closed."""

    checked_at = checked_at.astimezone(BJ)
    start = review_date - timedelta(days=21)
    source = f"Tushare.trade_cal SSE {start:%Y%m%d}-{review_date:%Y%m%d}"
    try:
        from scripts.data.tushare_runtime import create_pro_client

        client = create_pro_client(os.environ.get("TUSHARE_TOKEN", ""))
        kwargs = {
            "exchange": "SSE",
            "start_date": start.strftime("%Y%m%d"),
            "end_date": review_date.strftime("%Y%m%d"),
            "fields": "exchange,cal_date,is_open,pretrade_date",
        }
        raw = client.trade_cal(**kwargs) if hasattr(client, "trade_cal") else client.query("trade_cal", **kwargs)
        rows = _calendar_rows(raw)
        target = review_date.strftime("%Y%m%d")
        matches = [row for row in rows if str(row.get("cal_date") or "") == target]
        if len(matches) != 1:
            raise RuntimeError(f"expected one calendar row for {target}, got {len(matches)}")
        is_open = int(matches[0].get("is_open"))
        open_dates = sorted(
            date.fromisoformat(str(row["cal_date"])[:4] + "-" + str(row["cal_date"])[4:6] + "-" + str(row["cal_date"])[6:8])
            for row in rows
            if str(row.get("is_open")) in {"1", "1.0"} and str(row.get("cal_date", "")).isdigit()
        )
        if is_open == 1:
            required = review_date
            status = "TRADING_DAY"
        elif is_open == 0:
            prior = [item for item in open_dates if item < review_date]
            if not prior:
                raise RuntimeError("calendar window did not contain a prior trading day")
            required = prior[-1]
            status = "NON_TRADING_DAY"
        else:
            raise RuntimeError(f"invalid is_open={matches[0].get('is_open')!r}")
        return {
            "status": status,
            "required_price_date": required.isoformat(),
            "source_ref": source,
            "checked_at_bj": checked_at.isoformat(timespec="seconds"),
        }
    except Exception as exc:
        fallback = _calendar_health_fallback(root.resolve(), review_date, checked_at, exc)
        if fallback:
            return fallback
        return {
            "status": "UNKNOWN",
            "required_price_date": None,
            "source_ref": source,
            "checked_at_bj": checked_at.isoformat(timespec="seconds"),
            "error": {"type": type(exc).__name__, "message": str(exc)[:500]},
            "missing_fields": ["verified_trading_status", "required_price_date"],
            "owner": WORKER_NAME,
            "next_fetch": {
                "at_bj": (checked_at + timedelta(hours=1)).isoformat(timespec="seconds"),
                "action": "重试Tushare SSE trade_cal并核实最近交易日",
            },
        }


def _position_record(root: Path, symbol: str) -> dict[str, Any]:
    data = _read_json(root / "state" / "positions.json")
    for item in data.get("positions", []):
        if isinstance(item, dict) and str(item.get("symbol")) == symbol:
            return item
    return {}


def _existing_repo_refs(root: Path, value: Any, key: str = "") -> list[str]:
    refs: set[str] = set()
    if isinstance(value, dict):
        for child_key, child in value.items():
            refs.update(_existing_repo_refs(root, child, str(child_key)))
    elif isinstance(value, list):
        for child in value:
            refs.update(_existing_repo_refs(root, child, key))
    elif isinstance(value, str) and (key.endswith("_ref") or key.endswith("_refs")):
        normalized = value.replace("\\", "/").strip()
        if normalized and "qmt" not in key.lower() and "qmt" not in normalized.lower():
            candidate = (root / normalized).resolve()
            try:
                candidate.relative_to(root.resolve())
            except ValueError:
                return []
            if candidate.is_file():
                refs.add(candidate.relative_to(root).as_posix())
    return sorted(refs)


def _task_text(task: TaskRun, position: dict[str, Any], prior_review_ref: str | None) -> str:
    symbol = task.holding["symbol"]
    market_state = f"state/market_state/{task.review_date}.md"
    market_state_status = "存在" if (task.root / market_state).is_file() else "缺失，必须明确记录"
    upstream = _existing_repo_refs(task.root, position)
    if prior_review_ref:
        upstream.append(prior_review_ref)
    upstream_text = "\n".join(f"  - `{item}`" for item in sorted(set(upstream))) or "  - 无可确认的既存引用，必须保留模型谱系未解析状态"
    position_json = json.dumps(position, ensure_ascii=False, indent=2)
    calendar_json = json.dumps(task.market_calendar, ensure_ascii=False, indent=2)
    symbol_dir_ref = task.symbol_dir.relative_to(task.root).as_posix()
    return f"""# {task.review_date} {symbol} 单证券每日持仓复核任务单

## 角色与职责

你是独立Windows定时层的持仓日常复核worker，只做单证券增量证据研究，不作买卖、加减仓、保护线、目标位或期限决定，也不冒充正式analyst完整DD。

## 单一证券与唯一问题

- 证券：`{symbol}`，名称：`{task.holding['name']}`，内部账本产品类型：`{task.holding['product_type']}`。
- 整体持仓数量：`{task.holding['shares']}`；账本时点：`{task.ledger_snapshot['ledger_as_of']}`。
- 唯一可证伪问题：从本次实际价格锚继续持有当前整体仓位，剩余预期收益是否仍补偿风险、时间及机会成本？哪些新增证据最可能改变CIO之后的决定？
- `product_type=UNKNOWN`只表示旧账本未显式分类。你必须用基金或交易所元数据核实实际工具类型，写入额外字段`researched_product_type`和`researched_product_type_source`；不得仅因账本分类未知而跳过研究或把整项标成DATA_PENDING，也不得反写positions。

## 价格与事实时点

- 复核日期：`{task.review_date}`；实际任务标识：`{task.task_id}`；独立worker标识：`{task.agent_id}`。
- 机械日历证据：

```json
{calendar_json}
```

- `TRADING_DAY`必须以同日正式收盘价为锚；`NON_TRADING_DAY`必须用`required_price_date`所列最近交易日收盘价；`UNKNOWN`不得伪造当日或最近交易日价格，结果不能写COMPLETE。
- 价格、场内基金、海外底层、汇率、NAV/IOPV各自记录时点，不拼接伪实时。停牌、无报价和未发布NAV分别记录。价格是研究锚，不保证下一交易日可成交。
- 事实截止时间写入带时区的`fact_cutoff_bj`，迟到运行用真实时点，不倒填20:00。

## 必读与上游输入

先运行`python scripts/desk.py boot`。完整读取`AGENTS.md`、`scripts/workers/ashare_holdings_symbol_review.md`、`scripts/workers/ashare_holdings_daily_review.md`、`PLAYBOOK.md`相关条款、`state/account_truth_policy.json`、`state/account.json`、`state/positions.json`、`state/INBOX.md`及当日市场状态`{market_state}`（{market_state_status}）。禁止调用QMT、miniQMT或交易API。

本证券账本记录如下，只作上游事实，历史成本不是前瞻价值锚；必须解析废止/替代关系后才确定唯一有效模型：

```json
{position_json}
```

实际存在的候选上游引用：
{upstream_text}

取数先遵守`data-routing`技能与适用研究技能；Tushare为主且只用仓库受控入口，失败后转不同的官方公开源或本地只读证据。不得修改Clash或绕过网络边界。

## 唯一写入区域

只允许写`{symbol_dir_ref}/`内本证券的`review.json`、`review.md`及必要源证据。不得写`manifest.json`、`summary.md`、其他证券目录、`state/INBOX.md`、账户、持仓、ledger、订单、决策、保护线、目标位或30天重承保时钟。你不是唯一编辑者，不回滚他人改动。

## 开工约束

无需在可见回复中重复、逐字回显或摘要复述本任务单，也无需另行声明上下文隔离；完整读取本任务文件后直接按授权范围开工。

## 交付要求

逐项完成规范中的六类研究：新价格和新事实变化；旧假设保留/修改；明确剩余期限下至少两种情景、概率、现金分派和全成本期望；正常保护与跳空/跌停/停牌/T+1/流动性/溢价或信用压力；同期限现金/短融及适当可交易ETF或已研究机会比较；以`SUPPORTED`、`CHALLENGED`或`INSUFFICIENT_EVIDENCE`表达剩余补偿证据。不得输出BUY/SELL/HOLD/ADD裁决。

`review.json`必须严格满足`scripts/holdings_daily_review.py` schema，至少包括：`schema_version=1`、`review_date`、`symbol`、`name`、`shares`、`ledger_as_of`、`product_type`、`task_id`、`agent_id`、`status`、带时区`fact_cutoff_bj`和`completed_at_bj`、`remaining_horizon`、`markdown_ref=review.md`、`model_lineage`、`compensation_assessment`、`risk_measurement`数组、`comparators`数组、非空`evidence_refs`、`reunderwrite_required`、`reunderwrite_reasons`、`scenario_analysis`、`price_anchor`，以及额外的`attention`对象。`attention.level`只能是`URGENT`、`DECISION`或`FYI`，并列出`reasons`；没有需打扰事项时用`FYI`和空数组。若事实截止或完成已跨北京时间午夜，必须保留真实时点并写`late_completion=true`及非空`late_completion_note`；note必须同时包含原`review_date`和实际`completed_at_bj`北京日期，不得倒填前一日。最多只允许跨到次一北京日；同日可省略late字段。

- `scenario_analysis.status=KNOWN`时至少两个情景，概率和为1；`expected_return_after_cost_pct = sum(probability * total_return_pct) - cost_return_pct`。无法可靠量化时用`UNKNOWN`、空scenarios、成本及期望为null，且status不能是COMPLETE。
- `DATA_PENDING`必须给`missing_data.missing_fields/owner/next_fetch.at_bj+action/source_attempts`，并真实记录`PRIMARY`与不同`FALLBACK`两类尝试；继续完成不受缺失字段影响的工作。
- `REUNDERWRITE_REQUIRED`必须令同名布尔字段为true并列出原因；它只请求CIO之后另派正式单标DD，不自动卖出。
- `FAILED`必须写`failure.message/owner/next_step`。日历未知、价格不合格、资料待补、需重承保或失败均不得称为完成。

金额、概率与期望用代码复算。所有中文UTF-8，原子写入，读回验证JSON及关键值，并扫描连续问号乱码。

## 最终决定权

最终持有、退出、加减仓、机会成本排序和风险承担全部归之后被Colin召唤的CIO。本worker不创建平级任务、不唤醒CIO、不交易。
"""


def _archive_prior(root: Path, symbol_dir: Path, task_id: str) -> str | None:
    review = symbol_dir / "review.json"
    markdown = symbol_dir / "review.md"
    if not review.exists() and not markdown.exists():
        return None
    archive = symbol_dir / "attempts" / task_id
    archive.mkdir(parents=True, exist_ok=True)
    if review.exists():
        os.replace(review, archive / "review.json")
    if markdown.exists():
        os.replace(markdown, archive / "review.md")
    return (archive / "review.json").relative_to(root).as_posix() if (archive / "review.json").exists() else None


def _failure_artifact(task: TaskRun, message: str) -> None:
    completed = bj_now()
    now = completed.isoformat(timespec="seconds")
    late = completed.date().isoformat() != task.review_date
    review = {
        "schema_version": 1,
        "review_date": task.review_date,
        "symbol": task.holding["symbol"],
        "name": task.holding["name"],
        "shares": task.holding["shares"],
        "ledger_as_of": task.ledger_snapshot["ledger_as_of"],
        "product_type": task.holding["product_type"],
        "task_id": task.task_id,
        "agent_id": task.agent_id,
        "status": "FAILED",
        "fact_cutoff_bj": now,
        "completed_at_bj": now,
        "late_completion": late,
        "late_completion_note": (
            f"原review_date={task.review_date}；实际completed_at北京日期={completed.date().isoformat()}；"
            "worker失败记录保留真实跨日时点，未倒填前一日"
        ) if late else None,
        "remaining_horizon": "未完成，待同日续接或下一次计划运行",
        "markdown_ref": "review.md",
        "model_lineage": {"status": "UNRESOLVED", "active_model_refs": []},
        "compensation_assessment": {
            "status": "INSUFFICIENT_EVIDENCE",
            "rationale": "定时研究worker未交付可验收证据，不能据此形成投资推断。",
        },
        "risk_measurement": [],
        "comparators": [],
        "evidence_refs": ["task.md", "worker.log"],
        "reunderwrite_required": False,
        "reunderwrite_reasons": [],
        "scenario_analysis": {
            "status": "UNKNOWN",
            "scenarios": [],
            "unknown_reason": "worker运行失败，情景期望未完成",
            "cost_return_pct": None,
            "expected_return_after_cost_pct": None,
        },
        "price_anchor": {
            "status": "UNAVAILABLE",
            "price": None,
            "reason": "worker运行失败，未形成合格价格锚",
        },
        "failure": {
            "message": message[:1000],
            "owner": WORKER_NAME,
            "next_step": "同日续接或下一次计划运行重试本证券，不阻断其他证券",
        },
        "attention": {"level": "DECISION", "reasons": ["逐证券定时研究运行失败"]},
    }
    _atomic_write_json(task.symbol_dir / "review.json", review)
    _atomic_write_text(
        task.symbol_dir / "review.md",
        f"# {task.holding['symbol']} 每日持仓复核失败\n\n"
        f"定时研究worker未完成可验收研究。错误：{message[:1000]}\n\n"
        "本项保持未完成，不能据此形成买卖、数量或保护线结论。\n",
    )


def run_codex_worker(task: TaskRun, timeout_minutes: int = 240) -> int:
    codex = _resolve_codex_cli()
    log_path = task.symbol_dir / "worker.log"
    last_message = task.symbol_dir / "last_message.txt"
    prompt = (
        f"你是独立定时worker，只处理证券{task.holding['symbol']}。"
        f"完整读取UTF-8任务单{task.task_path.relative_to(task.root).as_posix()}。"
        "无需重复或摘要复述任务单；完整读取任务文件后直接执行且只写任务单授权目录。"
    )
    command = [
        str(codex), "exec", "--ephemeral", "--color", "never",
        "--dangerously-bypass-hook-trust", "--disable", "multi_agent",
        "-C", str(task.root), "-s", "danger-full-access", "-m", MODEL,
        "-c", f'model_reasoning_effort="{REASONING_EFFORT}"',
        "-c", 'approval_policy="never"',
        "-c", "sandbox_workspace_write.network_access=true",
        "-o", str(last_message), prompt,
    ]
    env = os.environ.copy()
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "LANG": "zh_CN.UTF-8",
        "KAT_TUSHARE_PROXY_POLICY": env.get("KAT_TUSHARE_PROXY_POLICY", "auto"),
    })
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    task.symbol_dir.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab", buffering=0) as log_handle:
        header = f"\n[{bj_now().isoformat(timespec='seconds')}] START task={task.task_id} agent={task.agent_id}\n"
        log_handle.write(header.encode("utf-8"))
        process = subprocess.Popen(
            command,
            cwd=task.root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creation_flags,
        )
        try:
            rc = process.wait(timeout=timeout_minutes * 60)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            log_handle.write(f"\nTIMEOUT after {timeout_minutes} minutes\n".encode("utf-8"))
            return 124
        log_handle.write(f"\n[{bj_now().isoformat(timespec='seconds')}] END exit={rc}\n".encode("utf-8"))
        return rc


def _make_item(holding: dict[str, Any], review_date: str, run_id: str, revision: int) -> dict[str, Any]:
    symbol = holding["symbol"]
    safe_symbol = symbol.replace(".", "_")
    return {
        "symbol": symbol,
        "shares": holding["shares"],
        "task_id": f"holdings-review-{review_date}-{safe_symbol}-r{revision}",
        "agent_id": f"scheduled-exec-{run_id}-{safe_symbol}-r{revision}",
        "status": "PENDING",
        "review_json": f"{symbol}/review.json",
        "review_md": f"{symbol}/review.md",
        "attempt": revision,
        "accepted": False,
    }


def _item_is_terminal(item: dict[str, Any], review_dir: Path) -> bool:
    return (
        item.get("accepted") is True
        and item.get("status") in TERMINAL_FOR_DAY
        and (review_dir / str(item.get("review_json", ""))).is_file()
        and (review_dir / str(item.get("review_md", ""))).is_file()
    )


def _prepare_manifest(
    review_dir: Path,
    review_date: str,
    snapshot: dict[str, Any],
    calendar: dict[str, Any],
    run_id: str,
    now: datetime,
) -> dict[str, Any]:
    path = review_dir / "manifest.json"
    existing: dict[str, Any] = {}
    if path.is_file():
        try:
            existing = _read_json(path)
        except Exception:
            existing = {}
    previous_items = {
        str(item.get("symbol")): item
        for item in existing.get("items", [])
        if isinstance(item, dict) and item.get("symbol")
    }
    same_snapshot = existing.get("ledger_snapshot", {}).get("file_sha256") == snapshot["file_sha256"]
    items: list[dict[str, Any]] = []
    for holding in snapshot["positions"]:
        prior = previous_items.get(holding["symbol"])
        if same_snapshot and prior and _item_is_terminal(prior, review_dir):
            items.append(prior)
            continue
        revision = int(prior.get("attempt", 0)) + 1 if prior else 1
        items.append(_make_item(holding, review_date, run_id, revision))
    history = list(existing.get("reconciliation_history", []))
    if existing.get("ledger_snapshot") and not same_snapshot:
        history.append({
            "observed_at_bj": now.isoformat(timespec="seconds"),
            "from_file_sha256": existing["ledger_snapshot"].get("file_sha256"),
            "to_file_sha256": snapshot["file_sha256"],
            "action": "持仓账本变化，按新快照重建覆盖并补派",
        })
    return {
        "schema_version": 1,
        "review_date": review_date,
        "run_id": run_id,
        "started_at_bj": existing.get("started_at_bj") or now.isoformat(timespec="seconds"),
        "last_resumed_at_bj": now.isoformat(timespec="seconds"),
        "market_calendar": calendar,
        "initial_ledger_snapshot": existing.get("initial_ledger_snapshot") or snapshot,
        "ledger_snapshot": snapshot,
        "items": items,
        "overall_status": "INCOMPLETE_FAILED",
        "completed_at_bj": None,
        "reconciliation_history": history,
        "validation": {"validation_status": "NOT_YET_VALIDATED", "closure_complete": False},
    }


def _run_one(task: TaskRun, runner: Runner) -> tuple[str, str, str | None]:
    prior_ref = _archive_prior(task.root, task.symbol_dir, task.task_id)
    position = _position_record(task.root, task.holding["symbol"])
    _atomic_write_text(task.task_path, _task_text(task, position, prior_ref))
    try:
        rc = runner(task)
    except Exception as exc:
        _failure_artifact(task, f"runner exception: {type(exc).__name__}: {exc}")
        return task.holding["symbol"], "FAILED", str(exc)
    review_path = task.symbol_dir / "review.json"
    markdown_path = task.symbol_dir / "review.md"
    if rc != 0 or not review_path.is_file() or not markdown_path.is_file():
        reason = f"Codex worker exit={rc}; review_json={review_path.is_file()}; review_md={markdown_path.is_file()}"
        if review_path.exists() or markdown_path.exists():
            _archive_prior(task.root, task.symbol_dir, f"{task.task_id}-invalid")
        _failure_artifact(task, reason)
        return task.holding["symbol"], "FAILED", reason
    try:
        review = _read_json(review_path)
        status = str(review.get("status"))
        identity_ok = (
            review.get("task_id") == task.task_id
            and review.get("agent_id") == task.agent_id
            and review.get("symbol") == task.holding["symbol"]
        )
        if status not in FINAL_STATUSES or not identity_ok:
            raise ValueError("review status or task identity does not match dispatch")
        return task.holding["symbol"], status, None
    except Exception as exc:
        _archive_prior(task.root, task.symbol_dir, f"{task.task_id}-invalid")
        _failure_artifact(task, f"invalid worker artifact: {type(exc).__name__}: {exc}")
        return task.holding["symbol"], "FAILED", str(exc)


def _derive_overall(manifest: dict[str, Any], review_dir: Path) -> str:
    if manifest["market_calendar"]["status"] == "UNKNOWN":
        return "INCOMPLETE_CALENDAR_UNKNOWN"
    price_incomplete = False
    statuses: set[str] = set()
    for item in manifest["items"]:
        status = item.get("status")
        if status != "COMPLETE":
            statuses.add(str(status))
        try:
            price = _read_json(review_dir / item["review_json"])["price_anchor"]
            price_incomplete = price_incomplete or price.get("status") != "AVAILABLE"
        except Exception:
            price_incomplete = True
    if price_incomplete:
        return "INCOMPLETE_PRICE_ANCHOR"
    if not statuses:
        return "FULLY_COMPLETE"
    if statuses == {"DATA_PENDING"}:
        return "INCOMPLETE_DATA_PENDING"
    if statuses == {"REUNDERWRITE_REQUIRED"}:
        return "INCOMPLETE_REUNDERWRITE_REQUIRED"
    if statuses == {"FAILED"}:
        return "INCOMPLETE_FAILED"
    return "INCOMPLETE_MULTIPLE"


def _summary_text(manifest: dict[str, Any], validation: dict[str, Any], review_dir: Path) -> tuple[str, str, list[str]]:
    counts = validation.get("counts", {})
    lines = [
        f"# {manifest['review_date']} 全持仓每日前瞻复核汇总",
        "",
        f"- 运行状态：`{validation.get('derived_overall_status', manifest.get('overall_status'))}`",
        f"- 机械验收：`{validation.get('validation_status', 'INVALID')}`；真正全仓完成：`{str(validation.get('closure_complete', False)).lower()}`",
        f"- 覆盖：账本{counts.get('ledger_positions', len(manifest['items']))}只，完成{counts.get('complete', 0)}只，待补{counts.get('data_pending', 0)}只，需正式重估{counts.get('reunderwrite_required', 0)}只，失败{counts.get('failed', 0)}只",
        f"- 日历：`{manifest['market_calendar']['status']}`；要求价格日：`{manifest['market_calendar'].get('required_price_date')}`",
        f"- 计划归档日：`{manifest['review_date']}`；实际开始：`{manifest.get('started_at_bj')}`；汇总完成：`{manifest.get('completed_at_bj') or '尚未达到全仓完成'}`",
        "- 本汇总只收证据，不产生买卖、数量、保护线或目标位决定；最终决定归之后被Colin召唤的CIO。",
        "",
        "## 逐证券结果",
        "",
    ]
    highest = "FYI"
    attention_reasons: list[str] = []
    for item in manifest["items"]:
        review: dict[str, Any] = {}
        try:
            review = _read_json(review_dir / item["review_json"])
        except Exception:
            pass
        assessment = review.get("compensation_assessment", {}).get("status", "INSUFFICIENT_EVIDENCE")
        expected = review.get("scenario_analysis", {}).get("expected_return_after_cost_pct")
        expected_text = f"{float(expected):.4f}%" if isinstance(expected, (int, float)) and not isinstance(expected, bool) else "未知"
        cutoff_text = review.get("fact_cutoff_bj", "未知")
        completed_text = review.get("completed_at_bj", "未知")
        lines.append(
            f"- `{item['symbol']}`：`{item.get('status')}`；补偿证据`{assessment}`；费用后情景期望`{expected_text}`；事实截止`{cutoff_text}`；完成`{completed_text}`；[证据]({item['review_md']})"
        )
        attention = review.get("attention", {})
        level = attention.get("level", "FYI")
        reasons = attention.get("reasons", [])
        if level == "URGENT":
            highest = "URGENT"
        elif level == "DECISION" and highest != "URGENT":
            highest = "DECISION"
        if isinstance(reasons, list):
            attention_reasons.extend(f"{item['symbol']}:{reason}" for reason in reasons if isinstance(reason, str) and reason.strip())
        if item.get("status") in {"DATA_PENDING", "REUNDERWRITE_REQUIRED", "FAILED"} and highest == "FYI":
            highest = "DECISION"
    lines.extend(["", "## 验收残余", ""])
    reasons = validation.get("incomplete_reasons", [])
    lines.extend(f"- {reason}" for reason in reasons)
    if not reasons:
        lines.append("- 无；机械契约显示全仓完成。")
    return "\n".join(lines) + "\n", highest, attention_reasons


def _merge_inbox_once(root: Path, review_date: str, level: str, reasons: list[str], validation: dict[str, Any]) -> bool:
    inbox = root / "state" / "INBOX.md"
    marker = f"[HOLDINGS_DAILY_REVIEW:{review_date}]"
    quiet_complete = level == "FYI" and validation.get("closure_complete") and not reasons
    initial_text = inbox.read_text(encoding="utf-8") if inbox.is_file() else ""
    if quiet_complete and marker not in initial_text:
        return False
    lock = root / "state" / "holdings_daily_review" / ".inbox.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        if lock.is_file() and time.time() - lock.stat().st_mtime > 300:
            lock.unlink()
    except OSError:
        pass
    deadline = time.monotonic() + 20
    fd: int | None = None
    while time.monotonic() < deadline:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.1)
    if fd is None:
        raise RuntimeError("could not acquire INBOX merge lock")
    try:
        os.write(fd, f"pid={os.getpid()}\n".encode("ascii"))
        os.close(fd)
        fd = None
        section = "URGENT" if level == "URGENT" else "待决策"
        reason_text = "；".join(reasons[:4]) if reasons else "存在未完成、待补或运行失败项"
        line = (
            f"- {marker} 全持仓每日复核状态`{validation.get('derived_overall_status', 'INVALID')}`：{reason_text}。"
            f"[LINK: state/holdings_daily_review/{review_date}/summary.md]"
        )
        for _ in range(5):
            text = inbox.read_text(encoding="utf-8") if inbox.is_file() else "# KAT-Ashare INBOX\n\n## URGENT\n\n## 待决策\n\n## FYI\n"
            original_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            kept = [row for row in text.splitlines() if marker not in row]
            text_without_own_line = "\n".join(kept) + ("\n" if text.endswith("\n") else "")
            header = f"## {section}"
            if quiet_complete:
                updated = text_without_own_line
            elif header not in text_without_own_line:
                updated = text_without_own_line.rstrip() + f"\n\n{header}\n\n{line}\n"
            else:
                start = text_without_own_line.index(header) + len(header)
                updated = text_without_own_line[:start] + f"\n\n{line}" + text_without_own_line[start:]
            latest = inbox.read_text(encoding="utf-8") if inbox.is_file() else text
            if hashlib.sha256(latest.encode("utf-8")).hexdigest() != original_hash:
                continue
            _atomic_write_text(inbox, updated)
            break
        else:
            raise RuntimeError("INBOX changed repeatedly during summary merge")
        final_text = inbox.read_text(encoding="utf-8")
        if quiet_complete and marker in final_text:
            raise RuntimeError("stale INBOX marker was not cleared after recovery")
        if not quiet_complete and marker not in final_text:
            raise RuntimeError("INBOX read-back verification failed")
        return True
    finally:
        if fd is not None:
            os.close(fd)
        lock.unlink(missing_ok=True)


class _RunLock:
    def __init__(self, path: Path):
        self.path = path
        self.acquired = False

    def __enter__(self) -> "_RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError as exc:
                if attempt or not self._reclaim_stale():
                    raise RuntimeError(f"same-day review is already running: {self.path}") from exc
        else:
            raise RuntimeError(f"could not acquire same-day review lock: {self.path}")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"pid": os.getpid(), "started_at_bj": bj_now().isoformat(timespec="seconds")}, handle)
        self.acquired = True
        return self

    def _reclaim_stale(self) -> bool:
        try:
            payload = _read_json(self.path)
            started = datetime.fromisoformat(str(payload["started_at_bj"]).replace("Z", "+00:00"))
            pid = int(payload["pid"])
            age = bj_now() - started.astimezone(BJ)
            alive = True
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive = False
            except PermissionError:
                alive = True
            except OSError:
                alive = False
            if alive and age <= timedelta(hours=20):
                return False
            stale = self.path.with_name(f"{self.path.name}.stale.{int(time.time())}")
            os.replace(self.path, stale)
            return True
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            try:
                if bj_now().timestamp() - self.path.stat().st_mtime <= 20 * 3600:
                    return False
                stale = self.path.with_name(f"{self.path.name}.stale.{int(time.time())}")
                os.replace(self.path, stale)
                return True
            except OSError:
                return False

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if self.acquired:
            self.path.unlink(missing_ok=True)


def _individually_valid_items(
    manifest: dict[str, Any], review_dir: Path, target_date: date, validation_now: datetime
) -> set[str]:
    valid: set[str] = set()
    try:
        calendar = _validate_calendar(manifest, target_date)
        started = _aware_datetime(manifest.get("started_at_bj"), "manifest.started_at_bj")
        manifest_completed = (
            _aware_datetime(manifest.get("completed_at_bj"), "manifest.completed_at_bj")
            if manifest.get("completed_at_bj") is not None
            else None
        )
        holdings = {item["symbol"]: item for item in manifest["ledger_snapshot"]["positions"]}
        for item in manifest["items"]:
            symbol = item["symbol"]
            try:
                _validate_review(
                    review_dir / item["review_json"],
                    review_dir / item["review_md"],
                    item,
                    holdings[symbol],
                    manifest["ledger_snapshot"]["ledger_as_of"],
                    target_date,
                    calendar,
                    started,
                    manifest_completed,
                    validation_now,
                )
                valid.add(symbol)
            except Exception:
                continue
    except Exception:
        return set()
    return valid


def dispatch(
    *,
    root: Path = ROOT,
    positions_path: Path | None = None,
    review_date: date | None = None,
    max_workers: int = 3,
    timeout_minutes: int = 240,
    runner: Runner | None = None,
    calendar_resolver: CalendarResolver = resolve_market_calendar,
    now_fn: Callable[[], datetime] = bj_now,
    max_reconciliation_passes: int = MAX_RECONCILIATION_PASSES,
    write_inbox: bool = True,
) -> dict[str, Any]:
    root = root.resolve()
    positions_path = (positions_path or root / "state" / "positions.json").resolve()
    now = now_fn().astimezone(BJ)
    target_date = review_date or now.date()
    review_date_text = target_date.isoformat()
    review_dir = root / "state" / "holdings_daily_review" / review_date_text
    run_id = uuid.uuid4().hex[:12]
    actual_runner = runner or (lambda task: run_codex_worker(task, timeout_minutes))
    runtime_log = root / "state" / "worker_logs" / f"{WORKER_NAME}_{review_date_text}.log"
    runtime_log.parent.mkdir(parents=True, exist_ok=True)

    with _RunLock(review_dir / ".dispatch.lock"):
        try:
            calendar = calendar_resolver(target_date, now, root)  # type: ignore[misc]
        except TypeError:
            calendar = calendar_resolver(target_date, now)
        snapshot = load_holdings_snapshot(positions_path, observed_at_bj=now)
        manifest = _prepare_manifest(review_dir, review_date_text, snapshot, calendar, run_id, now)
        _atomic_write_json(review_dir / "manifest.json", manifest)
        log_lines = [f"[{now.isoformat(timespec='seconds')}] START run_id={run_id} positions={snapshot['active_position_count']} max_workers={max_workers}"]

        for pass_index in range(1, max_reconciliation_passes + 1):
            holdings = {item["symbol"]: item for item in manifest["ledger_snapshot"]["positions"]}
            pending = [item for item in manifest["items"] if not _item_is_terminal(item, review_dir)]
            futures = {}
            with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="holdings-review") as pool:
                for item in pending:
                    holding = holdings[item["symbol"]]
                    symbol_dir = review_dir / holding["symbol"]
                    task = TaskRun(
                        root=root,
                        review_dir=review_dir,
                        symbol_dir=symbol_dir,
                        task_path=symbol_dir / "task.md",
                        holding=holding,
                        ledger_snapshot=manifest["ledger_snapshot"],
                        market_calendar=calendar,
                        review_date=review_date_text,
                        task_id=item["task_id"],
                        agent_id=item["agent_id"],
                    )
                    item["status"] = "RUNNING"
                    item["accepted"] = False
                    futures[pool.submit(_run_one, task, actual_runner)] = item
                _atomic_write_json(review_dir / "manifest.json", manifest)
                for future in as_completed(futures):
                    item = futures[future]
                    try:
                        symbol, status, error = future.result()
                    except Exception as exc:
                        symbol, status, error = item["symbol"], "FAILED", f"future exception: {exc}"
                    item["status"] = status
                    item["last_finished_at_bj"] = now_fn().astimezone(BJ).isoformat(timespec="seconds")
                    item["runtime_error"] = error
                    log_lines.append(f"pass={pass_index} symbol={symbol} status={status} error={error or '-'}")
                    _atomic_write_json(review_dir / "manifest.json", manifest)

            current = load_holdings_snapshot(positions_path, observed_at_bj=now_fn().astimezone(BJ))
            changed = current["file_sha256"] != manifest["ledger_snapshot"]["file_sha256"]
            manifest["reconciliation_history"].append({
                "pass": pass_index,
                "observed_at_bj": current["observed_at_bj"],
                "recorded_file_sha256": manifest["ledger_snapshot"]["file_sha256"],
                "current_file_sha256": current["file_sha256"],
                "recorded_active_positions_sha256": manifest["ledger_snapshot"]["active_positions_sha256"],
                "current_active_positions_sha256": current["active_positions_sha256"],
                "changed": changed,
            })
            if not changed:
                break
            if pass_index < max_reconciliation_passes:
                manifest = _prepare_manifest(review_dir, review_date_text, current, calendar, run_id, now_fn().astimezone(BJ))
                _atomic_write_json(review_dir / "manifest.json", manifest)
                continue
            manifest["overall_status"] = "INCOMPLETE_HOLDINGS_CHANGED"
            _atomic_write_json(review_dir / "manifest.json", manifest)

        if manifest.get("overall_status") != "INCOMPLETE_HOLDINGS_CHANGED":
            manifest["overall_status"] = _derive_overall(manifest, review_dir)
        if manifest["overall_status"] == "FULLY_COMPLETE":
            manifest["completed_at_bj"] = now_fn().astimezone(BJ).isoformat(timespec="seconds")
        _atomic_write_json(review_dir / "manifest.json", manifest)

        try:
            validation_now = now_fn().astimezone(BJ)
            validation = validate_review_dir(review_dir, positions_path, target_date, now_bj=validation_now)
            validation_rc = 0 if validation["closure_complete"] else 2
        except Exception as exc:
            validation = {
                "schema_version": 1,
                "review_date": review_date_text,
                "validation_status": "INVALID",
                "closure_complete": False,
                "derived_overall_status": "INCOMPLETE_FAILED",
                "incomplete_reasons": [f"机械契约无效：{type(exc).__name__}: {exc}"],
            }
            validation_rc = 1
        if validation_rc == 1:
            manifest["overall_status"] = "INCOMPLETE_FAILED"
            manifest["completed_at_bj"] = None
        manifest["validation"] = validation
        individually_valid = _individually_valid_items(
            manifest, review_dir, target_date, now_fn().astimezone(BJ)
        )
        for item in manifest["items"]:
            item["accepted"] = bool(item["symbol"] in individually_valid and item.get("status") in FINAL_STATUSES)
        _atomic_write_json(review_dir / "manifest.json", manifest)
        summary, level, reasons = _summary_text(manifest, validation, review_dir)
        _atomic_write_text(review_dir / "summary.md", summary)
        inbox_written = _merge_inbox_once(root, review_date_text, level, reasons, validation) if write_inbox else False
        log_lines.append(
            f"END validation={validation.get('validation_status')} closure_complete={validation.get('closure_complete')} inbox_written={inbox_written}"
        )
        with runtime_log.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(log_lines) + "\n")
        if "????" in summary or "????" in runtime_log.read_text(encoding="utf-8"):
            raise RuntimeError("consecutive question-mark mojibake signal detected")
        return {"exit_code": validation_rc, "manifest": manifest, "validation": validation, "inbox_written": inbox_written}


def preflight(root: Path, positions_path: Path | None = None) -> dict[str, Any]:
    root = root.resolve()
    positions_path = (positions_path or root / "state" / "positions.json").resolve()
    snapshot = load_holdings_snapshot(positions_path)
    codex = _resolve_codex_cli()
    required = [
        root / "AGENTS.md",
        root / "scripts" / "workers" / "ashare_holdings_daily_review.md",
        root / "scripts" / "workers" / "ashare_holdings_symbol_review.md",
        root / "scripts" / "holdings_daily_review.py",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    result = {
        "status": "READY" if not missing else "NOT_READY",
        "worker": WORKER_NAME,
        "model": MODEL,
        "reasoning_effort": REASONING_EFFORT,
        "codex_cli": str(codex),
        "positions": snapshot,
        "missing_files": missing,
        "writes_performed": False,
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--positions", type=Path)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--max-workers", type=int, default=int(os.environ.get("KAT_HOLDINGS_REVIEW_CONCURRENCY", "3")))
    parser.add_argument("--worker-timeout-minutes", type=int, default=240)
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args(argv)
    if args.max_workers < 1 or args.max_workers > 12:
        parser.error("--max-workers must be between 1 and 12")
    try:
        if args.preflight:
            result = preflight(args.root, args.positions)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] == "READY" else 1
        result = dispatch(
            root=args.root,
            positions_path=args.positions,
            review_date=args.date,
            max_workers=args.max_workers,
            timeout_minutes=args.worker_timeout_minutes,
        )
        print(json.dumps({
            "validation_status": result["validation"].get("validation_status"),
            "closure_complete": result["validation"].get("closure_complete"),
            "derived_overall_status": result["validation"].get("derived_overall_status"),
        }, ensure_ascii=False))
        return int(result["exit_code"])
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
