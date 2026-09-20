"""state/cio_tasks.json maintenance helper for KAT-Ashare.

CIO 的 in-session task plan 是 ephemeral state — Colin 看不到。
本脚本把 CIO 的 task 状态镜像到 state/cio_tasks.json,dashboard 渲染 §5 CIO 任务状态 tab。

Schema:
{
  "as_of": "2026-06-27 08:08:00",
  "schema_version": 1,
  "tasks": [
    {
      "id": "15",
      "subject": "...",
      "description": "...",
      "active_form": "...",
      "status": "pending|in_progress|completed",
      "created_at": "2026-06-27 07:42:00",
      "started_at": null,
      "completed_at": null,
      "owner": "CIO",
      "ref": "journal/decisions/..."
    },
    ...
  ]
}

CIO 每次 TaskCreate/TaskUpdate 后立即跑同步(自我纪律 #22)。

Usage:
    python scripts/sync_cio_tasks.py replace --json <task-list.json>     # full replace
    python scripts/sync_cio_tasks.py add --id N --subject "..." --desc "..." [--active-form "..."] [--ref "..."]
    python scripts/sync_cio_tasks.py status --id N --status pending|in_progress|completed [--ref "..."]
    python scripts/sync_cio_tasks.py reconcile-positions               # align position tasks with canonical holdings
    python scripts/sync_cio_tasks.py show
"""
from __future__ import annotations
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
TASKS_PATH = ROOT / "state" / "cio_tasks.json"
POSITIONS_PATH = ROOT / "state" / "positions.json"


def _now_bj_iso() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).replace(microsecond=0).isoformat()


def _empty() -> dict:
    return {
        "as_of": "2026-07-04 18:37:00",
        "schema_version": 1,
        "tasks": [],
    }


def _load() -> dict:
    if not TASKS_PATH.exists():
        return _empty()
    return json.loads(TASKS_PATH.read_text(encoding="utf-8"))


def _save(data: dict, now_iso: str) -> None:
    data["as_of"] = now_iso
    TASKS_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _find_task(data: dict, tid: str) -> dict | None:
    for t in data["tasks"]:
        if t["id"] == tid:
            return t
    return None


def cmd_replace(args) -> int:
    """Replace whole task list from a JSON file (used for bulk seed)."""
    src_path = Path(args.json)
    payload = json.loads(src_path.read_text(encoding="utf-8"))
    data = _empty()
    data["tasks"] = payload.get("tasks", payload) if isinstance(payload, dict) else payload
    _save(data, args.now)
    print(f"REPLACED {len(data['tasks'])} tasks → {TASKS_PATH}")
    return 0


def cmd_add(args) -> int:
    data = _load()
    if _find_task(data, args.id):
        print(f"ERROR: task id={args.id} already exists; use 'status' to update", file=sys.stderr)
        return 2
    task = {
        "id": args.id,
        "subject": args.subject,
        "description": args.desc,
        "active_form": args.active_form or args.subject,
        "status": "pending",
        "created_at": args.now,
        "started_at": None,
        "completed_at": None,
        "owner": "CIO",
        "ref": args.ref,
    }
    data["tasks"].append(task)
    _save(data, args.now)
    print(f"ADDED task #{args.id} | {args.subject}")
    return 0


def cmd_status(args) -> int:
    data = _load()
    task = _find_task(data, args.id)
    if task is None:
        print(f"ERROR: task id={args.id} not found", file=sys.stderr)
        return 2
    old = task["status"]
    task["status"] = args.status
    if args.ref is not None:
        task["ref"] = args.ref
    if args.status == "in_progress" and not task.get("started_at"):
        task["started_at"] = args.now
    if args.status == "completed":
        task["completed_at"] = args.now
        if not task.get("started_at"):
            task["started_at"] = args.now
    _save(data, args.now)
    print(f"UPDATED task #{args.id} | {old} → {args.status}")
    return 0


def cmd_show(args) -> int:
    data = _load()
    print(f"as_of={data['as_of']}  schema_v{data['schema_version']}  n_tasks={len(data['tasks'])}")
    by_status = {"pending": [], "in_progress": [], "completed": []}
    for t in data["tasks"]:
        s = t.get("status", "pending")
        by_status.setdefault(s, []).append(t)
    for status in ("in_progress", "pending", "completed"):
        print(f"\n[{status}] ({len(by_status.get(status, []))})")
        for t in by_status.get(status, []):
            print(f"  #{t['id']:<3} | {t['subject']}")
    return 0


