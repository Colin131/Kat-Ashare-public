#!/usr/bin/env python3
"""Structured terminal-state parsing and validation for ``state/INBOX.md``.

The Markdown file remains the human-readable evidence log.  A CIO may attach
one machine-readable HTML comment immediately after an URGENT/待决策 bullet::

    <!-- KAT-INBOX-TERMINAL {"status":"CIO_RESOLVED", ...} -->

Comments are invisible in rendered Markdown, preserve the original evidence,
and let the final-publication gate distinguish unresolved work from resolved or
explicitly non-blocking follow-up work.  This module never writes INBOX.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any


SCHEMA_VERSION = "inbox-terminal-gate-v1"
COMMENT_MARKER = "KAT-INBOX-TERMINAL"
BJ = timezone(timedelta(hours=8))

STATUS_CIO_RESOLVED = "CIO_RESOLVED"
STATUS_TRACK_FUTURE = "TRACK_FUTURE"
STATUS_WAIT_EXTERNAL = "WAIT_EXTERNAL_NONBLOCKING"
STATUS_UNRESOLVED = "UNRESOLVED_BLOCKING"
TERMINAL_STATUSES = frozenset(
    {
        STATUS_CIO_RESOLVED,
        STATUS_TRACK_FUTURE,
        STATUS_WAIT_EXTERNAL,
        STATUS_UNRESOLVED,
    }
)

_COMMENT_RE = re.compile(
    r"<!--\s*" + re.escape(COMMENT_MARKER) + r"\s+(\{.*?\})\s*-->",
    re.IGNORECASE,
)
_EMPTY_MARKERS = {
    "(无)", "无", "(none)", "none", "(empty)", "empty", "nil", "n/a", "na",
    "暂无", "没有",
}
_CANONICAL_RESOLUTION_PREFIXES = (
    "journal/decisions/",
    "state/research_publications/",
    "state/cio_capital_competition/",
    "state/calendar.json",
    "state/calibration.json",
    "ledger/cash_events.json",
)


def _entry_sha256(section: str, body: str) -> str:
    payload = f"{section}\n{body.strip()}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _section_for_heading(line: str) -> str | None:
    if line.startswith("## URGENT"):
        return "URGENT"
    if line.startswith("## 待决策"):
        return "DECISION"
    if line.startswith("## FYI"):
        return "FYI"
    if line.startswith("## Archive") or line.startswith("## 归档"):
        return "ARCHIVE"
    return None


def _parse_comment(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    match = _COMMENT_RE.search(raw)
    if match is None:
        return None, None
    try:
        value = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        return None, f"terminal comment is not valid JSON: {exc}"
    if not isinstance(value, dict):
        return None, "terminal comment JSON root must be an object"
    return value, None


def parse_inbox_entries(text: str) -> list[dict[str, Any]]:
    """Parse bullets and an immediately attached structured terminal comment.

    Existing one-line Markdown remains valid.  Only URGENT and 待决策 entries
    need a terminal classification; FYI and Archive are returned for rendering
    but never become final-publication blockers.
    """

    entries: list[dict[str, Any]] = []
    section: str | None = None
    last_entry: dict[str, Any] | None = None
    for line_number, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        if line.startswith("## "):
            section = _section_for_heading(line)
            last_entry = None
            continue
        if section and line.startswith("- "):
            raw_entry = line[2:].strip()
            inline_terminal, inline_error = _parse_comment(raw_entry)
            body = _COMMENT_RE.sub("", raw_entry).strip()
            if body.casefold() in _EMPTY_MARKERS:
                last_entry = None
                continue
            entry = {
                "section": section,
                "body": body,
                "line": line_number,
                "entry_sha256": _entry_sha256(section, body),
                "terminal": inline_terminal,
                "terminal_error": inline_error,
            }
            entries.append(entry)
            last_entry = entry
            continue
        if last_entry is not None and COMMENT_MARKER.casefold() in line.casefold():
            terminal, error = _parse_comment(line)
            if last_entry.get("terminal") is not None or last_entry.get("terminal_error"):
                last_entry["terminal_error"] = "multiple terminal comments attached to one entry"
            else:
                last_entry["terminal"] = terminal
                last_entry["terminal_error"] = error
            continue
        if line.strip():
            last_entry = None
    return entries


def _required_text(mapping: dict[str, Any], key: str, errors: list[str]) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{key} must be a non-empty string")
        return ""
    return value.strip()


def _parse_classified_at(value: Any, errors: list[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        errors.append("classified_at_bj must be a non-empty ISO timestamp")
        return ""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        errors.append("classified_at_bj must be a valid ISO timestamp")
        return ""
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(hours=8):
        errors.append("classified_at_bj must use Beijing UTC+08:00")
        return ""
    return parsed.isoformat()


def _repo_ref(root: Path, value: str, errors: list[str]) -> str:
    normalized = value.strip().replace("\\", "/")
    if not normalized.startswith(_CANONICAL_RESOLUTION_PREFIXES):
        errors.append("canonical_ref is outside the allowed canonical conclusion paths")
        return normalized
    path = (root / normalized).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        errors.append("canonical_ref escapes repository root")
        return normalized
    if not path.is_file():
        errors.append("canonical_ref does not exist")
    return normalized


def normalize_terminal(
    entry: dict[str, Any],
    *,
    root: Path,
) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    if entry.get("terminal_error"):
        errors.append(str(entry["terminal_error"]))
    terminal = entry.get("terminal")
    if terminal is None:
        errors.append("missing terminal classification")
        return None, errors
    if not isinstance(terminal, dict):
        errors.append("terminal classification must be an object")
        return None, errors

    status = terminal.get("status")
    if status not in TERMINAL_STATUSES:
        errors.append("status must be one of " + ", ".join(sorted(TERMINAL_STATUSES)))
        return None, errors
    owner = _required_text(terminal, "owner", errors)
    classified_at_bj = _parse_classified_at(terminal.get("classified_at_bj"), errors)
    normalized: dict[str, Any] = {
        "status": status,
        "owner": owner,
        "classified_at_bj": classified_at_bj,
    }

    if status == STATUS_CIO_RESOLVED:
        canonical_ref = _required_text(terminal, "canonical_ref", errors)
        normalized["canonical_ref"] = _repo_ref(root, canonical_ref, errors) if canonical_ref else ""
        normalized["resolution"] = _required_text(terminal, "resolution", errors)
    elif status == STATUS_TRACK_FUTURE:
        next_review_date = _required_text(terminal, "next_review_date", errors)
        if next_review_date:
            try:
                date.fromisoformat(next_review_date)
            except ValueError:
                errors.append("next_review_date must be YYYY-MM-DD")
        normalized.update(
            {
                "next_review_date": next_review_date,
                "reason": _required_text(terminal, "reason", errors),
                "research_blocking": terminal.get("research_blocking"),
            }
        )
        if terminal.get("research_blocking") is not False:
            errors.append("TRACK_FUTURE.research_blocking must be false")
    elif status == STATUS_WAIT_EXTERNAL:
        normalized.update(
            {
                "waiting_for": _required_text(terminal, "waiting_for", errors),
                "non_blocking_reason": _required_text(terminal, "non_blocking_reason", errors),
                "research_blocking": terminal.get("research_blocking"),
            }
        )
        if terminal.get("research_blocking") is not False:
            errors.append("WAIT_EXTERNAL_NONBLOCKING.research_blocking must be false")
    else:
        normalized.update(
            {
                "blocking_reason": _required_text(terminal, "blocking_reason", errors),
                "next_action": _required_text(terminal, "next_action", errors),
            }
        )

    if entry.get("section") == "URGENT" and status not in {
        STATUS_CIO_RESOLVED,
        STATUS_UNRESOLVED,
    }:
        errors.append("URGENT entries cannot be downgraded to a non-blocking terminal status")
    return normalized, errors


def classify_inbox(text: str, *, root: Path) -> dict[str, Any]:
    groups = {
        "blocking": [],
        "future": [],
        "external": [],
        "resolved": [],
        "fyi": [],
        "archive": [],
    }
    for entry in parse_inbox_entries(text):
        if entry["section"] == "FYI":
            groups["fyi"].append(entry)
            continue
        if entry["section"] == "ARCHIVE":
            groups["archive"].append(entry)
            continue
        normalized, errors = normalize_terminal(entry, root=root)
        enriched = dict(entry)
        enriched["terminal_normalized"] = normalized
        enriched["classification_errors"] = errors
        if errors or normalized is None or normalized["status"] == STATUS_UNRESOLVED:
            groups["blocking"].append(enriched)
        elif normalized["status"] == STATUS_TRACK_FUTURE:
            groups["future"].append(enriched)
        elif normalized["status"] == STATUS_WAIT_EXTERNAL:
            groups["external"].append(enriched)
        else:
            groups["resolved"].append(enriched)
    return groups


def build_terminal_gate(
    inbox_path: Path,
    *,
    root: Path,
    evaluated_at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = root.resolve()
    inbox_path = inbox_path.resolve()
    try:
        inbox_path.relative_to(root)
    except ValueError as exc:
        raise ValueError("INBOX must stay inside repository root") from exc
    if not inbox_path.is_file():
        raise ValueError("INBOX terminal gate requires state/INBOX.md")
    try:
        raw_bytes = inbox_path.read_bytes()
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"INBOX is not valid UTF-8: {exc}") from exc
    now = evaluated_at_bj or datetime.now(BJ)
    if now.tzinfo is None or now.utcoffset() != timedelta(hours=8):
        raise ValueError("evaluated_at_bj must use Beijing UTC+08:00")

    groups = classify_inbox(raw, root=root)
    relevant = groups["blocking"] + groups["future"] + groups["external"] + groups["resolved"]
    snapshot = []
    for entry in sorted(relevant, key=lambda item: (item["line"], item["entry_sha256"])):
        snapshot.append(
            {
                "section": entry["section"],
                "entry_sha256": entry["entry_sha256"],
                "status": (
                    (entry.get("terminal_normalized") or {}).get("status")
                    or "UNCLASSIFIED"
                ),
                "terminal": entry.get("terminal_normalized"),
                "errors": list(entry.get("classification_errors") or []),
            }
        )
    counts = {
        "total_attention": len(relevant),
        "blocking": len(groups["blocking"]),
        "future": len(groups["future"]),
        "external": len(groups["external"]),
        "resolved": len(groups["resolved"]),
        "fyi": len(groups["fyi"]),
    }
    payload = {
        "schema_version": SCHEMA_VERSION,
        "status": "PASS" if counts["blocking"] == 0 else "BLOCKED",
        "evaluated_at_bj": now.isoformat(),
        "inbox_ref": inbox_path.relative_to(root).as_posix(),
        "inbox_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "counts": counts,
        "attention_entries": snapshot,
        "claim_boundary": (
            "仅验证URGENT/待决策条目具有机器可读终态，且发布时没有真实未处理或未分类条目；"
            "不替代CIO业务分类，也不把等待外部事实伪造成已完成。"
        ),
    }
    if payload["status"] != "PASS":
        detail = "; ".join(
            f"line {entry['line']}: {', '.join(entry.get('classification_errors') or ['UNRESOLVED_BLOCKING'])}"
            for entry in groups["blocking"][:8]
        )
        raise ValueError(
            f"INBOX terminal gate blocked: {counts['blocking']} attention item(s); {detail}"
        )
    return payload


def validate_recorded_gate(value: Any) -> dict[str, Any]:
    """Validate the issuance-time attestation embedded in a v2 receipt."""

    if not isinstance(value, dict):
        raise ValueError("final receipt.inbox_terminal_gate must be an object")
    if value.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"inbox terminal gate schema must be {SCHEMA_VERSION}")
    if value.get("status") != "PASS":
        raise ValueError("recorded inbox terminal gate must be PASS")
    counts = value.get("counts")
    if not isinstance(counts, dict):
        raise ValueError("recorded inbox terminal gate counts must be an object")
    for key in ("total_attention", "blocking", "future", "external", "resolved", "fyi"):
        item = counts.get(key)
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError(f"recorded inbox terminal gate counts.{key} must be non-negative")
    if counts["blocking"] != 0:
        raise ValueError("recorded inbox terminal gate cannot contain blockers")
    entries = value.get("attention_entries")
    if not isinstance(entries, list) or len(entries) != counts["total_attention"]:
        raise ValueError("recorded inbox terminal gate entry count mismatch")
    expected_nonblocking = counts["future"] + counts["external"] + counts["resolved"]
    if counts["total_attention"] != expected_nonblocking:
        raise ValueError("recorded inbox terminal gate category counts do not reconcile")
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"recorded inbox terminal gate entry[{index}] must be an object")
        if entry.get("status") not in {
            STATUS_CIO_RESOLVED,
            STATUS_TRACK_FUTURE,
            STATUS_WAIT_EXTERNAL,
        }:
            raise ValueError(f"recorded inbox terminal gate entry[{index}] is not terminal")
        digest = entry.get("entry_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"recorded inbox terminal gate entry[{index}] hash is invalid")
        if entry.get("errors") not in ([], None):
            raise ValueError(f"recorded inbox terminal gate entry[{index}] contains errors")
    return value
