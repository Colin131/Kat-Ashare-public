#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Mechanical dashboard/state sync check.

This script is the guardrail between canonical desk state and the rendered
dashboard. It validates that the dashboard can parse the files and that the
rendered HTML shows the same high-level counts and recent records Colin relies
on when he is not reading the conversation.

Usage:
  python scripts/dashboard_sync_check.py
  python scripts/dashboard_sync_check.py --write-health
"""
from __future__ import annotations

import argparse
import datetime as _dt
import html
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

try:
    from scripts.account_truth import internal_ledger_enabled
    from scripts.qmt_bridge_worker import HEALTH_SCHEMA as QMT_HEALTH_SCHEMA
    from scripts.qmt_builtin_snapshot_accept import (
        EXPECTED_EXPORTER_VERSIONS as QMT_EXPORTER_VERSIONS,
        EXPECTED_SCHEMA as QMT_SNAPSHOT_SCHEMA,
    )
except ImportError:  # Direct script execution from the repository's scripts dir.
    from account_truth import internal_ledger_enabled
    from qmt_bridge_worker import HEALTH_SCHEMA as QMT_HEALTH_SCHEMA
    from qmt_builtin_snapshot_accept import (
        EXPECTED_EXPORTER_VERSIONS as QMT_EXPORTER_VERSIONS,
        EXPECTED_SCHEMA as QMT_SNAPSHOT_SCHEMA,
    )

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state"
HEALTH_PATH = STATE / "dashboard_health.json"
SUPPORTED_QMT_EXPORTER_VERSIONS = frozenset(QMT_EXPORTER_VERSIONS)
QMT_SOURCE = "full QMT built-in query-only API"
QMT_CANONICAL_SYNC_STATUSES = {
    "FULL_QMT_CANONICAL_SYNC_OK",
    "FULL_QMT_CANONICAL_SYNC_ALREADY_APPLIED",
}

# A formal research note is deliberately identified from its file name, not its
# modification time.  The date prefix is the desk's canonical research date and
# remains stable when an old note is corrected or copied during recovery.
_FORMAL_RESEARCH_NOTE_RE = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})_.+\.md$", re.IGNORECASE)
# These are operational diagnostics, not investment research that belongs in
# the dashboard's research archive.  Keep this list narrow and filename-based
# so the exclusion is reviewable and testable.
_NON_INVESTMENT_RESEARCH_MARKERS = (
    "dashboard",
    "_infra",
    "_rca",
    "worker_recovery",
    "infrastructure",
    "scheduler",
)
_MARKDOWN_H1_RE = re.compile(r"^#\s+(.+?)\s*$")
_JOURNAL_INDEX_ENTRY_RE = re.compile(
    r"^- (?P<date>\d{4}-\d{2}-\d{2})(?: (?P<time>\d{2}:\d{2}))?"
    r"(?: [^\[]+)? \[(?P<tag>[^\]]+)\]\s+(?P<summary>.+)$"
)
_JOURNAL_DECISION_REF_RE = re.compile(
    r"journal/decisions/[0-9A-Za-z_.-]+\.md",
    re.IGNORECASE,
)
_DECISION_FILE_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})(?:_(?P<hhmm>\d{4}))?_(?P<rest>.+)\.md$",
    re.IGNORECASE,
)


def _decision_file_minutes(rest: str, hhmm: str = "") -> tuple[int, str]:
    if hhmm and len(hhmm) == 4 and hhmm.isdigit():
        hour, minute = int(hhmm[:2]), int(hhmm[2:])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour * 60 + minute, "filename_hhmm"
    text = str(rest or "").casefold()
    ranks = (
        (("preopen",), 8 * 60 + 30),
        (("opening", "morning"), 9 * 60 + 30),
        (("midday", "noon"), 12 * 60),
        (("intraday",), 14 * 60),
        (("preclose",), 14 * 60 + 45),
        (("evening", "eod", "close", "final", "weekend"), 21 * 60),
    )
    for markers, minutes in ranks:
        if any(marker in text for marker in markers):
            return minutes, "slot_keyword"
    return 0, "date_only"


def _read_text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _load_json(rel: str) -> Any:
    return json.loads(_read_text(rel))


def _now_local() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_dashboard_module():
    path = ROOT / "scripts" / "dashboard.py"
    spec = importlib.util.spec_from_file_location("kk_dashboard_for_sync_check", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import dashboard module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _norm_task_status(task: dict[str, Any]) -> str:
    raw = str(task.get("status", "") or "").strip().lower()
    if raw in {"in_progress", "in-progress", "running", "active", "进行中"}:
        return "in_progress"
    if raw in {"pending", "planned", "plan", "todo", "待开始", "计划"}:
        return "pending"
    if raw in {"completed", "complete", "done", "closed", "完成", "已完成"}:
        return "completed"
    return "unknown"


def _count_tasks(tasks: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"in_progress": 0, "pending": 0, "completed": 0, "unknown": 0}
    for task in tasks:
        counts[_norm_task_status(task)] += 1
    return counts


def _latest_findings(board: dict[str, Any], limit: int = 5) -> list[dict[str, Any]]:
    rows = board.get("agent_findings") or []
    if not isinstance(rows, list):
        return []

    def key(row: dict[str, Any]) -> str:
        return str(
            row.get("created_at_full")
            or row.get("concluded_at")
            or row.get("created_at")
            or ""
        )

    return sorted([r for r in rows if isinstance(r, dict)], key=key, reverse=True)[:limit]


def _formal_investment_research_notes(notes_dir: Path) -> list[tuple[str, Path]]:
    """Return top-level dated investment notes, excluding operational/RCA notes.

    `research/notes/_scratch` is intentionally not traversed: scratch material
    is not a canonical research archive input.  The same is true of top-level
    filenames containing a narrow, explicit operational/RCA marker above.
    """
    if not notes_dir.is_dir():
        return []

    notes: list[tuple[str, Path]] = []
    for path in notes_dir.glob("*.md"):
        match = _FORMAL_RESEARCH_NOTE_RE.fullmatch(path.name)
        if match is None:
            continue
        try:
            _dt.date.fromisoformat(match.group("date"))
        except ValueError:
            continue
        stem = path.stem.casefold()
        if any(marker in stem for marker in _NON_INVESTMENT_RESEARCH_MARKERS):
            continue
        notes.append((match.group("date"), path))
    return notes


def _research_note_h1(path: Path) -> str:
    """Return the first Markdown H1, or an empty string when a note has none."""
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            match = _MARKDOWN_H1_RE.fullmatch(line)
            if match:
                return match.group(1).strip()
    except OSError:
        return ""
    return ""


def _check_research_archive_freshness(
    rendered: str | None,
    notes_dir: Path,
    errors: list[str],
    details: dict[str, Any],
) -> None:
    """Require the latest canonical investment-research day to reach the archive.

    Freshness is file-level for the newest formal research date.  Every eligible
    top-level note on that date must be visible in the HTML by either its
    canonical relative path or its source Markdown H1.  ``agent_findings`` is a
    legacy compatibility input and is intentionally not used as evidence.
    """
    notes = _formal_investment_research_notes(notes_dir)
    if not notes:
        details["research_archive_freshness"] = {
            "latest_formal_date": None,
            "latest_formal_files": 0,
            "visibility_checked": rendered is not None,
            "visible_files": 0,
            "missing_files": [],
        }
        return

    latest_date = max(date for date, _ in notes)
    latest_notes = [path for date, path in notes if date == latest_date]
    rel_for = lambda path: f"research/notes/{path.name}"
    if rendered is None:
        details["research_archive_freshness"] = {
            "latest_formal_date": latest_date,
            "latest_formal_files": len(latest_notes),
            "visibility_checked": False,
            "visible_files": None,
            "missing_files": [],
        }
        return

    missing: list[Path] = []
    for path in latest_notes:
        relative_path = rel_for(path)
        h1 = _research_note_h1(path)
        if relative_path not in rendered and (not h1 or html.escape(h1, quote=True) not in rendered):
            missing.append(path)
    visible = [path for path in latest_notes if path not in missing]
    details["research_archive_freshness"] = {
        "latest_formal_date": latest_date,
        "latest_formal_files": len(latest_notes),
        "visibility_checked": True,
        "visible_files": len(visible),
        "missing_files": [rel_for(path) for path in missing],
    }

    if missing:
        representatives = "; ".join(rel_for(path) for path in missing[:5])
        errors.append(
            "research archive freshness failure: latest formal investment research "
            f"date {latest_date} has {len(latest_notes)} file(s), but "
            f"rendered archive shows only {len(visible)}; missing: {representatives}"
        )


def _json_file_checks(errors: list[str], warnings: list[str]) -> dict[str, Any]:
    policy: dict[str, Any] | None = None
    policy_path = STATE / "account_truth_policy.json"
    if policy_path.exists():
        try:
            policy = _load_json("state/account_truth_policy.json")
        except Exception as exc:
            errors.append(
                "state/account_truth_policy.json JSON unreadable: "
                f"{type(exc).__name__}: {exc}"
            )
    required = [
        "state/account.json",
        "state/positions.json",
        "state/board.json",
        "state/cio_tasks.json",
        "state/calendar.json",
        "state/calibration.json",
        "state/news_watchlist.json",
    ]
    try:
        internal_mode = internal_ledger_enabled(policy)
    except ValueError as exc:
        errors.append(f"account truth policy invalid: {exc}")
        internal_mode = False
    if not internal_mode:
        required[2:2] = [
            "state/qmt_builtin_readonly_latest.json",
            "state/qmt_bridge/health.json",
        ]
    loaded: dict[str, Any] = {}
    if policy is not None:
        loaded["state/account_truth_policy.json"] = policy
    for rel in required:
        try:
            loaded[rel] = _load_json(rel)
        except Exception as exc:
            errors.append(f"{rel} JSON unreadable: {type(exc).__name__}: {exc}")

    board = loaded.get("state/board.json")
    if isinstance(board, dict):
        for key in ("agent_findings", "decision_log", "research_pipeline", "armed"):
            if key not in board:
                errors.append(f"state/board.json missing key: {key}")
            elif not isinstance(board.get(key), list):
                errors.append(f"state/board.json key is not a list: {key}")
        if not str(board.get("as_of", "")).strip():
            warnings.append("state/board.json has empty as_of")

    tasks = loaded.get("state/cio_tasks.json")
    if isinstance(tasks, dict):
        if not isinstance(tasks.get("tasks"), list):
            errors.append("state/cio_tasks.json tasks is not a list")
        if not str(tasks.get("as_of", "")).strip():
            errors.append("state/cio_tasks.json missing as_of")

    return loaded


def _check_qmt_bridge(
    loaded: dict[str, Any],
    rendered: str | None,
    errors: list[str],
    details: dict[str, Any],
) -> None:
    policy = loaded.get("state/account_truth_policy.json")
    try:
        if internal_ledger_enabled(policy):
            account = loaded.get("state/account.json") or {}
            positions = loaded.get("state/positions.json") or {}
            ledger_meta = account.get("internal_ledger") or {}
            qmt_details = {
                "required": False,
                "sync_enabled": False,
                "status": "NOT_REQUIRED_INTERNAL_LEDGER_ACTIVE",
                "mode": policy.get("mode"),
                "baseline_ref": policy.get("baseline_ref"),
                "decision_ref": policy.get("decision_ref"),
                "account_mode": account.get("account_truth_mode"),
                "positions": len([
                    row for row in positions.get("positions", [])
                    if float(row.get("shares") or 0) > 0
                ]),
                "ordinary_orders": ledger_meta.get("ordinary_orders", "UNKNOWN"),
            }
            details["qmt_builtin_bridge"] = qmt_details
            details["account_truth"] = qmt_details
            if account.get("account_truth_mode") != policy.get("mode"):
                errors.append("canonical account truth mode does not match policy")
            if rendered is not None and "Colin确认+内部账本" not in rendered:
                errors.append("rendered dashboard does not expose internal-ledger account truth")
            return
    except ValueError as exc:
        errors.append(f"account truth policy invalid: {exc}")
        return
    account = loaded.get("state/account.json") or {}
    positions = loaded.get("state/positions.json") or {}
    snapshot = loaded.get("state/qmt_builtin_readonly_latest.json") or {}
    health = loaded.get("state/qmt_bridge/health.json") or {}
    fact = account.get("broker_fact_source") or {}
    last_success = health.get("last_success") or {}
    if not isinstance(last_success, dict):
        last_success = {}
    # Bridge health describes two different facts: the latest processing
    # attempt and the last repository-accepted canonical synchronization.  A
    # rejected incoming snapshot must keep the bridge FAIL_CLOSED, but it must
    # not erase the evidence proving that latest.json and canonical state still
    # agree.  Prefer the current attempt's proof when present; otherwise use
    # the retained last_success proof written by qmt_bridge_worker.
    sync_proof = health if isinstance(health.get("canonical_sync"), dict) else last_success
    canonical_sync = sync_proof.get("canonical_sync") or {}
    snap_positions = {
        str(row.get("stock_code") or ""): int(float(row.get("volume") or 0))
        for row in snapshot.get("positions", [])
        if float(row.get("volume") or 0) > 0
    }
    canonical_positions = {
        str(row.get("symbol") or ""): int(float(row.get("shares") or 0))
        for row in positions.get("positions", [])
        if float(row.get("shares") or 0) > 0
    }
    qmt_details = {
        "source": fact.get("source"),
        "exporter_version": fact.get("exporter_version"),
        "queried_at_bj": fact.get("queried_at_bj"),
        "current_client_ordinary_orders": fact.get("current_client_ordinary_orders"),
        "history_status": fact.get("history_status"),
        "positions_match": snap_positions == canonical_positions,
        "snapshot_schema": snapshot.get("schema"),
        "snapshot_source": snapshot.get("source"),
        "snapshot_exporter_version": snapshot.get("exporter_version"),
        "snapshot_acceptance_status": (snapshot.get("acceptance") or {}).get("status"),
        "health_schema": health.get("schema"),
        "health_source": health.get("source"),
        "health_exporter_version": sync_proof.get("exporter_version"),
        "health_status": health.get("status"),
        "processing_status": health.get("processing_status"),
        "sync_proof": "current_attempt" if sync_proof is health else "last_success",
        "latest_attempt_failure": (health.get("failure") or {}).get("message"),
        "canonical_sync_status": canonical_sync.get("status"),
    }
    details["qmt_builtin_bridge"] = qmt_details
    if fact.get("source") != QMT_SOURCE:
        errors.append("canonical account broker fact source is not full QMT built-in query-only API")
    exporter_version = str(fact.get("exporter_version") or "")
    if exporter_version not in SUPPORTED_QMT_EXPORTER_VERSIONS:
        errors.append(
            "canonical account is not synchronized from a supported full-QMT exporter: "
            f"{exporter_version or 'MISSING'}"
        )
    if snapshot.get("schema") != QMT_SNAPSHOT_SCHEMA:
        errors.append("accepted full-QMT snapshot schema is unsupported")
    if snapshot.get("source") != QMT_SOURCE:
        errors.append("accepted snapshot source is not full QMT built-in query-only API")
    snapshot_version = str(snapshot.get("exporter_version") or "")
    if snapshot_version not in SUPPORTED_QMT_EXPORTER_VERSIONS:
        errors.append(
            "accepted snapshot uses an unsupported full-QMT exporter: "
            f"{snapshot_version or 'MISSING'}"
        )
    if (snapshot.get("acceptance") or {}).get("status") != "ACCEPTED":
        errors.append("full-QMT latest snapshot is not repository-accepted")
    if health.get("schema") != QMT_HEALTH_SCHEMA:
        errors.append("full-QMT bridge health schema is unsupported")
    if health.get("source") != QMT_SOURCE:
        errors.append("full-QMT bridge health source is invalid")
    health_version = str(sync_proof.get("exporter_version") or "")
    if health_version not in SUPPORTED_QMT_EXPORTER_VERSIONS:
        errors.append(
            "full-QMT bridge health reports an unsupported exporter: "
            f"{health_version or 'MISSING'}"
        )
    if len({exporter_version, snapshot_version, health_version}) != 1:
        errors.append("canonical account, accepted snapshot, and bridge health exporter versions differ")
    if canonical_sync.get("status") not in QMT_CANONICAL_SYNC_STATUSES:
        errors.append("full-QMT bridge health does not prove canonical synchronization")
    fact_time = str(fact.get("queried_at_bj") or "")[:19].replace("T", " ")
    snapshot_time = str(snapshot.get("queried_at_bj") or "")[:19].replace("T", " ")
    health_time = str(sync_proof.get("queried_at_bj") or "")[:19].replace("T", " ")
    sync_time = str(canonical_sync.get("queried_at_bj") or "")[:19].replace("T", " ")
    if not fact_time or len({fact_time, snapshot_time, health_time, sync_time}) != 1:
        errors.append("canonical account, accepted snapshot, and bridge sync timestamps differ")
    if not qmt_details["positions_match"]:
        errors.append("full-QMT and canonical position code/quantity sets differ")
    if rendered is not None:
        expected_source = (
            "账户/持仓事实源</b> 完整QMT内置只读 "
            f"{html.escape(exporter_version, quote=True)}"
        )
        if expected_source not in rendered:
            errors.append("rendered dashboard does not expose full-QMT broker fact source")
        if "当前客户端可见普通委托" not in rendered:
            errors.append("rendered dashboard omits current-client ordinary-order scope")


def _check_journal_dates(
    loaded: dict[str, Any],
    errors: list[str],
    warnings: list[str],
) -> None:
    """Check live task freshness while treating board.json as a legacy mirror."""
    try:
        lines = _read_text("journal/INDEX.md").splitlines()
    except Exception as exc:
        warnings.append(f"journal/INDEX.md unreadable: {type(exc).__name__}: {exc}")
        return
    dates = []
    for line in lines:
        line = line.strip()
        if line.startswith("- ") and len(line) >= 12:
            maybe = line[2:12]
            try:
                _dt.date.fromisoformat(maybe)
            except Exception:
                continue
            dates.append(maybe)
    if not dates:
        return
    latest_date = max(dates)
    board_asof = str((loaded.get("state/board.json") or {}).get("as_of", "") or "")
    tasks_asof = str((loaded.get("state/cio_tasks.json") or {}).get("as_of", "") or "")
    if board_asof[:10] and board_asof[:10] < latest_date:
        warnings.append(
            f"legacy state/board.json as_of {board_asof!r} is older than latest journal "
            f"date {latest_date}; formal research and decisions are checked from their "
            "canonical filesystem indexes"
        )
    if tasks_asof[:10] and tasks_asof[:10] < latest_date:
        errors.append(
            f"state/cio_tasks.json as_of {tasks_asof!r} is older than latest journal date {latest_date}"
        )


def _latest_indexed_journal_decision() -> dict[str, str] | None:
    try:
        lines = _read_text("journal/INDEX.md").splitlines()
    except Exception:
        return None
    entries: list[dict[str, str]] = []
    for line in lines:
        match = _JOURNAL_INDEX_ENTRY_RE.fullmatch(line.strip())
        if match is None:
            continue
        refs = _JOURNAL_DECISION_REF_RE.findall(match.group("summary"))
        if not refs:
            continue
        ref = refs[0].replace("\\", "/")
        time_text = match.group("time") or "00:00"
        path = ROOT / ref
        entries.append({
            "date": match.group("date"),
            "created_at_full": f"{match.group('date')} {time_text}:00",
            "ref": ref,
            "title": _research_note_h1(path) or match.group("tag").strip(),
            "exists": "true" if path.is_file() else "false",
            "source": "journal_index",
            "precision": "datetime" if match.group("time") else "date_only",
        })
    decision_dir = ROOT / "journal" / "decisions"
    if decision_dir.is_dir():
        for path in decision_dir.glob("*.md"):
            match = _DECISION_FILE_RE.fullmatch(path.name)
            if match is None:
                continue
            minutes, precision = _decision_file_minutes(
                match.group("rest"), match.group("hhmm") or ""
            )
            hour, minute = divmod(minutes, 60)
            ref = path.relative_to(ROOT).as_posix()
            entries.append({
                "date": match.group("date"),
                "created_at_full": (
                    f"{match.group('date')} {hour:02d}:{minute:02d}:00"
                ),
                "ref": ref,
                "title": _research_note_h1(path) or path.stem,
                "exists": "true",
                "source": "journal_filesystem",
                "precision": precision,
            })
    if not entries:
        return None
    return max(entries, key=lambda item: item["created_at_full"])


def _check_latest_journal_decision_visibility(
    rendered: str | None,
    errors: list[str],
    details: dict[str, Any],
) -> None:
    latest = _latest_indexed_journal_decision()
    if latest is None:
        details["latest_journal_decision"] = None
        return
    exists = latest["exists"] == "true"
    visible = None
    if rendered is not None:
        title = latest["title"]
        visible = bool(
            latest["ref"] in rendered
            or (title and html.escape(title, quote=True) in rendered)
        )
    details["latest_journal_decision"] = {
        "date": latest["date"],
        "ref": latest["ref"],
        "title": latest["title"],
        "file_exists": exists,
        "visibility_checked": rendered is not None,
        "visible": visible,
        "source": latest.get("source"),
        "precision": latest.get("precision"),
    }
    if not exists:
        errors.append(
            f"latest indexed journal decision file is missing: {latest['ref']}"
        )
    elif rendered is not None and not visible:
        errors.append(
            "latest indexed journal decision is not visible in rendered dashboard: "
            f"{latest['ref']}"
        )


def run_check(render_html: bool = True) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    details: dict[str, Any] = {}

    loaded = _json_file_checks(errors, warnings)
    _check_journal_dates(loaded, errors, warnings)

    try:
        dashboard = _load_dashboard_module()
    except Exception as exc:
        errors.append(f"dashboard.py import failed: {type(exc).__name__}: {exc}")
        dashboard = None

    inbox_counts = {
        "URGENT": 0, "DECISION": 0, "FUTURE": 0, "EXTERNAL": 0,
        "RESOLVED": 0, "FYI": 0, "ARCHIVE": 0,
    }
    if dashboard is not None:
        try:
            inbox = dashboard.parse_inbox(_read_text("state/INBOX.md"))
            terminal = dashboard.classify_inbox(
                _read_text("state/INBOX.md"), root=ROOT
            )
            blockers = terminal.get("blocking", [])
            inbox_counts = {
                "URGENT": sum(1 for item in blockers if item.get("section") == "URGENT"),
                "DECISION": sum(1 for item in blockers if item.get("section") == "DECISION"),
                "FUTURE": len(terminal.get("future", [])),
                "EXTERNAL": len(terminal.get("external", [])),
                "RESOLVED": len(terminal.get("resolved", [])),
                "FYI": len(inbox.get("FYI", [])),
                "ARCHIVE": len(inbox.get("ARCHIVE", [])),
            }
            for section in ("URGENT", "DECISION"):
                ghosts = [
                    x for x in inbox.get(section, [])
                    if str(x).strip().lower() in {"(无)", "无", "(none)", "none"}
                ]
                if ghosts:
                    errors.append(f"INBOX {section} placeholder counted as real item: {ghosts}")
        except Exception as exc:
            errors.append(f"dashboard.parse_inbox failed: {type(exc).__name__}: {exc}")

    tasks_payload = loaded.get("state/cio_tasks.json") or {}
    tasks = tasks_payload.get("tasks", []) if isinstance(tasks_payload, dict) else []
    task_counts = _count_tasks(tasks if isinstance(tasks, list) else [])

    details["inbox_counts"] = inbox_counts
    details["task_counts"] = task_counts
    details["board_as_of"] = (loaded.get("state/board.json") or {}).get("as_of", "")
    details["tasks_as_of"] = (loaded.get("state/cio_tasks.json") or {}).get("as_of", "")

    rendered: str | None = None
    if render_html and dashboard is not None:
        try:
            rendered = dashboard.render()
        except Exception as exc:
            errors.append(f"dashboard.render failed: {type(exc).__name__}: {exc}")
            rendered = None

        if rendered:
            inbox_meta = (
                "URGENT {} · 未处理 {} · 未来 {} · 外部 {} · 已处理 {} · "
                "LOG {} · Archive {} · 任务 {}"
            ).format(
                inbox_counts.get("URGENT", 0),
                inbox_counts.get("DECISION", 0),
                inbox_counts.get("FUTURE", 0),
                inbox_counts.get("EXTERNAL", 0),
                inbox_counts.get("RESOLVED", 0),
                inbox_counts.get("FYI", 0),
                inbox_counts.get("ARCHIVE", 0),
                sum(task_counts.values()),
            )
            if inbox_meta not in rendered:
                errors.append(f"rendered INBOX meta mismatch; expected {inbox_meta!r}")

            task_meta = "{} 进 · {} 待 · {} 完".format(
                task_counts["in_progress"],
                task_counts["pending"],
                task_counts["completed"],
            )
            if task_meta not in rendered:
                errors.append(f"rendered CIO task counts mismatch; expected {task_meta!r}")

            if "<li>(无)</li>" in rendered or ">- (无)<" in rendered:
                errors.append("rendered dashboard still exposes an empty INBOX placeholder as content")

            board = loaded.get("state/board.json") or {}
            missing_topics: list[str] = []
            for row in _latest_findings(board, limit=5):
                topic = str(row.get("topic") or row.get("title") or row.get("subject") or "").strip()
                if topic and html.escape(topic, quote=True) not in rendered:
                    missing_topics.append(topic)
            if missing_topics:
                warnings.append(
                    "latest legacy board agent_findings not visible in rendered research archive: "
                    + "; ".join(missing_topics[:3])
                )
            if _latest_findings(board, limit=1) and "Findings:" not in rendered:
                warnings.append("research archive rendered without any Findings: blocks")

    _check_research_archive_freshness(
        rendered,
        ROOT / "research" / "notes",
        errors,
        details,
    )
    _check_latest_journal_decision_visibility(rendered, errors, details)
    _check_qmt_bridge(loaded, rendered, errors, details)

    status = "OK" if not errors else "FAIL"
    return {
        "as_of": _now_local(),
        "status": status,
        "errors": errors,
        "warnings": warnings,
        "details": details,
    }


def write_health(result: dict[str, Any]) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    HEALTH_PATH.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write-health", action="store_true", help="write state/dashboard_health.json")
    ap.add_argument("--no-render", action="store_true", help="skip expensive dashboard.render() checks")
    ap.add_argument("--quiet", action="store_true", help="print one-line status only")
    args = ap.parse_args()

    result = run_check(render_html=not args.no_render)
    if args.write_health:
        write_health(result)

    if args.quiet:
        print(f"DASHBOARD_SYNC_{result['status']}")
    else:
        print(f"DASHBOARD_SYNC_{result['status']} as_of={result['as_of']}")
        details = result.get("details", {})
        print("  inbox_counts:", details.get("inbox_counts"))
        print("  task_counts:", details.get("task_counts"))
        print("  board_as_of:", details.get("board_as_of") or "-")
        print("  tasks_as_of:", details.get("tasks_as_of") or "-")
        freshness = details.get("research_archive_freshness") or {}
        print("  latest_formal_research_date:", freshness.get("latest_formal_date") or "-")
        if freshness.get("visibility_checked"):
            print("  latest_formal_research_render_coverage:", "{}/{}".format(
                freshness.get("visible_files", 0), freshness.get("latest_formal_files", 0)
            ))
        else:
            print("  latest_formal_research_render_coverage: skipped (--no-render)")
        for warning in result.get("warnings", []):
            print("  WARNING:", warning)
        for error in result.get("errors", []):
            print("  ERROR:", error)

    return 0 if result["status"] == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