def _position_task_id(symbol: str, opened_at: str, now_iso: str) -> str:
    code = symbol.split(".", 1)[0]
    digits = "".join(ch for ch in (opened_at or "")[:10] if ch.isdigit())
    if len(digits) != 8:
        digits = now_iso[:10].replace("-", "")
    return f"position-management-{code}-{digits}"


def _position_task_description(position: dict) -> str:
    symbol = str(position.get("symbol", ""))
    shares = position.get("shares", 0)
    entry = position.get("entry_price")
    stop = position.get("stop")
    target = position.get("target")
    secondary = position.get("secondary_target")
    parts = [f"当前持仓{symbol} {shares}股/份"]
    if entry is not None:
        parts.append(f"成本{entry}元")
    if stop is not None:
        parts.append(f"保护{stop}元")
    if target is not None:
        parts.append(f"第一目标{target}元")
    if secondary is not None:
        parts.append(f"第二目标{secondary}元")
    parts.append("持仓数量、保护、目标和事实失效以state/positions.json为准。")
    return "；".join(parts)


def cmd_reconcile_positions(args) -> int:
    """Reconcile active position-management tasks against canonical positions."""
    data = _load()
    positions_payload = json.loads(POSITIONS_PATH.read_text(encoding="utf-8"))
    positions = positions_payload.get("positions", [])
    if not isinstance(positions, list):
        print("ERROR: state/positions.json positions is not a list", file=sys.stderr)
        return 2

    current_by_code = {
        str(p.get("symbol", "")).split(".", 1)[0]: p
        for p in positions
        if isinstance(p, dict) and p.get("symbol")
    }
    active_by_code: dict[str, dict] = {}
    closed = 0
    for task in data.get("tasks", []):
        tid = str(task.get("id", ""))
        if not tid.startswith("position-management-") or task.get("status") != "in_progress":
            continue
        remainder = tid[len("position-management-"):]
        code = remainder.split("-", 1)[0]
        if code not in current_by_code:
            task["status"] = "completed"
            task["completed_at"] = args.now
            task["active_form"] = "持仓已结束；由当前持仓对账自动关闭"
            closed += 1
        elif code not in active_by_code:
            active_by_code[code] = task

    added = 0
    updated = 0
    for code, position in current_by_code.items():
        symbol = str(position.get("symbol"))
        name = str(position.get("name") or symbol)
        ref = position.get("latest_management_decision_ref") or position.get("thesis_ref")
        task = active_by_code.get(code)
        if task is None:
            task = {
                "id": _position_task_id(symbol, str(position.get("opened_at_bj") or ""), args.now),
                "subject": f"{name}{position.get('shares', 0)}股/份持仓管理",
                "description": _position_task_description(position),
                "active_form": "持仓中；持续监控保护、目标与事实失效",
                "status": "in_progress",
                "created_at": args.now,
                "started_at": args.now,
                "completed_at": None,
                "owner": "CIO",
                "ref": ref,
            }
            data.setdefault("tasks", []).append(task)
            active_by_code[code] = task
            added += 1
        else:
            task["subject"] = f"{name}{position.get('shares', 0)}股/份持仓管理"
            task["description"] = _position_task_description(position)
            task["active_form"] = "持仓中；持续监控保护、目标与事实失效"
            task["ref"] = ref
            updated += 1

    _save(data, args.now)
    print(
        f"RECONCILED positions={len(current_by_code)} updated={updated} "
        f"added={added} closed={closed} → {TASKS_PATH}"
    )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", default=None,
                    help="ISO 8601 timestamp for this update")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s_rep = sub.add_parser("replace", help="full replace from json file")
    s_rep.add_argument("--json", required=True)
    s_rep.set_defaults(func=cmd_replace)

    s_add = sub.add_parser("add", help="add a new task")
    s_add.add_argument("--id", required=True)
    s_add.add_argument("--subject", required=True)
    s_add.add_argument("--desc", required=True)
    s_add.add_argument("--active-form", dest="active_form")
    s_add.add_argument("--ref", help="canonical source path supporting the task record")
    s_add.set_defaults(func=cmd_add)

    s_st = sub.add_parser("status", help="update task status")
    s_st.add_argument("--id", required=True)
    s_st.add_argument("--status", required=True,
                      choices=["pending", "in_progress", "completed"])
    s_st.add_argument("--ref", help="canonical source path supporting this status")
    s_st.set_defaults(func=cmd_status)

    s_show = sub.add_parser("show", help="print current task state")
    s_show.set_defaults(func=cmd_show)

    s_rec = sub.add_parser(
        "reconcile-positions",
        help="reconcile active position-management tasks against state/positions.json",
    )
    s_rec.set_defaults(func=cmd_reconcile_positions)

    args = ap.parse_args()
    if args.now is None:
        args.now = _now_bj_iso()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
