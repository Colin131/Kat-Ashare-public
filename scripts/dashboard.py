#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""dashboard.py - KAT-Ashare CIO desk board (Chinese UI).

Renders the FILESYSTEM TRUTH (state/*.json, ledger/predictions.csv, state/board.json)
as a single-page web board. No external CDN, no JS framework, air-gapped safe.
The board holds NO data of its own — it reflects the files.

Phase 2a: Full design token system applied. Static layout (no JS interactions).
Phase 2b: Inline vanilla JS — INBOX tab switching, Decision Wall filter+pagination,
          Research Archive filter chips + sort toggle, Catalyst Timeline hover tooltips.

Run:   python scripts/dashboard.py
Port:  KAT_ASHARE_DASHBOARD_PORT (default 8766)
Open:  http://localhost:8766
"""
import json, csv, sys, io, datetime, pathlib, re, time, threading, socket, math, os
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from inbox_terminal import (
        STATUS_CIO_RESOLVED,
        STATUS_TRACK_FUTURE,
        STATUS_WAIT_EXTERNAL,
        classify_inbox,
    )
except ImportError:  # Loaded as scripts.dashboard from repository root.
    from scripts.inbox_terminal import (
        STATUS_CIO_RESOLVED,
        STATUS_TRACK_FUTURE,
        STATUS_WAIT_EXTERNAL,
        classify_inbox,
    )

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("KAT_ASHARE_DASHBOARD_PORT", "8766"))
# SVG uses system font stack (no CDN)
SVGFONT = "'Segoe UI','PingFang SC','Microsoft YaHei',Roboto,Helvetica,Arial,sans-serif"


def rj(rel, default=None):
    p = ROOT / rel
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default if default is not None else {}


def rcsv(rel):
    p = ROOT / rel
    try:
        return list(csv.DictReader(p.read_text(encoding="utf-8").splitlines()))
    except Exception:
        return []


def rtxt(rel):
    p = ROOT / rel
    try:
        return p.read_text(encoding="utf-8")
    except Exception:
        return ""


_FORMAL_RESEARCH_NOTE_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})(?:_(?P<time>\d{4}))?(?:_.+)?\.md$",
    re.IGNORECASE,
)
_FORMAL_RESEARCH_EXCLUDE_MARKERS = (
    "dashboard", "infra", "infrastructure", "root_cause", "rca",
    "worker_recovery", "scheduler",
)
_REMOVED_ETF_LANE_UI_LABELS = (
    "行业ETF表达层",
    "外围被动ETF研究层",
)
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


def _decision_file_minutes(rest, hhmm=""):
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


def _first_h1_title(path):
    """Return the first H1 from a formal note without interpreting its content."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                title = line.strip()
                if title.startswith("# "):
                    return title[2:].strip()
    except (OSError, UnicodeDecodeError):
        pass
    return ""


def _formal_research_note_entries():
    """Build read-only archive rows from top-level date-named research notes.

    A note's existence, filename timestamp, H1 title and relative path are the
    only facts surfaced here.  No research conclusion, author, or disposition
    is inferred by the dashboard.
    """
    notes_dir = ROOT / "research" / "notes"
    try:
        candidates = sorted(notes_dir.glob("*.md"))
    except OSError:
        return []

    entries = []
    for path in candidates:
        match = _FORMAL_RESEARCH_NOTE_RE.match(path.name)
        if not match:
            continue
        slug = path.stem.lower()
        if any(marker in slug for marker in _FORMAL_RESEARCH_EXCLUDE_MARKERS):
            continue

        date_text = match.group("date")
        raw_time = match.group("time") or ""
        created_at_full = "{} 00:00:00".format(date_text)
        precision = "date_only"
        if raw_time:
            hour, minute = int(raw_time[:2]), int(raw_time[2:4])
            if hour < 24 and minute < 60:
                created_at_full = "{} {}:{}:00".format(
                    date_text, raw_time[:2], raw_time[2:4]
                )
                precision = "filename_time"
        if precision == "date_only":
            # A date-only filename can use its creation/update time only when
            # that local calendar date agrees with the research date.  This
            # avoids a later edit moving an older note into a newer session.
            try:
                modified = datetime.datetime.fromtimestamp(path.stat().st_mtime)
                if modified.date().isoformat() == date_text:
                    created_at_full = modified.strftime("%Y-%m-%d %H:%M:%S")
                    precision = "file_mtime"
            except OSError:
                pass

        title = _first_h1_title(path)
        if not title:
            title = re.sub(
                r"^\d{4}-\d{2}-\d{2}(?:_\d{4,6})?_?", "", path.stem
            ).replace("_", " ").strip() or path.stem
        relative_path = path.relative_to(ROOT).as_posix()
        entries.append({
            "title": title,
            "topic": title,
            "created_at_full": created_at_full,
            "created_at_precision": precision,
            "source_label": "正式研究文件",
            "source_path": relative_path,
            "archive_source": "formal_research_file",
        })
    return entries


def _archive_path_key(entry):
    for field in ("source_path", "path", "research_path", "file", "ref"):
        value = str(entry.get(field, "") or "").strip().replace("\\", "/")
        if not value:
            continue
        lowered = value.lower()
        marker = "research/notes/"
        if marker in lowered:
            return lowered[lowered.index(marker):]
    return ""


def _archive_title_key(entry):
    title = entry.get("title") or entry.get("subject") or entry.get("topic") or ""
    normalized = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(title).lower())
    return normalized


def _merged_research_archive_entries(legacy_findings):
    """Merge formal notes with legacy board findings, preferring exact duplicates."""
    formal_entries = _formal_research_note_entries()
    formal_paths = {_archive_path_key(item) for item in formal_entries}
    formal_paths.discard("")
    formal_titles = {_archive_title_key(item) for item in formal_entries}
    formal_titles.discard("")

    merged = list(formal_entries)
    for finding in legacy_findings or []:
        if not isinstance(finding, dict):
            continue
        path_key = _archive_path_key(finding)
        title_key = _archive_title_key(finding)
        if path_key and path_key in formal_paths:
            continue
        if title_key and title_key in formal_titles:
            continue
        merged.append(finding)

    visible = [
        item for item in merged
        if not any(
            label in str(
                item.get("title")
                or item.get("subject")
                or item.get("topic")
                or ""
            )
            for label in _REMOVED_ETF_LANE_UI_LABELS
        )
    ]
    return sorted(
        visible,
        key=lambda item: (
            item.get("created_at_full", "")
            or item.get("created_at", "")
            or item.get("date", "")
        ),
        reverse=True,
    )


def _journal_index_decision_entries():
    """Build decision-log rows from explicit journal decision references.

    ``journal/INDEX.md`` is the maintained high-signal decision index.  The
    historical ``state/board.json`` log stopped being updated routinely, so it
    is retained only as a compatibility supplement.  This parser surfaces only
    entries that explicitly reference ``journal/decisions/*.md`` and does not
    infer an investment verdict from prose.
    """
    entries = []
    for line in rtxt("journal/INDEX.md").splitlines():
        match = _JOURNAL_INDEX_ENTRY_RE.fullmatch(line.strip())
        if match is None:
            continue
        refs = _JOURNAL_DECISION_REF_RE.findall(match.group("summary"))
        if not refs:
            continue

        ref = refs[0].replace("\\", "/")
        title = _first_h1_title(ROOT / ref) or match.group("tag").strip()
        time_text = match.group("time") or "00:00"
        precision = "datetime" if match.group("time") else "date_only"
        entries.append({
            "id": "journal-index-{}".format(pathlib.PurePosixPath(ref).stem),
            "date": "{} {}".format(match.group("date"), time_text),
            "subject": title,
            "verdict": match.group("tag").strip(),
            "reason": match.group("summary").strip(),
            "ref": ref,
            "source_path": ref,
            "created_at_full": "{} {}:00".format(match.group("date"), time_text),
            "created_at_precision": precision,
            "decision_source": "journal_index",
        })
    return entries


def _filesystem_decision_entries():
    """Discover current decision artifacts even when journal/INDEX.md lags.

    Current filenames are date-prefixed but do not always carry HHMM.  In that
    case a narrow slot keyword rank orders same-day display without inventing a
    factual timestamp; ``created_at_precision`` records that limitation.
    """
    entries = []
    decision_dir = ROOT / "journal" / "decisions"
    if not decision_dir.is_dir():
        return entries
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
            "id": "journal-file-{}".format(path.stem),
            "date": "{} {:02d}:{:02d}".format(match.group("date"), hour, minute),
            "subject": _first_h1_title(path) or path.stem,
            "verdict": "FORMAL_DECISION",
            "reason": "正式决策文件：{}".format(ref),
            "ref": ref,
            "source_path": ref,
            "created_at_full": "{} {:02d}:{:02d}:00".format(
                match.group("date"), hour, minute
            ),
            "created_at_precision": precision,
            "decision_source": "journal_filesystem",
        })
    return entries


def _decision_ref_key(entry):
    for field in ("ref", "source_path", "path", "file"):
        value = str(entry.get(field, "") or "").strip().replace("\\", "/")
        match = _JOURNAL_DECISION_REF_RE.search(value)
        if match:
            return match.group(0).lower()
    return ""


def _merged_decision_log_entries(legacy_decisions):
    """Prefer indexed decisions, then add current files missing from the index."""
    indexed = _journal_index_decision_entries()
    filesystem = _filesystem_decision_entries()
    current_refs = {_decision_ref_key(item) for item in indexed}
    current_refs.discard("")
    merged = list(indexed)
    for decision in filesystem:
        ref_key = _decision_ref_key(decision)
        if ref_key and ref_key in current_refs:
            continue
        merged.append(decision)
        if ref_key:
            current_refs.add(ref_key)
    for decision in legacy_decisions or []:
        if not isinstance(decision, dict):
            continue
        ref_key = _decision_ref_key(decision)
        if ref_key and ref_key in current_refs:
            continue
        merged.append(decision)
    return sorted(
        merged,
        key=lambda item: (
            item.get("created_at_full", "")
            or item.get("date", "")
        ),
        reverse=True,
    )


_ETF_LANE_TERMINAL_STATUSES = {
    "ETF_CLOSED",
    "ZERO_ETF_CANDIDATE_WITH_REASON",
}
_OFFSHORE_ETF_LANE_TERMINAL_STATUSES = {
    "OFFSHORE_ETF_CLOSED",
    "ZERO_OFFSHORE_ETF_CANDIDATE_WITH_REASON",
}
_OFFSHORE_ETF_LANE_START_DATE = datetime.date(2026, 8, 24)


def _markdown_etf_routes(path):
    """Read an explicit ETF routing table from a Markdown artifact, if present."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []

    aliases = {
        "industry": {"行业", "行业假设", "industry", "sector"},
        "primary_etf": {"主etf", "主要etf", "primary_etf", "main_etf"},
        "full_cost_expected_return_pct": {
            "全成本期望回报", "全成本期望回报%", "full_cost_expected_return_pct",
        },
        "final_status": {"最终状态", "终态", "final_status"},
    }

    def cells(line):
        return [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]

    for index, line in enumerate(lines[:-1]):
        if "|" not in line or "|" not in lines[index + 1]:
            continue
        headers = [re.sub(r"\s+", "", cell).lower() for cell in cells(line)]
        separator = cells(lines[index + 1])
        if not separator or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator):
            continue
        columns = {}
        for field, names in aliases.items():
            for position, header in enumerate(headers):
                if header in names:
                    columns[field] = position
                    break
        if len(columns) != len(aliases):
            continue

        routes = []
        for row_line in lines[index + 2:]:
            if "|" not in row_line:
                break
            row = cells(row_line)
            if len(row) < len(headers):
                continue
            route = {field: row[position] for field, position in columns.items()}
            if any(route.values()):
                routes.append(route)
        return routes
    return []


def _structured_etf_routes(closure, lane):
    """Return explicitly structured ETF routes without inferring missing facts."""
    sources = [lane]
    artifact = lane.get("artifact") if isinstance(lane, dict) else None
    if isinstance(artifact, dict):
        sources.append(artifact)
    elif isinstance(artifact, str) and artifact.lower().endswith((".json", ".md")):
        candidate = (ROOT / artifact).resolve()
        try:
            candidate.relative_to(ROOT.resolve())
        except (ValueError, OSError):
            candidate = None
        if candidate is not None and candidate.is_file():
            if artifact.lower().endswith(".json"):
                artifact_data = rj(artifact, {})
                if isinstance(artifact_data, dict):
                    sources.append(artifact_data)
            else:
                sources.append({"routing": _markdown_etf_routes(candidate)})

    artifacts = closure.get("artifacts", {}) if isinstance(closure, dict) else {}
    closure_artifact = (
        artifacts.get("etf_expression_lane") if isinstance(artifacts, dict) else None
    )
    if isinstance(closure_artifact, dict):
        sources.append(closure_artifact)
    elif isinstance(closure_artifact, str) and closure_artifact.lower().endswith((".json", ".md")):
        candidate = (ROOT / closure_artifact).resolve()
        try:
            candidate.relative_to(ROOT.resolve())
        except (ValueError, OSError):
            candidate = None
        if candidate is not None and candidate.is_file():
            if closure_artifact.lower().endswith(".json"):
                artifact_data = rj(closure_artifact, {})
                if isinstance(artifact_data, dict):
                    sources.append(artifact_data)
            else:
                sources.append({"routing": _markdown_etf_routes(candidate)})

    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("routing", "routes", "sector_routing", "industry_routing"):
            rows = source.get(key)
            if isinstance(rows, list):
                normalized = [row for row in rows if isinstance(row, dict)]
                if normalized:
                    return normalized
    return []


def _etf_expression_snapshot(as_of_date):
    """Normalize one day's read-only research closure for dashboard display."""
    date_text = str(as_of_date or "").strip()
    rel = "state/research_closure/{}.json".format(date_text)
    closure = rj(rel, {})
    closure = closure if isinstance(closure, dict) else {}
    lane = closure.get("etf_expression_lane")
    lane_present = isinstance(lane, dict)
    lane = lane if lane_present else {}
    gate_status = str(closure.get("gate_status") or "").strip()
    lane_status = str(lane.get("status") or "").strip()

    if not closure:
        display_status = "当日closure缺失/无ETF层"
    elif not lane_present:
        display_status = "旧schema/无ETF层"
    else:
        display_status = lane_status or "ETF层状态缺失"

    reopened = gate_status == "REOPENED_ETF_ROUTE_PENDING"
    unclosed = (
        reopened
        or not lane_present
        or lane_status == "ETF_DATA_PENDING"
        or lane_status not in _ETF_LANE_TERMINAL_STATUSES
    )
    return {
        "date": date_text,
        "closure_present": bool(closure),
        "gate_status": gate_status or "未提供",
        "status": display_status,
        "unclosed": unclosed,
        "source_beta_candidates": lane.get("source_beta_candidates"),
        "sector_hypotheses": lane.get("sector_hypotheses"),
        "mapped_etf_candidates": lane.get("mapped_etf_candidates"),
        "underwritten_etfs": lane.get("underwritten_etfs"),
        "new_inquiry_completed": lane.get("new_inquiry_completed"),
        "missing_fields": lane.get("missing_fields"),
        "owner": lane.get("owner"),
        "next_fetch": lane.get("next_fetch"),
        "last_available_date": lane.get("last_available_date"),
        "artifact": lane.get("artifact"),
        "routes": _structured_etf_routes(closure, lane),
    }


def _display_field(value):
    """Keep canonical zeroes visible and mark absent values without fabrication."""
    if value is None or value == "":
        return "未提供"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    return str(value)


def _render_etf_expression_card(snapshot):
    unclosed = bool(snapshot.get("unclosed"))
    state_label = "研究未闭环" if unclosed else "ETF表达层已闭环"
    severity_class = "etf-lane-unclosed" if unclosed else "etf-lane-closed"
    pill_class = "pill-block" if unclosed else "pill-done"
    tick_class = "tick-red" if unclosed else "tick-green"

    metric_fields = (
        ("Beta来源股票数", "source_beta_candidates"),
        ("行业假设数", "sector_hypotheses"),
        ("映射ETF数", "mapped_etf_candidates"),
        ("已承保ETF数", "underwritten_etfs"),
        ("新质询数", "new_inquiry_completed"),
    )
    metric_html = "".join(
        '<div class="etf-lane-metric"><span>{}</span><strong class="mono">{}</strong></div>'.format(
            e(label), e(_display_field(snapshot.get(key)))
        )
        for label, key in metric_fields
    )

    missing = snapshot.get("missing_fields")
    if isinstance(missing, list):
        missing_text = "、".join(str(item) for item in missing if item not in (None, ""))
        missing_text = missing_text or "无"
    else:
        missing_text = _display_field(missing)

    routes = snapshot.get("routes") or []
    route_rows = ""
    for route in routes:
        industry = (
            route.get("industry") or route.get("sector")
            or route.get("sector_name") or route.get("hypothesis")
        )
        primary_etf = (
            route.get("primary_etf") or route.get("main_etf")
            or route.get("etf") or route.get("etf_symbol")
        )
        if isinstance(primary_etf, dict):
            etf_name = primary_etf.get("name")
            etf_symbol = primary_etf.get("symbol") or primary_etf.get("code")
            primary_etf = " ".join(
                str(item) for item in (etf_name, etf_symbol) if item not in (None, "")
            ) or None
        expected_return = route.get("full_cost_expected_return_pct")
        if expected_return is None:
            expected_return = route.get("expected_return_pct")
        if expected_return is None:
            expected_return = route.get("final_expected_return_pct")
        if expected_return in (None, ""):
            expected_return_text = "未提供"
        else:
            expected_return_text = str(expected_return)
            if not expected_return_text.endswith("%"):
                expected_return_text += "%"
        final_status = route.get("final_status") or route.get("status")
        route_rows += (
            '<div class="etf-route-row">'
            '<span>{industry}</span><span class="mono">{etf}</span>'
            '<span class="mono">{expected}</span><span class="mono">{status}</span>'
            '</div>'
        ).format(
            industry=e(_display_field(industry)),
            etf=e(_display_field(primary_etf)),
            expected=e(expected_return_text),
            status=e(_display_field(final_status)),
        )
    routes_html = ""
    if route_rows:
        routes_html = (
            '<div class="etf-route-table" aria-label="行业ETF逐项路由">'
            '<div class="etf-route-head"><span>行业</span><span>主ETF</span>'
            '<span>全成本期望回报</span><span>最终状态</span></div>'
            + route_rows + '</div>'
        )

    detail_rows = (
        '<div class="etf-lane-detail"><span>缺失字段</span><strong>{missing}</strong></div>'
        '<div class="etf-lane-detail"><span>owner</span><strong class="mono">{owner}</strong></div>'
        '<div class="etf-lane-detail etf-lane-detail-wide"><span>next_fetch</span><strong>{next_fetch}</strong></div>'
    ).format(
        missing=e(missing_text),
        owner=e(_display_field(snapshot.get("owner"))),
        next_fetch=e(_display_field(snapshot.get("next_fetch"))),
    )
    if snapshot.get("last_available_date") not in (None, ""):
        detail_rows += (
            '<div class="etf-lane-detail etf-lane-detail-wide">'
            '<span>最后可得数据</span><strong>{}</strong></div>'
        ).format(e(snapshot.get("last_available_date")))

    return (
        '<section class="card etf-lane-card {severity}" aria-label="行业ETF表达层">'
        '<div class="card-hd"><span class="tick {tick}"></span>'
        '<span class="card-label">行业ETF表达层</span>'
        '<span class="pill {pill}">{state}</span>'
        '<span class="card-meta">{date} · gate {gate}</span></div>'
        '<div class="etf-lane-banner"><strong>{state}</strong>'
        '<span>ETF层总状态 <b class="mono">{status}</b></span></div>'
        '<div class="etf-lane-metrics">{metrics}</div>'
        '<div class="etf-lane-details">{details}</div>'
        '{routes}'
        '</section>'
    ).format(
        severity=severity_class,
        tick=tick_class,
        pill=pill_class,
        state=e(state_label),
        date=e(snapshot.get("date") or "未提供"),
        gate=e(snapshot.get("gate_status") or "未提供"),
        status=e(snapshot.get("status") or "未提供"),
        metrics=metric_html,
        details=detail_rows,
        routes=routes_html,
    )


def _offshore_etf_snapshot(as_of_date):
    """Normalize the independent passive offshore ETF research lane."""
    date_text = str(as_of_date or "").strip()
    try:
        applicable = datetime.date.fromisoformat(date_text) >= _OFFSHORE_ETF_LANE_START_DATE
    except ValueError:
        applicable = False
    closure = rj("state/research_closure/{}.json".format(date_text), {})
    closure = closure if isinstance(closure, dict) else {}
    lane = closure.get("offshore_etf_lane")
    lane_present = isinstance(lane, dict)
    lane = lane if lane_present else {}
    status = str(lane.get("status") or "").strip()
    if not applicable:
        display_status = "启用前历史日"
    elif not closure:
        display_status = "当日closure缺失/无外围ETF层"
    elif not lane_present:
        display_status = "缺少外围被动ETF层"
    else:
        display_status = status or "外围ETF层状态缺失"
    unclosed = applicable and (
        not lane_present
        or status == "OFFSHORE_ETF_DATA_PENDING"
        or status not in _OFFSHORE_ETF_LANE_TERMINAL_STATUSES
    )
    return {
        "date": date_text,
        "applicable": applicable,
        "status": display_status,
        "unclosed": unclosed,
        "universe_count": lane.get("universe_count"),
        "regional_hypotheses": lane.get("regional_hypotheses"),
        "mapped_etf_candidates": lane.get("mapped_etf_candidates"),
        "underwritten_etfs": lane.get("underwritten_etfs"),
        "new_inquiry_completed": lane.get("new_inquiry_completed"),
        "excluded_active_funds": lane.get("excluded_active_funds"),
        "missing_fields": lane.get("missing_fields"),
        "next_fetch": lane.get("next_fetch"),
        "regional_routing": lane.get("regional_routing") or [],
    }


def _render_offshore_etf_card(snapshot):
    unclosed = bool(snapshot.get("unclosed"))
    state_label = "研究未闭环" if unclosed else "外围被动ETF层已闭环"
    severity_class = "etf-lane-unclosed" if unclosed else "etf-lane-closed"
    pill_class = "pill-block" if unclosed else "pill-done"
    tick_class = "tick-red" if unclosed else "tick-green"
    metric_fields = (
        ("被动外围ETF池", "universe_count"),
        ("地区/指数假设", "regional_hypotheses"),
        ("映射ETF数", "mapped_etf_candidates"),
        ("已承保ETF数", "underwritten_etfs"),
        ("新质询数", "new_inquiry_completed"),
        ("排除主动基金", "excluded_active_funds"),
    )
    metrics = "".join(
        '<div class="etf-lane-metric"><span>{}</span><strong class="mono">{}</strong></div>'.format(
            e(label), e(_display_field(snapshot.get(key)))
        )
        for label, key in metric_fields
    )
    route_rows = ""
    for route in snapshot.get("regional_routing") or []:
        if not isinstance(route, dict):
            continue
        primary = route.get("primary_etf") or route.get("etf")
        if isinstance(primary, dict):
            primary = " ".join(
                str(value) for value in (primary.get("name"), primary.get("symbol"))
                if value not in (None, "")
            )
        route_rows += (
            '<div class="etf-route-row"><span>{}</span><span class="mono">{}</span>'
            '<span class="mono">{}</span><span class="mono">{}</span></div>'
        ).format(
            e(_display_field(route.get("region_or_index"))),
            e(_display_field(primary)),
            e(_display_field(route.get("expected_return_pct"))),
            e(_display_field(route.get("final_status") or route.get("terminal_status"))),
        )
    routes = ""
    if route_rows:
        routes = (
            '<div class="etf-route-table" aria-label="外围被动ETF逐项路由">'
            '<div class="etf-route-head"><span>地区/指数</span><span>主ETF</span>'
            '<span>全成本期望回报</span><span>最终状态</span></div>'
            + route_rows + '</div>'
        )
    return (
        '<section class="card etf-lane-card {severity}" aria-label="外围被动ETF研究层">'
        '<div class="card-hd"><span class="tick {tick}"></span>'
        '<span class="card-label">外围被动ETF研究层</span>'
        '<span class="pill {pill}">{state}</span><span class="card-meta">{date}</span></div>'
        '<div class="etf-lane-banner"><strong>{state}</strong>'
        '<span>总状态 <b class="mono">{status}</b></span></div>'
        '<div class="etf-lane-metrics">{metrics}</div>'
        '<div class="etf-lane-details">'
        '<div class="etf-lane-detail etf-lane-detail-wide"><span>缺失字段</span><strong>{missing}</strong></div>'
        '<div class="etf-lane-detail etf-lane-detail-wide"><span>next_fetch</span><strong>{next_fetch}</strong></div>'
        '</div>{routes}</section>'
    ).format(
        severity=severity_class,
        tick=tick_class,
        pill=pill_class,
        state=e(state_label),
        date=e(snapshot.get("date") or "未提供"),
        status=e(snapshot.get("status") or "未提供"),
        metrics=metrics,
        missing=e(_display_field(snapshot.get("missing_fields"))),
        next_fetch=e(_display_field(snapshot.get("next_fetch"))),
        routes=routes,
    )


# ─── LIVE PRICE CACHE (online source route + marks.csv fallback) ──────────────
# HTTP render is deliberately network-free. A daemon refreshes all requested
# A-share symbols through Tencent -> mootdx -> Tushare and atomically swaps cache.
_PRICE_CACHE = {}
_RAW_PREVIOUS_CLOSE_CACHE = {}
_RAW_PREVIOUS_CLOSE_ATTEMPTS = {}
_PRICE_CACHE_LOCK = threading.Lock()
_REQUESTED_QUOTE_SYMBOLS = set()
_QUOTE_REFRESH_THREAD = None
_QUOTE_REFRESH_STOP = threading.Event()
_QUOTE_REFRESH_WAKE = threading.Event()
_QUOTE_FIRST_ATTEMPT_DONE = threading.Event()
_TENCENT_CLIENT = None
_MOOTDX_CLIENT = None
_TUSHARE_CLIENT = None
_PRICE_MODE = os.environ.get(
    "KAT_ASHARE_DASHBOARD_PRICE_MODE", "auto"
).strip().lower()
_TUSHARE_UPSTREAM = os.environ.get(
    "KAT_ASHARE_DASHBOARD_TUSHARE_UPSTREAM", "sina"
).strip().lower() or "sina"
_TUSHARE_OPEN_REFRESH_SECS = max(
    10, int(os.environ.get("KAT_ASHARE_DASHBOARD_TUSHARE_OPEN_SECS", "15"))
)
_TUSHARE_CLOSED_REFRESH_SECS = max(
    60, int(os.environ.get("KAT_ASHARE_DASHBOARD_TUSHARE_CLOSED_SECS", "300"))
)
_TUSHARE_CACHE_MAX_AGE_SECS = max(
    _TUSHARE_OPEN_REFRESH_SECS * 4,
    int(os.environ.get("KAT_ASHARE_DASHBOARD_TUSHARE_MAX_AGE_SECS", "180")),
)
_QUOTE_REFRESH_STATUS = {
    "enabled": _PRICE_MODE not in {"marks", "offline", "disabled", "none"},
    "mode": _PRICE_MODE,
    "provider": "ashare_quote_route",
    "upstream": "tencent,mootdx,tushare",
    "last_attempt_bj": None,
    "last_success_bj": None,
    "last_error": None,
    "last_error_type": None,
    "last_error_category": None,
    "last_error_endpoint": None,
    "last_rows": 0,
    "last_complete_success_bj": None,
    "last_source_rows": {},
    "last_provider_errors": {},
    "last_missing_symbols": [],
}


def _parse_bj_observation_time(value):
    text = str(value or "").strip()
    if not text:
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?)", text)
    if match:
        candidate = "{}T{}".format(match.group(1), match.group(2))
        try:
            return datetime.datetime.fromisoformat(candidate).replace(
                tzinfo=datetime.timezone(datetime.timedelta(hours=8))
            )
        except ValueError:
            return None
    parsed = _dt_to_bj(_parse_dt(text))
    return parsed


def _market_state_status_from_text(text):
    if re.search(
        r"A股(?:市场)?(?:今日|当天|本日)?(?:为|是)?(?:休市|闭市|非交易日)"
        r"|(?:今日|当天|本日|周[一二三四五六日天]).{0,12}"
        r"A股(?:市场)?(?:休市|闭市|非交易日)",
        text,
    ):
        return False
    if re.search(
        r"A股(?:市场)?(?:今日|当天|本日)?(?:为|是)?"
        r"(?:正常交易日|交易日|正常交易|正常开市|开市日)"
        r"|(?:今日|当天|本日).{0,12}A股(?:市场)?(?:为|是)?"
        r"(?:正常交易日|交易日|正常交易|正常开市|开市日)",
        text,
    ):
        return True
    return None


def _ashare_day_is_open(day):
    if day.weekday() >= 5:
        return False
    report = ROOT / "state" / "market_state" / (day.isoformat() + ".md")
    if report.exists():
        try:
            status = _market_state_status_from_text(
                report.read_text(encoding="utf-8")[:5000]
            )
            if status is not None:
                return status
        except OSError:
            pass
    return True


def _market_state_day_status(day):
    """Return True/False only when the filesystem proves an A-share day status."""
    if day.weekday() >= 5:
        return False
    report = ROOT / "state" / "market_state" / (day.isoformat() + ".md")
    if not report.is_file():
        return None
    try:
        head = report.read_text(encoding="utf-8")[:8000]
    except OSError:
        return None
    return _market_state_status_from_text(head)


def _previous_confirmed_ashare_trading_day(day, max_lookback_days=16):
    """Find the latest prior open day, failing closed on an unknown weekday."""
    for offset in range(1, max_lookback_days + 1):
        candidate = day - datetime.timedelta(days=offset)
        status = _market_state_day_status(candidate)
        if status is True:
            return candidate
        if status is None:
            return None
    return None


def _quote_freshness(quote_dt, now_bj=None):
    now_bj = now_bj or _bj_now()
    if quote_dt is None:
        return {"stale": True, "price_status": "UNKNOWN_TIMESTAMP", "market_status": "UNKNOWN", "age_min": None}
    quote_dt = quote_dt.astimezone(now_bj.tzinfo)
    future_seconds = (quote_dt - now_bj).total_seconds()
    if future_seconds > 30:
        return {
            "stale": True,
            "price_status": "FUTURE_TIMESTAMP",
            "market_status": "INVALID_OBSERVATION_TIME",
            "age_min": None,
        }
    age_min = max(0, int((now_bj - quote_dt).total_seconds() // 60))
    today_open = _ashare_day_is_open(now_bj.date())
    minute = now_bj.hour * 60 + now_bj.minute
    quote_minute = quote_dt.hour * 60 + quote_dt.minute
    valid_close_time = 14 * 60 + 55 <= quote_minute <= 15 * 60 + 10
    if not today_open:
        previous_open_day = _previous_confirmed_ashare_trading_day(now_bj.date())
        status = "CLOSED_NON_TRADING_DAY"
        valid_close = valid_close_time and quote_dt.date() == previous_open_day
        return {"stale": not valid_close, "price_status": "LAST_TRADING_DAY_CLOSE" if valid_close else "CROSS_TRADING_DAY_STALE", "market_status": status, "age_min": age_min}
    if minute < 9 * 60 + 30 and quote_dt.date() != now_bj.date():
        previous_open_day = _previous_confirmed_ashare_trading_day(now_bj.date())
        valid_close = valid_close_time and quote_dt.date() == previous_open_day
        return {"stale": not valid_close, "price_status": "PREOPEN_REFERENCE" if valid_close else "CROSS_TRADING_DAY_STALE", "market_status": "PRE_OPEN", "age_min": age_min}
    if quote_dt.date() != now_bj.date():
        return {"stale": True, "price_status": "CROSS_TRADING_DAY_STALE", "market_status": "TRADING_DAY", "age_min": age_min}
    if minute >= 15 * 60:
        valid_close = valid_close_time
        return {"stale": not valid_close, "price_status": "OFFICIAL_CLOSE_ANCHOR" if valid_close else "INTRADAY_OBSERVATION_STALE", "market_status": "POST_CLOSE", "age_min": age_min}
    if 11 * 60 + 30 <= minute < 13 * 60:
        valid_lunch = quote_minute >= 11 * 60 + 25
        return {"stale": not valid_lunch, "price_status": "LUNCH_BREAK_ANCHOR" if valid_lunch else "INTRADAY_OBSERVATION_STALE", "market_status": "LUNCH_BREAK", "age_min": age_min}
    in_session = (9 * 60 + 30 <= minute < 11 * 60 + 30) or (13 * 60 <= minute < 15 * 60)
    if in_session:
        return {"stale": age_min > 5, "price_status": "TRADING_SESSION_LIVE" if age_min <= 5 else "TRADING_SESSION_STALE", "market_status": "TRADING_SESSION", "age_min": age_min}
    return {"stale": False, "price_status": "PREOPEN_REFERENCE", "market_status": "PRE_OPEN", "age_min": age_min}


def _quote_record_freshness(quote, now_bj=None):
    """Classify a normalized quote without confusing vendor update time with price age.

    Sina's Tushare realtime endpoint may report a vendor update time such as
    16:23 for a trading day's final quote. An explicit trade_date plus a fresh
    fetch can therefore prove the official-close anchor after close or the next
    pre-open. These exceptions remain unavailable during continuous trading.
    """
    now_bj = now_bj or _bj_now()
    freshness = _quote_freshness(
        _parse_bj_observation_time((quote or {}).get("as_of")), now_bj
    )
    provider = str((quote or {}).get("provider") or "").strip().lower()
    trade_date = _quote_session_date((quote or {}).get("trade_date"))
    fetched_at = _parse_bj_observation_time((quote or {}).get("fetched_at"))
    minute = now_bj.hour * 60 + now_bj.minute
    fetched_after_close = (
        fetched_at is not None
        and fetched_at.date() == now_bj.date()
        and fetched_at.hour * 60 + fetched_at.minute >= 15 * 60
    )
    fetched_today = fetched_at is not None and fetched_at.date() == now_bj.date()
    previous_open_day = (
        _previous_confirmed_ashare_trading_day(now_bj.date())
        if minute < 9 * 60 + 30 else None
    )
    if (
        provider in {"tushare", "tencent", "mootdx"}
        and _ashare_day_is_open(now_bj.date())
        and minute < 9 * 60 + 30
        and trade_date == previous_open_day
        and fetched_today
    ):
        freshness.update({
            "stale": False,
            "price_status": "PREOPEN_REFERENCE",
            "market_status": "PRE_OPEN",
        })
    if (
        provider in {"tushare", "tencent", "mootdx"}
        and _ashare_day_is_open(now_bj.date())
        and minute >= 15 * 60
        and trade_date == now_bj.date()
        and fetched_after_close
    ):
        freshness.update({
            "stale": False,
            "price_status": "OFFICIAL_CLOSE_ANCHOR",
            "market_status": "POST_CLOSE",
        })
    return freshness


def _read_marks_fallback(symbol, now_ts):
    """Read ledger/marks.csv, return last entry for symbol. Returns
    (price, age_minutes, as_of_iso) or (None, None, None) if absent.
    """
    rows = rcsv("ledger/marks.csv")
    matches = [r for r in rows if r.get("symbol", "").strip().upper() == symbol.upper()]
    if not matches:
        return None, None, None
    last = matches[-1]
    try:
        px = float(last.get("price_cny") or last.get("price_usd") or last.get("price") or 0)
    except Exception:
        return None, None, None
    if px <= 0:
        return None, None, None
    ts_str = (last.get("ts") or "").strip()
    # marks.csv timestamps are local naive ISO (UTC-ish BJ format observed:
    # '2026-06-27T04:00'). Treat as naive UTC for age estimate — drift OK for
    # stale-bucket coarseness.
    dt = _parse_bj_observation_time(ts_str)
    freshness = _quote_freshness(dt)
    return px, freshness, ts_str


def _marks_fallback_live_dict(symbol, now_ts):
    position_ref = _position_reference_live_dict(symbol)
    if position_ref is not None:
        return position_ref
    px, freshness, ts_str = _read_marks_fallback(symbol, now_ts)
    if px is None:
        return {
            "price": None, "change_pct": None,
            "as_of": "—", "source": "none_no_data",
            "stale": True, "age_min": None,
            "price_status": "NO_DATA", "market_status": "UNKNOWN",
            "degradation_reason": "NO_QUOTE_OR_MARK",
        }
    age_min = freshness["age_min"]
    if not freshness["stale"]:
        src = "marks_csv_official_anchor"
    elif age_min is not None and age_min <= 60:
        src = "marks_csv_fresh"
    else:
        src = "marks_csv_stale_{}".format(age_min if age_min is not None else "?")
    return {
        "price": px, "change_pct": None,
        "as_of": ts_str, "source": src,
        "stale": freshness["stale"], "age_min": age_min,
        "price_status": freshness["price_status"],
        "market_status": freshness["market_status"],
        "degradation_reason": "TUSHARE_REFRESH_UNAVAILABLE_USING_FILESYSTEM_MARK",
    }


def _position_reference_live_dict(symbol):
    """Use a same-day reconciled position close before stale ledger marks.

    The dashboard remains network-free on render. After the A-share close,
    positions.json carries the official close reconciled by the CIO workflow.
    That value is a valid close reference even if a newly-added symbol has not
    reached the background Tushare cache yet.
    """
    positions = rj("state/positions.json", {"positions": []})
    target = str(symbol or "").strip().upper()
    for position in positions.get("positions", []):
        if str(position.get("symbol") or "").strip().upper() != target:
            continue
        price = _quote_float(position.get("current_reference_price"))
        as_of = str(position.get("current_reference_date") or "").strip()
        if price is None or price <= 0 or not as_of:
            return None
        parsed = _parse_bj_observation_time(as_of)
        if parsed is None:
            return None
        now_bj = _bj_now()
        freshness = _quote_freshness(parsed, now_bj)
        if freshness["stale"] or freshness["price_status"] not in {
            "OFFICIAL_CLOSE_ANCHOR",
            "PREOPEN_REFERENCE",
            "LAST_TRADING_DAY_CLOSE",
        }:
            return None
        return {
            "price": price,
            "change_pct": None,
            "as_of": as_of,
            "source": "position_reference_official_close",
            "stale": freshness["stale"],
            "age_min": freshness["age_min"],
            "price_status": freshness["price_status"],
            "market_status": freshness["market_status"],
            "degradation_reason": "TUSHARE_REFRESH_UNAVAILABLE_USING_CANONICAL_POSITION_REFERENCE",
        }
    return None


def _bj_now():
    return datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))
    )


def _quote_float(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except Exception:
        return None


def _quote_session_date(value):
    if isinstance(value, datetime.date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    parsed = _dt_to_bj(_parse_dt(text))
    return parsed.date() if parsed else None


def _quote_as_of(date_value, time_value):
    date_text = re.sub(r"\D", "", str(date_value or ""))
    time_text = str(time_value or "").strip()
    if len(date_text) == 8:
        day = "{}-{}-{}".format(date_text[:4], date_text[4:6], date_text[6:8])
        if re.fullmatch(r"\d{2}:\d{2}", time_text):
            time_text += ":00"
        if re.fullmatch(r"\d{2}:\d{2}:\d{2}", time_text):
            return "{}T{}+08:00".format(day, time_text)
        return "{}T00:00:00+08:00".format(day)
    return _bj_now().isoformat(timespec="seconds")


def _data_router_clients():
    global _TENCENT_CLIENT, _MOOTDX_CLIENT, _TUSHARE_CLIENT
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from data.ashare_router import MootdxClient, TencentClient, TushareClient
    if _TENCENT_CLIENT is None:
        _TENCENT_CLIENT = TencentClient()
    if _MOOTDX_CLIENT is None:
        _MOOTDX_CLIENT = MootdxClient()
    if _TUSHARE_CLIENT is None:
        _TUSHARE_CLIENT = TushareClient()
    return _TENCENT_CLIENT, _MOOTDX_CLIENT, _TUSHARE_CLIENT


def _get_tushare_client():
    return _data_router_clients()[2]


def _frame_records(frame):
    if frame is None or getattr(frame, "empty", True):
        return []
    return frame.to_dict(orient="records")


def _row_value(row, *names):
    for name in names:
        if name in row and row.get(name) not in (None, ""):
            return row.get(name)
    return None


def _normalize_quote_frame(frame, source, provider, upstream):
    fetched_at = _bj_now().isoformat(timespec="seconds")
    out = {}
    for raw_row in _frame_records(frame):
        row = {str(k).upper(): v for k, v in raw_row.items()}
        symbol = str(_row_value(row, "TS_CODE") or "").strip().upper()
        if not symbol:
            code = str(_row_value(row, "CODE") or "").strip()
            if re.fullmatch(r"\d{6}", code):
                exchange = "SH" if code.startswith(("5", "6", "9")) else (
                    "BJ" if code.startswith(("4", "8")) else "SZ"
                )
                symbol = "{}.{}".format(code, exchange)
        price = _quote_float(_row_value(row, "PRICE", "LAST", "CLOSE"))
        if not symbol or price is None or price <= 0:
            continue
        prev_close = _quote_float(_row_value(
            row, "PRE_CLOSE", "LAST_CLOSE", "PRE_CLOSE_PRICE", "YESTERDAY_CLOSE"
        ))
        change_pct = _quote_float(_row_value(row, "CHANGE_PCT", "PCT_CHANGE"))
        if change_pct is None and prev_close is not None and prev_close > 0:
            change_pct = (price / prev_close - 1.0) * 100.0
        date_value = _row_value(row, "DATE", "TRADE_DATE")
        time_value = _row_value(row, "TIME", "SERVERTIME", "DATETIME")
        vendor_as_of = _quote_as_of(date_value, time_value)
        trade_date = _quote_session_date(date_value) or _quote_session_date(vendor_as_of)
        as_of = vendor_as_of
        parsed_vendor_as_of = _parse_bj_observation_time(vendor_as_of)
        now_bj = _bj_now()
        if (
            trade_date == now_bj.date()
            and now_bj.hour * 60 + now_bj.minute >= 15 * 60
            and parsed_vendor_as_of is not None
            and parsed_vendor_as_of.hour * 60 + parsed_vendor_as_of.minute > 15 * 60 + 10
        ):
            # Tencent/Sina may publish the final close again with a vendor update
            # time after 15:10. Preserve that metadata separately; ``as_of`` is
            # the market observation time and must not pretend the market traded.
            as_of = "{}T15:00:00+08:00".format(trade_date.isoformat())
        quote = {
            "price": price,
            "change_pct": change_pct,
            "prev_close": prev_close,
            "trade_date": trade_date.isoformat() if trade_date else None,
            "open": _quote_float(_row_value(row, "OPEN")),
            "high": _quote_float(_row_value(row, "HIGH")),
            "low": _quote_float(_row_value(row, "LOW")),
            "volume": _quote_float(_row_value(row, "VOLUME", "VOL")),
            "amount": _quote_float(_row_value(row, "AMOUNT", "TURNOVER")),
            "name": str(_row_value(row, "NAME") or "").strip(),
            "as_of": as_of,
            "vendor_as_of": vendor_as_of if vendor_as_of != as_of else None,
            "fetched_at": fetched_at,
            "source": source,
            "provider": provider,
            "upstream": upstream,
            "degradation_reason": None,
        }
        quote.update(_quote_record_freshness(quote))
        out[symbol] = quote
    return out


def _fetch_tencent_batch(symbols):
    client = _data_router_clients()[0]
    return _normalize_quote_frame(
        client.quotes(symbols), "tencent_realtime", "tencent", "qt.gtimg.cn"
    )


def _fetch_mootdx_batch(symbols):
    client = _data_router_clients()[1]
    if not client.available:
        raise RuntimeError("mootdx package is not installed")
    return _normalize_quote_frame(
        client.quotes(symbols), "mootdx_online", "mootdx", "TDX_TCP"
    )


def _fetch_tushare_batch(symbols):
    """Return normalized quotes from one Tushare realtime_quote batch."""
    normalized_symbols = sorted({
        str(symbol or "").strip().upper() for symbol in symbols if symbol
    })
    if not normalized_symbols:
        return {}
    client = _get_tushare_client()
    if not client.available:
        raise RuntimeError("TUSHARE_TOKEN is not available")
    frame = client.realtime_quote(normalized_symbols, src=_TUSHARE_UPSTREAM)
    if frame is None or frame.empty:
        raise RuntimeError("Tushare realtime_quote returned no rows")

    out = _normalize_quote_frame(
        frame,
        "tushare_realtime_quote_{}".format(_TUSHARE_UPSTREAM),
        "tushare",
        _TUSHARE_UPSTREAM,
    )
    if not out:
        raise RuntimeError("Tushare realtime_quote rows contained no valid prices")
    return out


def _extract_previous_actual_closes(frames, symbols, session_date):
    """Select the last unadjusted official close strictly before a quote session."""
    wanted = {str(symbol or "").strip().upper() for symbol in symbols if symbol}
    selected = {}
    for frame in frames:
        for raw_row in _frame_records(frame):
            row = {str(k).upper(): v for k, v in raw_row.items()}
            symbol = str(_row_value(row, "TS_CODE") or "").strip().upper()
            trade_date = _quote_session_date(_row_value(row, "TRADE_DATE", "DATE"))
            close = _positive_number(_row_value(row, "CLOSE"))
            if (
                symbol not in wanted
                or trade_date is None
                or trade_date >= session_date
                or close is None
            ):
                continue
            current = selected.get(symbol)
            if current is None or trade_date > current[0]:
                selected[symbol] = (trade_date, close)
    return {
        symbol: {
            "previous_actual_close": close,
            "previous_actual_close_date": trade_date.isoformat(),
            "previous_actual_close_source": "tushare_unadjusted_daily_close",
        }
        for symbol, (trade_date, close) in selected.items()
    }


def _fetch_tushare_previous_actual_closes(symbols, session_date):
    """Fetch raw prior closes for the daemon cache; never called by render()."""
    normalized = sorted({
        str(symbol or "").strip().upper() for symbol in symbols if symbol
    })
    if not normalized:
        return {}
    client = _get_tushare_client()
    if not client.available:
        raise RuntimeError("TUSHARE_TOKEN is not available")
    start_date = (session_date - datetime.timedelta(days=16)).strftime("%Y%m%d")
    end_date = (session_date - datetime.timedelta(days=1)).strftime("%Y%m%d")
    kwargs = {
        "ts_code": ",".join(normalized),
        "start_date": start_date,
        "end_date": end_date,
        "fields": "ts_code,trade_date,close",
    }
    frames = []
    errors = []
    try:
        frames.append(client.query("daily", **kwargs))
    except Exception as exc:
        errors.append(exc)
    result = _extract_previous_actual_closes(frames, normalized, session_date)
    # ``fund_daily`` does not reliably accept a mixed comma-separated symbol
    # list. Query only unresolved codes one by one; this runs once per symbol
    # and session in the background daemon, never on the HTTP render path.
    for symbol in (item for item in normalized if item not in result):
        fund_kwargs = dict(kwargs)
        fund_kwargs["ts_code"] = symbol
        try:
            fund_frame = client.query("fund_daily", **fund_kwargs)
        except Exception as exc:
            errors.append(exc)
            continue
        result.update(
            _extract_previous_actual_closes([fund_frame], [symbol], session_date)
        )
    if not result and errors:
        raise errors[0]
    return result


def _refresh_previous_actual_close_cache(symbols, quotes):
    """Best-effort daemon enrichment with rate-limited Tushare raw closes."""
    session_dates = [
        _quote_session_date(quote.get("trade_date") or quote.get("as_of"))
        for quote in (quotes or {}).values()
        if isinstance(quote, dict)
    ]
    session_dates = [value for value in session_dates if value is not None]
    if not session_dates:
        return
    session_date = max(set(session_dates), key=session_dates.count)
    now = time.time()
    needed = []
    with _PRICE_CACHE_LOCK:
        for raw_symbol in symbols:
            symbol = str(raw_symbol or "").strip().upper()
            key = (symbol, session_date.isoformat())
            if not symbol or key in _RAW_PREVIOUS_CLOSE_CACHE:
                continue
            if now - _RAW_PREVIOUS_CLOSE_ATTEMPTS.get(key, 0.0) < 300:
                continue
            _RAW_PREVIOUS_CLOSE_ATTEMPTS[key] = now
            needed.append(symbol)
    if not needed:
        return
    try:
        fetched = _fetch_tushare_previous_actual_closes(needed, session_date)
    except Exception:
        return
    with _PRICE_CACHE_LOCK:
        for symbol, fields in fetched.items():
            key = (symbol, session_date.isoformat())
            _RAW_PREVIOUS_CLOSE_CACHE[key] = dict(fields)
            cached = _PRICE_CACHE.get(symbol)
            if cached is None:
                continue
            quote, fetched_epoch = cached
            quote_session = _quote_session_date(
                (quote or {}).get("trade_date") or (quote or {}).get("as_of")
            )
            if quote_session == session_date:
                enriched = dict(quote or {})
                enriched.update(fields)
                _PRICE_CACHE[symbol] = (enriched, fetched_epoch)


def _fetch_online_quote_route(symbols, fetchers=None):
    normalized = sorted({str(symbol or "").strip().upper() for symbol in symbols if symbol})
    remaining = set(normalized)
    quotes = {}
    source_rows = {}
    provider_errors = {}
    fetchers = fetchers or (
        ("tencent", _fetch_tencent_batch),
        ("mootdx", _fetch_mootdx_batch),
        ("tushare", _fetch_tushare_batch),
    )
    for provider, fetcher in fetchers:
        if not remaining:
            break
        try:
            batch = fetcher(sorted(remaining)) or {}
        except Exception as exc:
            provider_errors[provider] = _classify_quote_refresh_error(exc)
            continue
        accepted = {
            symbol: quote for symbol, quote in batch.items() if symbol in remaining
        }
        quotes.update(accepted)
        remaining -= set(accepted)
        source_rows[provider] = len(accepted)
    return quotes, {
        "source_rows": source_rows,
        "provider_errors": provider_errors,
        "missing_symbols": sorted(remaining),
    }


def _classify_quote_refresh_error(exc):
    chain = []
    current = exc
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append("{}: {}".format(type(current).__name__, str(current)))
        current = current.__cause__ or current.__context__
    joined = " | ".join(chain)
    lowered = joined.lower()
    if "tushare_token is not" in lowered:
        category = "TOKEN_NOT_INJECTED"
    elif any(term in lowered for term in (
        "proxyerror", "unable to connect to proxy", "127.0.0.1:9", "proxy"
    )):
        category = "NETWORK_PROXY_OR_CONNECTIVITY"
    elif any(term in lowered for term in ("dns", "name resolution", "ssl", "tls", "connectionerror", "timeout")):
        category = "NETWORK_CONNECTIVITY"
    elif isinstance(exc, PermissionError):
        category = "TUSHARE_TOKEN_VERIFICATION_WRAPPER"
    else:
        category = "UPSTREAM_OR_LOCAL_ERROR"
    return {
        "type": "{}.{}".format(type(exc).__module__, type(exc).__name__),
        "category": category,
        "message": str(exc)[:1000],
        "endpoint": "tushare.realtime_quote -> api.tushare.pro/dataapi/sdk-event",
    }


def _register_quote_symbols(symbols):
    clean = {
        str(symbol or "").strip().upper() for symbol in symbols if symbol
    }
    clean.discard("")
    if not clean:
        return
    with _PRICE_CACHE_LOCK:
        new_symbols = clean - _REQUESTED_QUOTE_SYMBOLS
        _REQUESTED_QUOTE_SYMBOLS.update(clean)
    if new_symbols:
        _QUOTE_REFRESH_WAKE.set()


def _refresh_interval_seconds(now_bj=None):
    now_bj = now_bj or _bj_now()
    if now_bj.weekday() < 5:
        minute = now_bj.hour * 60 + now_bj.minute
        if (9 * 60 + 15 <= minute <= 11 * 60 + 35) or (
            12 * 60 + 55 <= minute <= 15 * 60 + 10
        ):
            return _TUSHARE_OPEN_REFRESH_SECS
    return _TUSHARE_CLOSED_REFRESH_SECS


def _quote_refresh_loop():
    while not _QUOTE_REFRESH_STOP.is_set():
        _QUOTE_REFRESH_WAKE.clear()
        with _PRICE_CACHE_LOCK:
            symbols = sorted(_REQUESTED_QUOTE_SYMBOLS)
            _QUOTE_REFRESH_STATUS["last_attempt_bj"] = (
                _bj_now().isoformat(timespec="seconds") if symbols else None
            )
        if symbols:
            quotes, route = _fetch_online_quote_route(symbols)
            fetched_epoch = time.time()
            missing = route["missing_symbols"]
            with _PRICE_CACHE_LOCK:
                for symbol, quote in quotes.items():
                    quote_session = _quote_session_date(
                        quote.get("trade_date") or quote.get("as_of")
                    )
                    raw_key = (
                        symbol,
                        quote_session.isoformat() if quote_session else "",
                    )
                    raw_close = _RAW_PREVIOUS_CLOSE_CACHE.get(raw_key)
                    if raw_close:
                        quote = dict(quote)
                        quote.update(raw_close)
                    _PRICE_CACHE[symbol] = (quote, fetched_epoch)
                if quotes:
                    _QUOTE_REFRESH_STATUS["last_success_bj"] = (
                        _bj_now().isoformat(timespec="seconds")
                    )
                if not missing and len(quotes) == len(symbols):
                    _QUOTE_REFRESH_STATUS["last_complete_success_bj"] = (
                        _bj_now().isoformat(timespec="seconds")
                    )
                _QUOTE_REFRESH_STATUS["last_source_rows"] = route["source_rows"]
                _QUOTE_REFRESH_STATUS["last_provider_errors"] = {
                    provider: details["category"]
                    for provider, details in route["provider_errors"].items()
                }
                _QUOTE_REFRESH_STATUS["last_missing_symbols"] = missing
                _QUOTE_REFRESH_STATUS["last_rows"] = len(quotes)
                if missing:
                    first_error = next(iter(route["provider_errors"].values()), None)
                    _QUOTE_REFRESH_STATUS["last_error"] = (
                        "online quote route missing symbols: " + ",".join(missing)
                    )
                    _QUOTE_REFRESH_STATUS["last_error_type"] = (
                        first_error["type"] if first_error else "QuoteRoutePartialError"
                    )
                    _QUOTE_REFRESH_STATUS["last_error_category"] = (
                        first_error["category"] if first_error else "UPSTREAM_OR_LOCAL_ERROR"
                    )
                    _QUOTE_REFRESH_STATUS["last_error_endpoint"] = (
                        first_error["endpoint"] if first_error else "tencent -> mootdx -> tushare"
                    )
                else:
                    _QUOTE_REFRESH_STATUS["last_error"] = None
                    _QUOTE_REFRESH_STATUS["last_error_type"] = None
                    _QUOTE_REFRESH_STATUS["last_error_category"] = None
                    _QUOTE_REFRESH_STATUS["last_error_endpoint"] = None
            if quotes:
                _refresh_previous_actual_close_cache(symbols, quotes)
        _QUOTE_FIRST_ATTEMPT_DONE.set()
        _QUOTE_REFRESH_WAKE.wait(_refresh_interval_seconds())


def start_quote_refresher(symbols=None, wait_initial_seconds=0):
    """Start one daemon refresher. Safe to call repeatedly."""
    global _QUOTE_REFRESH_THREAD
    if symbols:
        _register_quote_symbols(symbols)
    if not _QUOTE_REFRESH_STATUS["enabled"]:
        return False
    with _PRICE_CACHE_LOCK:
        if _QUOTE_REFRESH_THREAD is not None and _QUOTE_REFRESH_THREAD.is_alive():
            thread = _QUOTE_REFRESH_THREAD
        else:
            _QUOTE_REFRESH_STOP.clear()
            _QUOTE_FIRST_ATTEMPT_DONE.clear()
            thread = threading.Thread(
                target=_quote_refresh_loop,
                name="kat-ashare-online-quotes",
                daemon=True,
            )
            _QUOTE_REFRESH_THREAD = thread
            thread.start()
    if wait_initial_seconds:
        _QUOTE_FIRST_ATTEMPT_DONE.wait(float(wait_initial_seconds))
    return thread.is_alive()


def _initial_quote_symbols():
    symbols = {"399300.SZ"}  # Sina/Tushare code for the CSI 300 index.
    positions = rj("state/positions.json", {"positions": []})
    for position in positions.get("positions", []):
        if _quote_float(position.get("shares")):
            symbol = str(position.get("symbol") or "").strip().upper()
            if symbol:
                symbols.add(symbol)
    calibration = rj("state/calibration.json", {"predictions": []})
    for prediction in calibration.get("predictions", []):
        status = str(
            (prediction.get("resolution") or {}).get("status") or ""
        ).strip().lower()
        if status in {"open", "open_conditional"}:
            symbol = str(prediction.get("symbol") or "").strip().upper()
            if symbol:
                symbols.add(symbol)
    symbols.update(_latest_internal_fill_symbols(rcsv("ledger/fills.csv")))
    return sorted(symbols)


def quote_cache_health():
    now = time.time()
    with _PRICE_CACHE_LOCK:
        status = dict(_QUOTE_REFRESH_STATUS)
        cache_items = list(_PRICE_CACHE.items())
        requested = sorted(_REQUESTED_QUOTE_SYMBOLS)
    sources = {}
    online_ages = []
    observations = {}
    usable = set()
    stale = set()
    for symbol, (quote, fetched_epoch) in cache_items:
        source = str((quote or {}).get("source") or "unknown")
        sources[source] = sources.get(source, 0) + 1
        cache_age = max(0.0, now - fetched_epoch)
        freshness = _quote_record_freshness(quote or {})
        if _is_online_quote_source(source):
            online_ages.append(cache_age)
            if cache_age <= max(
                _TUSHARE_CACHE_MAX_AGE_SECS,
                _refresh_interval_seconds() * 2,
            ) and not freshness["stale"]:
                usable.add(symbol)
            else:
                stale.add(symbol)
        observations[symbol] = {
            "source": source,
            "provider": str((quote or {}).get("provider") or ""),
            "as_of": (quote or {}).get("as_of"),
            "fetched_at": (quote or {}).get("fetched_at"),
            "cache_age_seconds": round(cache_age, 3),
            "stale": bool(freshness["stale"]),
            "price_status": freshness["price_status"],
        }
    requested_set = set(requested)
    missing = sorted(requested_set - set(dict(cache_items)))
    usable_requested = sorted(requested_set & usable)
    stale_requested = sorted(requested_set & stale)
    healthy = bool(
        status.get("enabled")
        and requested_set
        and status.get("last_success_bj")
        and len(usable_requested) == len(requested_set)
    )
    status.update({
        "status": "ok" if healthy else "degraded",
        "requested_symbols": len(requested),
        "cached_symbols": len(cache_items),
        "usable_online_symbols": len(usable_requested),
        "missing_online_symbols": missing,
        "stale_online_symbols": stale_requested,
        "cache_sources": sources,
        "cache_observations": observations,
        "max_online_cache_age_seconds": (
            round(max(online_ages), 3) if online_ages else None
        ),
        # Backward-compatible field retained for existing health consumers.
        "max_tushare_cache_age_seconds": (
            round(max(online_ages), 3) if online_ages else None
        ),
        "refresh_thread_alive": bool(
            _QUOTE_REFRESH_THREAD is not None
            and _QUOTE_REFRESH_THREAD.is_alive()
        ),
    })
    return status


def _is_online_quote_source(source):
    value = str(source or "").strip().lower()
    return value.startswith(("tencent_", "mootdx_", "tushare_"))


def fetch_live_prices(symbols, cache_secs=10):
    """Read routed online quotes from memory; never perform network I/O here."""
    now = time.time()
    out = {}
    _register_quote_symbols(symbols)
    for raw_symbol in symbols:
        symbol = str(raw_symbol or "").strip().upper()
        if not symbol:
            continue
        with _PRICE_CACHE_LOCK:
            cached = _PRICE_CACHE.get(symbol)
        if cached:
            quote, fetched_epoch = cached
            cache_age = max(0.0, now - fetched_epoch)
            source = str((quote or {}).get("source") or "")
            max_age = (
                max(
                    _TUSHARE_CACHE_MAX_AGE_SECS,
                    _refresh_interval_seconds() * 2,
                )
                if _is_online_quote_source(source)
                else max(0, cache_secs)
            )
            if cache_age <= max_age:
                current = dict(quote)
                current["cache_age_seconds"] = round(cache_age, 3)
                freshness = _quote_record_freshness(current)
                current.update(freshness)
                out[symbol] = current
                continue

        fallback = _marks_fallback_live_dict(symbol, now)
        out[symbol] = fallback
    return out


def parse_inbox(text):
    """Parse state/INBOX.md into {URGENT: [...], DECISION: [...], FYI: [...], ARCHIVE: [...]}.
    Each FYI entry is parsed into {ts, who, body, link} if it matches the schema line format."""
    out = {"URGENT": [], "DECISION": [], "FYI": [], "ARCHIVE": []}
    section = None
    empty_markers = {
        "(无)", "无", "(none)", "none", "(empty)", "empty", "nil", "n/a", "na",
        "暂无", "没有",
    }
    fyi_schema = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\]\s+(.+?):\s+(.+?)(?:\s+\[LINK:\s+(.+?)\])?$")
    for raw in text.splitlines():
        l = raw.rstrip()
        if l.startswith("## URGENT"):
            section = "URGENT"; continue
        if l.startswith("## 待决策"):
            section = "DECISION"; continue
        if l.startswith("## FYI"):
            section = "FYI"; continue
        if l.startswith("## Archive") or l.startswith("## 归档"):
            section = "ARCHIVE"; continue
        if l.startswith("## "):
            section = None; continue
        if section and l.startswith("- "):
            raw_entry = l[2:].strip()
            if raw_entry.strip().lower() in empty_markers:
                continue
            if section == "FYI":
                m = fyi_schema.match(raw_entry)
                if m:
                    out["FYI"].append({
                        "ts": m.group(1),
                        "who": m.group(2),
                        "body": m.group(3).strip(),
                        "link": (m.group(4) or "").strip()
                    })
                else:
                    out["FYI"].append({"ts": "", "who": "", "body": raw_entry, "link": ""})
            else:
                out[section].append(raw_entry)
    return out


# Phase 2a: unify catalyst sources — armed[] from board.json + calendar.json events
def upcoming_catalysts(armed, calendar_events, today, horizon_days=120):
    """Merge armed (board.json) + calendar events into one date-sorted list.
    Returns list of {date, symbol, kind, note, source, ...} sorted by date.
    Phase B §2: each item also carries direction/trigger/verdict_normalized/
    verdict_detail/ref/name so the timeline tooltip has rich hover info."""
    items = []
    for a in armed or []:
        try:
            d = datetime.date.fromisoformat(a.get("catalyst_date", ""))
        except Exception:
            continue
        if d < today: continue
        items.append({
            "date": d, "symbol": a.get("symbol", ""), "kind": "armed",
            "note": a.get("trigger", ""), "source": "armed",
            "direction": a.get("direction", ""),
            "trigger": a.get("trigger", ""),
            "verdict_normalized": a.get("verdict_normalized", ""),
            "verdict_detail": a.get("verdict_detail", ""),
            "ref": a.get("ref", ""),
            "name": a.get("name", ""),
        })
    seen_keys = {(i["date"].isoformat(), i["symbol"]) for i in items}
    for ev in calendar_events or []:
        ds = (ev.get("date") or "").strip()
        try:
            d = datetime.date.fromisoformat(ds[:10])
        except Exception:
            continue
        if d < today or (d - today).days > horizon_days: continue
        item = ev.get("item", "")
        m = re.search(r"\b([A-Z][A-Z0-9]{1,5})\b", item)
        sym = m.group(1) if m else (item.split()[0] if item else "?")
        key = (d.isoformat(), sym)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        items.append({
            "date": d, "symbol": sym, "kind": "calendar",
            "note": ev.get("action", ""), "source": "calendar",
            "item": item,
            "direction": "", "trigger": ev.get("action", ""),
            "verdict_normalized": "", "verdict_detail": "",
            "ref": "", "name": "",
        })
    items.sort(key=lambda x: x["date"])
    return items


def days_until(d, today):
    n = (d - today).days
    if n == 0: return "今天"
    if n > 0: return "+{}d".format(n)
    return "{}d".format(n)


def e(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def cny(x, d=0):
    try:
        return ("&yen;{:,." + str(d) + "f}").format(float(x))
    except Exception:
        return "&mdash;"


def _to_float(v, default=0.0):
    try:
        if v is None or v == "":
            return default
        value = float(v)
        return value if math.isfinite(value) else default
    except Exception:
        return default


def _positive_number(v):
    value = _to_float(v, None)
    return value if value is not None and value > 0 else None


def _parse_dt(s):
    raw = str(s or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
            raw += "T00:00:00"
        dt = datetime.datetime.fromisoformat(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone(datetime.timedelta(hours=8))).replace(tzinfo=None)
        return dt
    except Exception:
        try:
            return datetime.datetime.fromisoformat(raw[:19])
        except Exception:
            return None


def _fmt_quote_timestamp(value):
    """Render an existing quote time for the holdings freshness sub-line.

    The dashboard must not invent a time for an unavailable quote.  Parsed
    timestamps are normalized to the A-share desk timezone and retain seconds
    plus the explicit UTC offset so the row remains useful for freshness checks.
    """
    parsed = _parse_dt(value)
    if not parsed:
        return ""
    return parsed.strftime("%Y-%m-%d %H:%M:%S UTC+08:00")


def _bj_today():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()


def _dt_to_bj(dt):
    if not dt:
        return None
    try:
        if dt.tzinfo is not None:
            return dt.astimezone(datetime.timezone(datetime.timedelta(hours=8))).replace(tzinfo=None)
        return dt
    except Exception:
        return dt


def _ashare_session_minute(dt):
    """Return the elapsed A-share trading minute, excluding the lunch break."""
    dt = _dt_to_bj(dt)
    if not dt or dt.weekday() >= 5:
        return None
    minute = dt.hour * 60 + dt.minute + dt.second / 60.0
    morning_open = 9 * 60 + 30
    morning_close = 11 * 60 + 30
    afternoon_open = 13 * 60
    afternoon_close = 15 * 60
    if morning_open <= minute <= morning_close:
        return minute - morning_open
    if afternoon_open <= minute <= afternoon_close:
        return 120.0 + minute - afternoon_open
    return None


def _parse_trade_date(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(raw[:10])
    except Exception:
        return None


def _ashare_curve_timestamp(dt, trade_date=None, allow_session_close=False):
    """Map a quote capture time onto the latest valid A-share session point."""
    dt = _dt_to_bj(dt)
    if not dt:
        return None
    if _ashare_session_minute(dt) is not None:
        return dt
    if not allow_session_close:
        return None

    quote_date = _parse_trade_date(trade_date) or dt.date()
    if quote_date.weekday() >= 5:
        return None
    if quote_date < dt.date():
        return datetime.datetime.combine(quote_date, datetime.time(15, 0))
    if quote_date > dt.date():
        return None
    minute = dt.hour * 60 + dt.minute
    if 11 * 60 + 30 < minute < 13 * 60:
        return datetime.datetime.combine(quote_date, datetime.time(11, 30))
    if minute > 15 * 60 or (minute == 15 * 60 and dt.second > 0):
        return datetime.datetime.combine(quote_date, datetime.time(15, 0))
    return None


def _fmt_curve_ts(dt):
    dt = _dt_to_bj(dt)
    if not dt:
        return "--"
    return dt.strftime("%m-%d %H:%M")


def _today_curve_x_domain(today=None):
    """Keep the full trading day visible, folding the lunch break to zero width."""
    target_date = today or _bj_today()
    start = datetime.datetime.combine(target_date, datetime.time(9, 30))
    lunch_start = datetime.datetime.combine(target_date, datetime.time(11, 30))
    end = datetime.datetime.combine(target_date, datetime.time(15, 0))
    return {
        "start": start,
        "end": end,
        "compress_lunch": True,
        "ticks": [
            (start, start.strftime("%m-%d %H:%M")),
            (lunch_start, "11:30 / 13:00"),
            (end, end.strftime("%m-%d %H:%M")),
        ],
    }


def _line_path(points):
    if not points:
        return ""
    return "M " + " L ".join("{:.1f},{:.1f}".format(x, y) for x, y in points)


def _empty_curve_svg(label):
    return (
        '<div class="curve-empty">'
        + e(label or "暂无可绘制数据；等待 fills.csv / marks.csv 出现有效记录。")
        + '</div>'
    )


def _ccy_to_cny(ccy, fx):
    return fx if str(ccy or "CNY").upper() == "USD" else 1.0


def _mark_price(row):
    return _positive_number(row.get("price_cny") or row.get("price") or row.get("price_usd"))


def _fill_price(row):
    return _positive_number(row.get("price") or row.get("fill_price_usd"))


def _strict_iso_date_prefix(value):
    """Read a controlled ISO date prefix without guessing natural language."""
    match = re.match(
        r"^(\d{4}-\d{2}-\d{2})(?=$|[ T])",
        str(value or "").strip(),
    )
    if not match:
        return None
    try:
        return datetime.date.fromisoformat(match.group(1))
    except ValueError:
        return None


_BROKER_DAILY_POSITION_PNL_METRICS = {
    "BROKER_APP_DAILY_POSITION_PNL",
    "BROKER_DAILY_POSITION_PNL",
    "QMT_SAME_DEFINITION_DAILY_POSITION_PNL",
}

_BROKER_DAILY_POSITION_PNL_SOURCES = {
    "BROKER_APP_REPORT",
    "BROKER_APP_DAILY_POSITION_PNL",
    "COLIN_AUTHORITATIVE_BROKER_REPORT",
    "COLIN_AUTHORITATIVE_BROKER_APP_REPORT",
    "QMT_SAME_DEFINITION_FIELD",
    "QMT_SAME_DEFINITION_DAILY_POSITION_PNL",
    "FULL_QMT_SAME_DEFINITION_FIELD",
    "FULL_QMT_SAME_DEFINITION_DAILY_POSITION_PNL",
}

_BROKER_ACCOUNT_DAILY_PNL_METRICS = {
    "BROKER_APP_ACCOUNT_DAILY_PNL",
}

_BROKER_ACCOUNT_DAILY_PNL_SOURCES = {
    "COLIN_AUTHORITATIVE_BROKER_LINKED_THS_REPORT",
}


def _controlled_enum_token(value):
    return re.sub(r"[^A-Z0-9]+", "_", str(value or "").strip().upper()).strip("_")


def _trusted_broker_daily_position_pnl(record, session_date):
    """Return a broker-defined daily position P&L only under an exact contract."""
    if not isinstance(record, dict) or not session_date:
        return None
    trade_date = str(record.get("trade_date") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", trade_date):
        return None
    if trade_date != str(session_date):
        return None
    pnl_cny = _to_float(record.get("pnl_cny"), None)
    if pnl_cny is None:
        return None
    metric = _controlled_enum_token(record.get("metric_definition"))
    source = _controlled_enum_token(record.get("source"))
    if metric not in _BROKER_DAILY_POSITION_PNL_METRICS:
        return None
    if source not in _BROKER_DAILY_POSITION_PNL_SOURCES:
        return None
    return {
        "trade_date": trade_date,
        "pnl_cny": pnl_cny,
        "metric_definition": metric,
        "source": source,
    }


def _trusted_broker_account_daily_pnl(record, session_date):
    """Return an account-scope broker daily P&L only under an exact contract."""
    if not isinstance(record, dict) or not session_date:
        return None
    trade_date = str(record.get("trade_date") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", trade_date):
        return None
    if trade_date != str(session_date):
        return None
    pnl_cny = _to_float(record.get("pnl_cny"), None)
    return_pct = _to_float(record.get("return_pct"), None)
    if pnl_cny is None or return_pct is None:
        return None
    metric = _controlled_enum_token(record.get("metric_definition"))
    source = _controlled_enum_token(record.get("source"))
    if metric not in _BROKER_ACCOUNT_DAILY_PNL_METRICS:
        return None
    if source not in _BROKER_ACCOUNT_DAILY_PNL_SOURCES:
        return None
    return {
        "trade_date": trade_date,
        "pnl_cny": pnl_cny,
        "return_pct": return_pct,
        "metric_definition": metric,
        "source": source,
        "record": record,
    }


def _qmt_same_day_sell_gross_pnl(
    qmt_snapshot, live_quotes, marks, session_date, fx=7.10
):
    """Rebuild same-day sell contribution as (fill - prior close) * volume.

    This is a render-only gross day-move calculation. It deliberately does not
    use lifecycle entry cost. For fully exited positions, the accepted QMT
    snapshot may retain a zero-volume row whose ``last_price`` is the prior
    close anchor; partial exits must obtain ``prev_close`` from the live quote
    or an earlier official-close mark.
    """
    try:
        session_day = datetime.date.fromisoformat(str(session_date))
    except (TypeError, ValueError):
        return {
            "pnl_cny": None,
            "covered": 0,
            "total": 0,
            "missing": ["交易日"],
            "rows": [],
            "status": "missing",
        }
    session_compact = session_day.strftime("%Y%m%d")
    snapshot = qmt_snapshot if isinstance(qmt_snapshot, dict) else {}
    quote_map = live_quotes if isinstance(live_quotes, dict) else {}
    fx = _to_float(fx, 7.10) or 7.10

    marks_by_symbol = {}
    for row in marks or []:
        symbol = str(row.get("symbol") or "").strip().upper()
        if symbol:
            marks_by_symbol.setdefault(symbol, []).append(row)
    for rows in marks_by_symbol.values():
        rows.sort(key=lambda row: _parse_dt(row.get("ts")) or datetime.datetime.min)

    qmt_positions = {}
    for row in snapshot.get("positions") or []:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("stock_code") or "").strip().upper()
        if symbol:
            qmt_positions[symbol] = row

    def prior_close(symbol, sold_volume):
        quote = quote_map.get(symbol, {})
        baseline = _positive_number(quote.get("prev_close"))
        if baseline is not None:
            return baseline, "quote_prev_close"
        for row in reversed(marks_by_symbol.get(symbol, [])):
            source = str(row.get("source") or "").lower()
            mark_dt = _dt_to_bj(_parse_dt(row.get("ts")))
            if mark_dt and mark_dt.date() >= session_day:
                continue
            if not any(token in source for token in ("daily_close", "closed", "收盘")):
                continue
            baseline = _mark_price(row)
            if baseline is not None:
                return baseline, "marks_prev_close"
        position = qmt_positions.get(symbol, {})
        position_day = str(position.get("trading_day") or "").replace("-", "")
        remaining = _to_float(position.get("volume"), None)
        yesterday = _to_float(position.get("yesterday_volume"), None)
        if (
            position_day == session_compact
            and remaining == 0
            and yesterday is not None
            and yesterday >= sold_volume
        ):
            baseline = _positive_number(position.get("last_price"))
            if baseline is not None:
                return baseline, "qmt_full_exit_prior_close_anchor"
        return None, None

    same_day_sells = []
    for trade in snapshot.get("trades") or []:
        if not isinstance(trade, dict):
            continue
        trade_date = str(trade.get("trade_date") or "").replace("-", "")
        if trade_date != session_compact:
            continue
        side_text = str(trade.get("side_text") or "")
        offset_flag = str(trade.get("offset_flag") or "").strip()
        if offset_flag != "49" and "卖出" not in side_text:
            continue
        symbol = str(trade.get("stock_code") or "").strip().upper()
        volume = _positive_number(trade.get("volume"))
        price = _positive_number(trade.get("price"))
        if not symbol or volume is None or price is None:
            continue
        same_day_sells.append((symbol, volume, price, trade))

    if not same_day_sells:
        return {
            "pnl_cny": 0.0,
            "covered": 0,
            "total": 0,
            "missing": [],
            "rows": [],
            "status": "no_sells",
        }

    pnl_cny = 0.0
    covered = 0
    missing = []
    rows = []
    for symbol, volume, price, trade in same_day_sells:
        baseline, baseline_source = prior_close(symbol, volume)
        if baseline is None:
            missing.append("{} 前收".format(symbol))
            continue
        ccy = str(trade.get("currency") or "CNY").upper()
        contribution = (price - baseline) * volume * _ccy_to_cny(ccy, fx)
        position = qmt_positions.get(symbol, {})
        fully_closed = _to_float(position.get("volume"), None) == 0
        rows.append({
            "symbol": symbol,
            "name": str(trade.get("stock_name") or position.get("stock_name") or symbol),
            "volume": volume,
            "sell_price": price,
            "prev_close": baseline,
            "baseline_source": baseline_source,
            "contribution_cny": contribution,
            "fully_closed": fully_closed,
        })
        pnl_cny += contribution
        covered += 1

    total = len(same_day_sells)
    complete = covered == total
    return {
        "pnl_cny": pnl_cny if complete else None,
        "known_pnl_cny": pnl_cny,
        "covered": covered,
        "total": total,
        "missing": missing,
        "rows": rows,
        "status": "complete" if complete else "missing",
    }


def _decimal_or_none(value):
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def _effective_internal_fills(fills):
    """Return correction-aware internal fills without mutating the ledger."""
    by_id = {}
    ordered = []
    replacements = {}
    for raw in fills or []:
        if not isinstance(raw, dict):
            continue
        fill_id = str(raw.get("fill_id") or "").strip()
        source = str(raw.get("source") or "").strip()
        if not fill_id or source != "COLIN_CONFIRMED":
            continue
        side = str(raw.get("side") or "").strip().upper()
        symbol = str(raw.get("symbol") or "").strip().upper()
        filled = _dt_to_bj(_parse_dt(raw.get("ts") or raw.get("filled_at_bj")))
        qty = _decimal_or_none(raw.get("shares") if raw.get("shares") not in (None, "") else raw.get("qty"))
        price = _decimal_or_none(raw.get("price"))
        fee_status = str(raw.get("fee_status") or "").strip().upper()
        fee = _decimal_or_none(raw.get("fee_cny"))
        correction_of = str(raw.get("correction_of") or "").strip() or None
        if (
            side not in {"BUY", "SELL"}
            or not re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", symbol)
            or filled is None
            or qty is None or qty <= 0 or qty != qty.to_integral_value()
            or price is None or price <= 0
            or fee_status not in {"CONFIRMED", "PENDING_BROKER_STATEMENT"}
            or (fee_status == "CONFIRMED" and (fee is None or fee < 0))
        ):
            return [], "内部成交账本存在无效事件 {}".format(fill_id)
        event = {
            "fill_id": fill_id,
            "symbol": symbol,
            "name": str(raw.get("name") or symbol),
            "side": side,
            "filled": filled,
            "qty": qty,
            "price": price,
            "currency": str(raw.get("ccy") or raw.get("currency") or "CNY").upper(),
            "fee_status": fee_status,
            "fee": fee if fee_status == "CONFIRMED" else Decimal("0"),
            "correction_of": correction_of,
        }
        fingerprint = tuple(
            str(event[key]) for key in (
                "symbol", "side", "filled", "qty", "price", "currency",
                "fee_status", "fee", "correction_of",
            )
        )
        if fill_id in by_id:
            if by_id[fill_id][1] != fingerprint:
                return [], "内部成交账本重复 fill_id 冲突 {}".format(fill_id)
            continue
        by_id[fill_id] = (event, fingerprint)
        ordered.append(fill_id)
        if correction_of:
            if correction_of not in by_id:
                return [], "成交更正目标不存在或未先出现 {}".format(correction_of)
            if correction_of in replacements:
                return [], "成交已被重复更正 {}".format(correction_of)
            replacements[correction_of] = fill_id
    active = [by_id[fill_id][0] for fill_id in ordered if fill_id not in replacements]
    active.sort(key=lambda event: (event["filled"], event["fill_id"]))
    return active, None


def _effective_internal_cash_events(cash_events):
    """Return applied, confirmed cash events after duplicate/correction handling."""
    by_id = {}
    ordered = []
    replacements = {}
    for raw in cash_events or []:
        if not isinstance(raw, dict):
            continue
        event_id = str(raw.get("event_id") or "").strip()
        source = str(raw.get("source") or "").strip()
        if not event_id or source != "COLIN_CONFIRMED":
            continue
        event_type = str(raw.get("type") or "").strip().upper()
        correction_of = str(raw.get("correction_of") or "").strip() or None
        applied = str(raw.get("application_status") or "APPLIED").upper() == "APPLIED"
        amount = _decimal_or_none(raw.get("amount_cny"))
        effective_raw = raw.get("effective_date")
        try:
            effective_date = (
                datetime.date.fromisoformat(str(effective_raw))
                if effective_raw not in (None, "") else None
            )
        except ValueError:
            return [], "现金事件日期无效 {}".format(event_id)
        symbol = str(raw.get("symbol") or "").strip().upper() or None
        if (
            event_type not in {"CASH_DIVIDEND", "DEPOSIT", "WITHDRAWAL", "CANCELLATION"}
            or str(raw.get("status") or "").upper() != "CONFIRMED"
            or (event_type != "CANCELLATION" and (amount is None or amount <= 0))
            or (event_type == "CASH_DIVIDEND" and not (
                symbol and re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", symbol)
            ))
            or (event_type != "CASH_DIVIDEND" and symbol is not None)
        ):
            return [], "现金事件无效 {}".format(event_id)
        event = {
            "event_id": event_id,
            "type": event_type,
            "symbol": symbol,
            "amount": amount,
            "effective_date": effective_date,
            "correction_of": correction_of,
            "applied": applied,
        }
        fingerprint = tuple(str(event[key]) for key in event)
        if event_id in by_id:
            if by_id[event_id][1] != fingerprint:
                return [], "现金事件重复 event_id 冲突 {}".format(event_id)
            continue
        by_id[event_id] = (event, fingerprint)
        ordered.append(event_id)
        if correction_of and applied:
            if correction_of not in by_id:
                return [], "现金更正目标不存在或未先出现 {}".format(correction_of)
            if correction_of in replacements:
                return [], "现金事件已被重复更正 {}".format(correction_of)
            replacements[correction_of] = event_id
    active = [
        by_id[event_id][0]
        for event_id in ordered
        if event_id not in replacements
        and by_id[event_id][0]["type"] != "CANCELLATION"
        and by_id[event_id][0]["applied"]
    ]
    return active, None


def _latest_internal_fill_symbols(fills):
    active, error = _effective_internal_fills(fills)
    if error or not active:
        return []
    latest_date = max(event["filled"].date() for event in active)
    return sorted({
        event["symbol"] for event in active if event["filled"].date() == latest_date
    })


def _recent_official_close_from_marks(marks, symbol, session_date):
    expected_date = _previous_confirmed_ashare_trading_day(session_date)
    if expected_date is None:
        return None
    candidates = []
    for row in marks or []:
        if str(row.get("symbol") or "").strip().upper() != symbol:
            continue
        source = str(row.get("source") or "").lower()
        mark_dt = _dt_to_bj(_parse_dt(row.get("ts")))
        if mark_dt is None or mark_dt.date() != expected_date:
            continue
        if not any(token in source for token in ("daily_close", "closed", "收盘")):
            continue
        price = _positive_number(row.get("price")) or _mark_price(row)
        if price is not None:
            candidates.append((mark_dt, Decimal(str(price))))
    if not candidates:
        return None
    mark_dt, price = max(candidates, key=lambda item: item[0])
    return price, mark_dt.date(), "marks_previous_actual_close"


def _explicit_ex_dividend_adjustment(position, dividend, opening_qty, session_date):
    action = position.get("pending_corporate_action") if isinstance(position, dict) else None
    if not isinstance(action, dict) or action.get("type") != "CASH_DIVIDEND":
        return False
    if str(action.get("ex_dividend_date") or "") != session_date.isoformat():
        return False
    per_share = _decimal_or_none(action.get("cash_dividend_cny_per_share"))
    gross = _decimal_or_none(action.get("gross_cash_dividend_cny"))
    if per_share is None or gross is None or opening_qty <= 0:
        return False
    return abs(per_share * opening_qty - dividend) <= Decimal("0.01") and abs(gross - dividend) <= Decimal("0.01")


def _internal_daily_account_pnl(
    positions, fills, cash_events, live_quotes, marks, cash_cny, fx=7.10,
    session_date=None,
):
    """Rebuild flow-adjusted daily P&L from ending inventory and active events."""
    quote_dates = []
    for quote in (live_quotes or {}).values():
        if isinstance(quote, dict):
            day = _quote_session_date(quote.get("trade_date") or quote.get("as_of"))
            if day:
                quote_dates.append(day)
    if session_date is None:
        session_date = (
            max(set(quote_dates), key=lambda day: (quote_dates.count(day), day))
            if quote_dates else _bj_today()
        )
    elif not isinstance(session_date, datetime.date):
        try:
            session_date = datetime.date.fromisoformat(str(session_date))
        except ValueError:
            return {"pnl_cny": None, "return_pct": None, "status": "missing", "missing": ["交易日"], "rows": []}

    active_fills, fill_error = _effective_internal_fills(fills)
    active_cash, cash_error = _effective_internal_cash_events(cash_events)
    if fill_error or cash_error:
        return {
            "pnl_cny": None, "return_pct": None, "status": "missing",
            "missing": [error for error in (fill_error, cash_error) if error],
            "rows": [], "session_date": session_date.isoformat(),
            "pending_fee_fill_ids": [], "fees_status": "UNKNOWN",
        }
    day_fills = [event for event in active_fills if event["filled"].date() == session_date]
    day_cash = [event for event in active_cash if event["effective_date"] == session_date]
    position_map = {
        str(row.get("symbol") or "").strip().upper(): row
        for row in positions or [] if isinstance(row, dict) and row.get("symbol")
    }
    ending_qty = {
        symbol: _decimal_or_none(row.get("shares")) or Decimal("0")
        for symbol, row in position_map.items()
    }
    fills_by_symbol = {}
    for event in day_fills:
        fills_by_symbol.setdefault(event["symbol"], []).append(event)
    dividends = {}
    for event in day_cash:
        if event["type"] == "CASH_DIVIDEND" and event["symbol"]:
            dividends[event["symbol"]] = dividends.get(event["symbol"], Decimal("0")) + event["amount"]
    symbols = sorted(set(ending_qty) | set(fills_by_symbol) | set(dividends))
    missing = []
    rows = []
    total_pnl = Decimal("0")
    opening_market = Decimal("0")
    total_buys = Decimal("0")
    total_sells = Decimal("0")
    confirmed_fees = Decimal("0")
    absorbed_dividends = set()
    fx_decimal = _decimal_or_none(fx) or Decimal("7.10")

    for symbol in symbols:
        events = fills_by_symbol.get(symbol, [])
        buys = sum((event["qty"] for event in events if event["side"] == "BUY"), Decimal("0"))
        sells = sum((event["qty"] for event in events if event["side"] == "SELL"), Decimal("0"))
        end_qty = ending_qty.get(symbol, Decimal("0"))
        open_qty = end_qty - buys + sells
        if open_qty < 0:
            missing.append("{} 期初数量重建冲突".format(symbol))
            continue
        quote = (live_quotes or {}).get(symbol, {})
        quote_date = _quote_session_date(
            quote.get("trade_date") or quote.get("as_of")
        )
        current = _decimal_or_none(quote.get("price"))
        if end_qty > 0 and (
            current is None or current <= 0
            or quote_date != session_date or quote.get("stale") is not False
        ):
            missing.append("{} 当日有效现价".format(symbol))
            continue
        current = current or Decimal("0")
        buy_amount = sum((event["qty"] * event["price"] for event in events if event["side"] == "BUY"), Decimal("0"))
        sell_amount = sum((event["qty"] * event["price"] for event in events if event["side"] == "SELL"), Decimal("0"))
        event_fees = sum((event["fee"] for event in events), Decimal("0"))
        total_buys += buy_amount
        total_sells += sell_amount
        confirmed_fees += event_fees
        baseline = None
        baseline_date = None
        baseline_source = None
        if open_qty > 0:
            raw_close = _decimal_or_none(quote.get("previous_actual_close"))
            raw_date = _quote_session_date(quote.get("previous_actual_close_date"))
            raw_source = str(quote.get("previous_actual_close_source") or "")
            raw_age_days = (session_date - raw_date).days if raw_date else None
            if (
                raw_close is not None and raw_close > 0 and raw_date
                and raw_date < session_date and raw_age_days <= 16
                and raw_source in {
                    "tushare_unadjusted_daily_close",
                    "verified_previous_actual_close",
                }
            ):
                baseline = raw_close
                baseline_date = raw_date
                baseline_source = raw_source
            if baseline is None:
                mark_close = _recent_official_close_from_marks(marks, symbol, session_date)
                if mark_close is not None:
                    baseline, baseline_date, baseline_source = mark_close
            if baseline is None:
                adjusted = (
                    _decimal_or_none(quote.get("prev_close"))
                    if quote_date == session_date and quote.get("stale") is False
                    else None
                )
                dividend = dividends.get(symbol, Decimal("0"))
                if dividend:
                    position = position_map.get(symbol, {})
                    if adjusted is not None and adjusted > 0 and _explicit_ex_dividend_adjustment(
                        position, dividend, open_qty, session_date
                    ):
                        baseline = adjusted
                        baseline_source = "quote_ex_dividend_reference"
                        absorbed_dividends.add(symbol)
                    else:
                        missing.append("{} 未复权前收".format(symbol))
                        continue
                elif adjusted is not None and adjusted > 0:
                    baseline = adjusted
                    baseline_source = "quote_prev_close_reference"
                else:
                    missing.append("{} 前收".format(symbol))
                    continue
        multiplier = fx_decimal if str(position_map.get(symbol, {}).get("currency") or "CNY").upper() == "USD" else Decimal("1")
        contribution = (end_qty * current + sell_amount - buy_amount) * multiplier
        if open_qty > 0:
            contribution -= open_qty * baseline * multiplier
            opening_market += open_qty * baseline * multiplier
            if symbol in absorbed_dividends:
                opening_market += dividends[symbol]
        contribution -= event_fees
        total_pnl += contribution
        rows.append({
            "symbol": symbol, "opening_qty": float(open_qty), "ending_qty": float(end_qty),
            "baseline": float(baseline) if baseline is not None else None,
            "baseline_date": baseline_date.isoformat() if baseline_date else None,
            "baseline_source": baseline_source, "buy_amount_cny": float(buy_amount),
            "sell_amount_cny": float(sell_amount), "confirmed_fees_cny": float(event_fees),
            "contribution_before_dividend_cny": float(contribution),
        })

    dividend_pnl = sum(
        (amount for symbol, amount in dividends.items() if symbol not in absorbed_dividends),
        Decimal("0"),
    )
    total_pnl += dividend_pnl
    external_flow = sum(
        ((-event["amount"] if event["type"] == "WITHDRAWAL" else event["amount"])
         for event in day_cash if event["type"] in {"DEPOSIT", "WITHDRAWAL"}),
        Decimal("0"),
    )
    cash_event_net = external_flow + sum(dividends.values())
    current_cash = _decimal_or_none(cash_cny)
    prior_equity = None
    return_pct = None
    if current_cash is not None and not missing:
        cash_before = current_cash - (total_sells - total_buys - confirmed_fees + cash_event_net)
        prior_equity = cash_before + opening_market
        if prior_equity > 0:
            return_pct = total_pnl / prior_equity * Decimal("100")
    pending_fee_ids = [
        event["fill_id"] for event in day_fills
        if event["fee_status"] == "PENDING_BROKER_STATEMENT"
    ]
    complete = not missing
    return {
        "pnl_cny": float(total_pnl) if complete else None,
        "known_pnl_cny": float(total_pnl),
        "return_pct": float(return_pct) if return_pct is not None else None,
        "prior_equity_cny": float(prior_equity) if prior_equity is not None else None,
        "covered": len(rows), "total": len(symbols), "missing": missing,
        "rows": rows, "session_date": session_date.isoformat(),
        "cash_dividend_cny": float(sum(dividends.values())),
        "dividend_added_cny": float(dividend_pnl),
        "dividend_absorbed_symbols": sorted(absorbed_dividends),
        "external_flow_excluded_cny": float(external_flow),
        "confirmed_fees_cny": float(confirmed_fees),
        "pending_fee_fill_ids": pending_fee_ids,
        "fees_status": "PENDING_BROKER_STATEMENT" if pending_fee_ids else "CONFIRMED",
        "status": "complete" if complete else "missing",
    }


def _internal_same_day_sell_gross_pnl(fills, live_quotes, marks, session_date, fx=7.10):
    """Use effective internal-ledger SELL events without consulting QMT."""
    internal_rows = [
        row for row in (fills or [])
        if str(row.get("fill_id") or "").strip()
        and str(row.get("source") or "").strip() == "COLIN_CONFIRMED"
    ]
    corrected = {
        str(row.get("correction_of") or "").strip()
        for row in internal_rows
        if str(row.get("correction_of") or "").strip()
    }
    trades = []
    for row in internal_rows:
        if str(row.get("fill_id") or "").strip() in corrected:
            continue
        if str(row.get("side") or "").strip().upper() != "SELL":
            continue
        filled = _dt_to_bj(_parse_dt(row.get("ts")))
        if filled is None:
            continue
        trades.append({
            "trade_date": filled.strftime("%Y%m%d"),
            "side_text": "卖出",
            "offset_flag": "49",
            "stock_code": str(row.get("symbol") or "").strip().upper(),
            "volume": row.get("shares"),
            "price": row.get("price"),
            "currency": row.get("ccy") or "CNY",
        })
    return _qmt_same_day_sell_gross_pnl(
        {"trades": trades, "positions": []}, live_quotes, marks, session_date, fx
    )


def _daily_portfolio_pnl(positions, live_quotes, marks, cash_cny, fx=7.10):
    """Render-only CNY open-position P&L for the quote session.

    Overnight positions use prior official A-share close as baseline. Positions
    opened during the quote session use actual entry price as baseline. The
    quote session date, rather than the machine calendar date, keeps the
    calculation stable after midnight and before the next A-share open.
    """
    fx = _to_float(fx, 7.10) or 7.10
    cash_cny = _to_float(cash_cny, 0.0)
    quote_dates = []
    for quote in (live_quotes or {}).values():
        if not isinstance(quote, dict):
            continue
        quote_date = (
            _quote_session_date(quote.get("trade_date"))
            or _quote_session_date(quote.get("as_of"))
        )
        if quote_date:
            quote_dates.append(quote_date)
    session_date = None
    if quote_dates:
        session_date = max(
            set(quote_dates),
            key=lambda date_value: (quote_dates.count(date_value), date_value),
        )
    if session_date is None:
        session_date = _bj_today()
    marks_by_symbol = {}
    for row in marks or []:
        sym = str(row.get("symbol", "")).strip().upper()
        if sym:
            marks_by_symbol.setdefault(sym, []).append(row)
    for rows in marks_by_symbol.values():
        rows.sort(key=lambda r: _parse_dt(r.get("ts")) or datetime.datetime.min)

    def fallback_prev_close(symbol):
        for row in reversed(marks_by_symbol.get(symbol, [])):
            source = str(row.get("source", "")).lower()
            dt = _dt_to_bj(_parse_dt(row.get("ts")))
            if dt and dt.date() >= session_date:
                continue
            if "daily_close" not in source and "closed" not in source and "收盘" not in source:
                continue
            px = _mark_price(row)
            if px is not None:
                return px
        return None

    active = []
    for position in positions or []:
        symbol = str(position.get("symbol", "")).strip().upper() or "?"
        shares = _to_float(position.get("shares"), None)
        if shares is None or abs(shares) <= 0:
            continue
        active.append((symbol, shares, position))

    if not active:
        return {
            "pnl_cny": 0.0, "return_pct": 0.0, "prior_equity_cny": cash_cny,
            "covered": 0, "total": 0, "missing": [], "fallback": [],
            "entry_based": [], "status": "no_positions",
            "session_date": session_date.isoformat(),
        }

    pnl_cny = 0.0
    baseline_market_cny = 0.0
    covered = 0
    missing = []
    fallback = []
    entry_based = []

    for symbol, shares, position in active:
        quote = live_quotes.get(symbol, {}) if isinstance(live_quotes, dict) else {}
        current = _positive_number(quote.get("price"))
        if current is None:
            missing.append("{} 现价".format(symbol))
            continue

        opened_values = (
            position.get("broker_fill_time"),
            position.get("opened_at_bj"),
            position.get("opened_at"),
        )
        opened_dt = _dt_to_bj(next(
            (parsed for parsed in (_parse_dt(value) for value in opened_values) if parsed),
            None,
        ))
        opened_date = opened_dt.date() if opened_dt else next(
            (
                parsed_date
                for parsed_date in (
                    _strict_iso_date_prefix(value) for value in opened_values
                )
                if parsed_date
            ),
            None,
        )
        opened_in_session = opened_date == session_date
        if opened_in_session:
            baseline = (
                _positive_number(position.get("broker_open_price"))
                or _positive_number(position.get("entry_price"))
            )
            if baseline is not None:
                entry_based.append(symbol)
        else:
            baseline = _positive_number(quote.get("prev_close"))
            if baseline is None:
                baseline = fallback_prev_close(symbol)
                if baseline is not None:
                    fallback.append(symbol)

        if baseline is None:
            missing.append("{} 基线价".format(symbol))
            continue

        ccy = str(position.get("currency") or position.get("pnl_ccy") or "CNY").upper()
        multiplier = _ccy_to_cny(ccy, fx)
        side = str(position.get("side", "LONG")).strip().upper()
        direction = -1.0 if side == "SHORT" else 1.0
        quantity = abs(shares)
        pnl_cny += direction * quantity * (current - baseline) * multiplier
        baseline_market_cny += quantity * baseline * multiplier
        covered += 1

    total = len(active)
    if covered == 0:
        return {
            "pnl_cny": None, "return_pct": None, "prior_equity_cny": None,
            "covered": 0, "total": total, "missing": missing,
            "fallback": fallback, "entry_based": entry_based, "status": "missing",
            "session_date": session_date.isoformat(),
        }

    complete = covered == total
    prior_equity_cny = cash_cny + baseline_market_cny if complete else None
    return_pct = pnl_cny / prior_equity_cny * 100 if prior_equity_cny and prior_equity_cny > 0 else None
    return {
        "pnl_cny": pnl_cny, "return_pct": return_pct,
        "prior_equity_cny": prior_equity_cny,
        "covered": covered, "total": total, "missing": missing,
        "fallback": fallback, "entry_based": entry_based,
        "status": "complete" if complete else "partial",
        "session_date": session_date.isoformat(),
    }


_CSI300_INDEX_ALIASES = {"000300.SH", "399300.SZ", "CSI300", "HS300"}
_CSI300_ETF_FALLBACK_ALIASES = {"510300.SH"}


def _benchmark_proxy_from_marks(marks, start_dt, live_quotes=None):
    """Return one homogeneous CSI300 proxy series.

    Prefer true index points. ETF marks are allowed only as a full-series
    fallback, because ETF prices are in CNY/share while the index is points.
    Mixing the two units creates impossible benchmark returns.
    """
    index_rows = []
    etf_rows = []
    for r in marks or []:
        sym = str(r.get("symbol", "")).strip().upper()
        if sym not in _CSI300_INDEX_ALIASES and sym not in _CSI300_ETF_FALLBACK_ALIASES:
            continue
        dt = _ashare_curve_timestamp(
            _parse_dt(r.get("ts")),
            trade_date=r.get("trade_date"),
            allow_session_close=True,
        )
        px = _mark_price(r)
        if not dt or px is None:
            continue
        if start_dt and dt < start_dt:
            continue
        target = index_rows if sym in _CSI300_INDEX_ALIASES else etf_rows
        target.append({"dt": dt, "value": px, "symbol": sym})
    rows = index_rows if index_rows else etf_rows
    if index_rows:
        live_index = None
        for alias in ("399300.SZ", "000300.SH"):
            candidate = (live_quotes or {}).get(alias)
            if candidate and _positive_number(candidate.get("price")) is not None:
                live_index = candidate
                break
        if live_index:
            live_dt = _ashare_curve_timestamp(
                _parse_dt(live_index.get("as_of")) or datetime.datetime.now(),
                trade_date=live_index.get("trade_date"),
                allow_session_close=True,
            )
            if live_dt and (not start_dt or live_dt >= start_dt):
                rows.append({
                    "dt": live_dt,
                    "value": _positive_number(live_index.get("price")),
                    "symbol": "399300.SZ",
                    "source": live_index.get("source"),
                })
    elif not etf_rows:
        live_index = (live_quotes or {}).get("399300.SZ")
        live_price = _positive_number(
            live_index.get("price") if live_index else None
        )
        if live_price is not None:
            live_dt = _ashare_curve_timestamp(
                _parse_dt(live_index.get("as_of")) or datetime.datetime.now(),
                trade_date=live_index.get("trade_date"),
                allow_session_close=True,
            )
            if live_dt and (not start_dt or live_dt >= start_dt):
                rows = [{
                    "dt": live_dt,
                    "value": live_price,
                    "symbol": "399300.SZ",
                    "source": live_index.get("source"),
                }]
    rows.sort(key=lambda x: x["dt"])
    compressed = []
    for row in rows:
        if compressed and compressed[-1]["dt"] == row["dt"]:
            compressed[-1] = row
        else:
            compressed.append(row)
    return compressed


def _initial_principal(acc):
    if not isinstance(acc, dict):
        return 100000.0
    for key in ("initial_capital_cny", "principal_cny", "hwm_cny", "equity_cny"):
        value = _to_float(acc.get(key), 0.0)
        if value > 0:
            return value
    return 100000.0


def _managed_available_cash(acc, starting_eq, deployed_cost):
    """Return consolidated managed cash without double-counting custody."""
    if not isinstance(acc, dict):
        return max(float(starting_eq) - float(deployed_cost), 0.0)
    if acc.get("account_truth_mode") == "COLIN_CONFIRMED_INTERNAL_LEDGER":
        if acc.get("available_capital") is None:
            raise ValueError("internal ledger available_capital is missing")
        return _to_float(acc["available_capital"], 0.0)
    venues = acc.get("venues") or {}
    custody = acc.get("cash_custody") or {}
    venue_cash = venues.get("cash_cny")
    if venue_cash is not None:
        return (
            _to_float(venue_cash, 0.0)
            + _to_float(custody.get("external_managed_cash_cny"), 0.0)
        )
    consolidated_cash = custody.get("consolidated_available_capital_cny")
    if consolidated_cash is not None:
        return _to_float(consolidated_cash, 0.0)
    available = acc.get("available_capital")
    if available is not None:
        return _to_float(available, 0.0)
    return max(float(starting_eq) - float(deployed_cost), 0.0)


def _performance_principal(acc, starting_eq):
    """Zero/negative net contributions must not fall back to account equity."""
    for key in ("contributed_capital_cny", "principal_cny"):
        if acc.get(key) is not None:
            return _to_float(acc[key], 0.0)
    return float(starting_eq)


def _principal_return_note(principal):
    return " · 本金收益率N/A（净投入本金非正）" if principal <= 0 else ""


def _internal_today_benchmark_curve(marks, live_quotes, session_date):
    """Build today's CSI300 return from the same prior-close observation window."""
    live = None
    for alias in ("399300.SZ", "000300.SH"):
        candidate = (live_quotes or {}).get(alias)
        if not isinstance(candidate, dict):
            continue
        quote_date = _quote_session_date(
            candidate.get("trade_date") or candidate.get("as_of")
        )
        if (
            quote_date == session_date
            and candidate.get("stale") is False
            and _positive_number(candidate.get("price")) is not None
        ):
            live = candidate
            break
    baseline = _positive_number((live or {}).get("prev_close"))
    if baseline is None:
        return []
    start_dt = datetime.datetime.combine(session_date, datetime.time(9, 30))
    rows = [{"dt": start_dt, "value": 0.0}]
    for row in marks or []:
        symbol = str(row.get("symbol") or "").strip().upper()
        if symbol not in _CSI300_INDEX_ALIASES:
            continue
        visible_dt = _ashare_curve_timestamp(
            _parse_dt(row.get("ts")),
            trade_date=row.get("trade_date"),
            allow_session_close=True,
        )
        price = _mark_price(row)
        if visible_dt is None or visible_dt.date() != session_date or price is None:
            continue
        rows.append({"dt": visible_dt, "value": (price / baseline - 1.0) * 100.0})
    if live is not None:
        live_dt = _ashare_curve_timestamp(
            _parse_dt(live.get("as_of")),
            trade_date=live.get("trade_date"),
            allow_session_close=True,
        )
        if live_dt is None:
            return rows
        rows.append({
            "dt": live_dt,
            "value": (_positive_number(live.get("price")) / baseline - 1.0) * 100.0,
        })
    return [
        {"dt": key, "value": value}
        for key, value in sorted({row["dt"]: row["value"] for row in rows}.items())
    ]


def _internal_today_curve_data(
    acc, positions, fills, cash_events, marks, live_quotes, current_equity_cny,
):
    """Build a same-day path from prior-close inventory and complete mark groups.

    External flows change the asset path but never the simple return numerator.
    A missing receipt timestamp uses the internal ledger's conservative report-time
    accounting convention and is explicitly flagged as unsuitable for exact TWR.
    """
    daily = _internal_daily_account_pnl(
        positions, fills, cash_events, live_quotes, marks,
        _managed_available_cash(
            acc,
            _to_float(acc.get("equity_cny"), 0.0),
            _to_float(acc.get("deployed"), 0.0),
        ),
    )
    if daily.get("status") != "complete":
        return {
            "points": [], "benchmark": [], "status": "missing",
            "missing": daily.get("missing") or [], "exact_twr": False,
        }
    session_date = datetime.date.fromisoformat(daily["session_date"])
    start_equity = _positive_number(daily.get("prior_equity_cny"))
    if start_equity is None:
        return {
            "points": [], "benchmark": [], "status": "missing",
            "missing": ["期初权益"], "exact_twr": False,
        }

    active_fills, fill_error = _effective_internal_fills(fills)
    active_cash, cash_error = _effective_internal_cash_events(cash_events)
    if fill_error or cash_error:
        return {
            "points": [], "benchmark": [], "status": "missing",
            "missing": [value for value in (fill_error, cash_error) if value],
            "exact_twr": False,
        }
    day_fills = [event for event in active_fills if event["filled"].date() == session_date]
    day_cash = [event for event in active_cash if event["effective_date"] == session_date]
    opening_qty = {
        row["symbol"]: Decimal(str(row["opening_qty"]))
        for row in daily.get("rows") or []
    }
    baseline = {
        row["symbol"]: Decimal(str(row["baseline"]))
        for row in daily.get("rows") or []
        if row.get("baseline") is not None
    }
    opening_market = sum(
        (opening_qty[symbol] * baseline[symbol] for symbol in opening_qty if opening_qty[symbol] > 0),
        Decimal("0"),
    )
    dividend_total = Decimal(str(daily.get("dividend_added_cny") or 0.0))
    external_events = []
    timing_uncertain = False
    for event in day_cash:
        if event["type"] not in {"DEPOSIT", "WITHDRAWAL"}:
            continue
        raw = next(
            (item for item in cash_events or [] if item.get("event_id") == event["event_id"]),
            {},
        )
        observed = raw.get("received_at_bj") or raw.get("reported_at_bj")
        event_dt = _dt_to_bj(_parse_dt(observed))
        if event_dt is None:
            continue
        if not raw.get("received_at_bj"):
            timing_uncertain = True
        event_dt = event_dt.replace(tzinfo=None)
        signed = -event["amount"] if event["type"] == "WITHDRAWAL" else event["amount"]
        external_events.append((event_dt, signed))

    mark_groups = {}
    for row in marks or []:
        symbol = str(row.get("symbol") or "").strip().upper()
        if symbol in _CSI300_INDEX_ALIASES:
            continue
        visible_dt = _ashare_curve_timestamp(
            _parse_dt(row.get("ts")),
            trade_date=row.get("trade_date"),
            allow_session_close=True,
        )
        price = _mark_price(row)
        if visible_dt is None or visible_dt.date() != session_date or price is None:
            continue
        mark_groups.setdefault(visible_dt, {})[symbol] = Decimal(str(price))

    def event_dt(event):
        value = _dt_to_bj(event["filled"])
        return value.replace(tzinfo=None) if value and value.tzinfo else value

    start_dt = datetime.datetime.combine(session_date, datetime.time(9, 30))
    points = [{"dt": start_dt, "equity": start_equity, "ret_pct": 0.0}]
    for point_dt, prices in sorted(mark_groups.items()):
        holdings = dict(opening_qty)
        trade_cash = Decimal("0")
        confirmed_fees = Decimal("0")
        for event in day_fills:
            if event_dt(event) > point_dt:
                continue
            multiplier = Decimal("7.10") if event["currency"] == "USD" else Decimal("1")
            gross = event["qty"] * event["price"] * multiplier
            fee = event["fee"]
            confirmed_fees += fee
            if event["side"] == "BUY":
                holdings[event["symbol"]] = holdings.get(event["symbol"], Decimal("0")) + event["qty"]
                trade_cash -= gross
            else:
                holdings[event["symbol"]] = holdings.get(event["symbol"], Decimal("0")) - event["qty"]
                trade_cash += gross
        required = {symbol for symbol, qty in holdings.items() if qty > 0}
        if not required or not required.issubset(prices):
            continue
        marked = sum((holdings[symbol] * prices[symbol] for symbol in required), Decimal("0"))
        pnl = marked + trade_cash - opening_market + dividend_total - confirmed_fees
        external = sum((amount for observed, amount in external_events if observed <= point_dt), Decimal("0"))
        points.append({
            "dt": point_dt,
            "equity": float(Decimal(str(start_equity)) + pnl + external),
            "ret_pct": float(pnl / Decimal(str(start_equity)) * Decimal("100")),
        })

    live_times = []
    for position in positions or []:
        symbol = str(position.get("symbol") or "").strip().upper()
        quote = (live_quotes or {}).get(symbol, {})
        quote_dt = _ashare_curve_timestamp(
            _parse_dt(quote.get("as_of")),
            trade_date=quote.get("trade_date"),
            allow_session_close=True,
        )
        if quote_dt is not None and quote_dt.date() == session_date:
            live_times.append(quote_dt)
    final_dt = max(live_times) if live_times else max(
        (point["dt"] for point in points), default=start_dt
    )
    final_equity = _positive_number(current_equity_cny)
    if final_equity is None:
        final_equity = (
            start_equity + float(daily["pnl_cny"])
            + float(daily.get("external_flow_excluded_cny") or 0.0)
        )
    final_point = {
        "dt": final_dt,
        "equity": final_equity,
        "ret_pct": float(daily["pnl_cny"]) / start_equity * 100.0,
    }
    by_dt = {point["dt"]: point for point in points}
    by_dt[final_dt] = final_point
    points = [by_dt[key] for key in sorted(by_dt)]
    return {
        "points": points,
        "benchmark": _internal_today_benchmark_curve(marks, live_quotes, session_date),
        "status": "complete",
        "session_date": session_date.isoformat(),
        "start_equity_cny": start_equity,
        "daily_pnl_cny": daily["pnl_cny"],
        "return_definition": "DAILY_PNL_OVER_PRIOR_CLOSE_EQUITY",
        "exact_twr": False,
        "cash_flow_timing_uncertain": timing_uncertain,
    }


def _curve_effective_fill_rows(fills):
    """Keep legacy rows while collapsing internal correction chains to one event."""
    active, error = _effective_internal_fills(fills)
    if error:
        return [
            row for row in (fills or [])
            if not (
                isinstance(row, dict)
                and str(row.get("source") or "").strip() == "COLIN_CONFIRMED"
                and str(row.get("fill_id") or "").strip()
            )
        ]
    active_ids = {event["fill_id"] for event in active}
    selected = []
    seen_internal = set()
    for row in fills or []:
        internal_id = (
            str(row.get("fill_id") or "").strip()
            if isinstance(row, dict)
            and str(row.get("source") or "").strip() == "COLIN_CONFIRMED"
            else ""
        )
        if not internal_id:
            selected.append(row)
        elif internal_id in active_ids and internal_id not in seen_internal:
            selected.append(row)
            seen_internal.add(internal_id)
    return selected


def _portfolio_curve_data(
    acc,
    fills,
    marks,
    live_quotes,
    position_transfers=None,
    current_equity_cny=None,
):
    """Derive RMB equity curve from account/fills/marks without mutating state."""
    fx = _to_float(acc.get("fx_usdcny_assumption") if isinstance(acc, dict) else None, 7.10) or 7.10

    fill_events = []
    for r in _curve_effective_fill_rows(fills):
        dt = _parse_dt(r.get("ts"))
        sym = str(r.get("symbol", "")).strip().upper()
        side = str(r.get("side", "")).strip().upper()
        shares = _to_float(r.get("shares"), 0.0)
        px = _fill_price(r)
        if not dt or not sym or shares <= 0 or px is None:
            continue
        ccy = str(r.get("ccy") or r.get("currency") or "CNY").upper()
        cost_cny = _to_float(r.get("cost_cny"), shares * px * _ccy_to_cny(ccy, fx))
        fill_events.append({
            "dt": dt, "symbol": sym, "side": side, "shares": shares,
            "price": px, "ccy": ccy, "cost_cny": cost_cny,
        })
    fill_events.sort(key=lambda x: x["dt"])
    transfer_events = []
    for row in position_transfers or []:
        dt = _parse_dt(row.get("ts"))
        sym = str(row.get("symbol", "")).strip().upper()
        shares = _to_float(row.get("shares"), 0.0)
        px = _positive_number(row.get("fair_value_price"))
        if not dt or not sym or shares <= 0 or px is None:
            continue
        ccy = str(row.get("ccy") or "CNY").upper()
        cost_cny = _to_float(row.get("cost_basis_cny"), shares * px * _ccy_to_cny(ccy, fx))
        transfer_events.append({
            "dt": dt,
            "symbol": sym,
            "shares": shares,
            "price": px,
            "ccy": ccy,
            "cost_cny": cost_cny,
        })
    transfer_events.sort(key=lambda x: x["dt"])

    if not fill_events and not transfer_events:
        return {"points": [], "first_dt": None, "last_dt": None, "note": "暂无成交记录"}

    book_start_dt = min(
        event["dt"] for event in (fill_events + transfer_events)
    )

    mark_events = []
    for r in marks or []:
        dt = _parse_dt(r.get("ts"))
        sym = str(r.get("symbol", "")).strip().upper()
        px = _mark_price(r)
        if not dt or not sym or px is None:
            continue
        if dt < book_start_dt:
            continue
        ccy = str(r.get("ccy") or r.get("currency") or "CNY").upper()
        visible_dt = _ashare_curve_timestamp(
            dt,
            trade_date=r.get("trade_date"),
            allow_session_close=True,
        )
        mark_events.append({
            "dt": dt,
            "visible_dt": visible_dt,
            "symbol": sym,
            "price": px,
            "ccy": ccy,
        })
    mark_events.sort(key=lambda x: x["dt"])

    cap_events = []
    explicit_initial_principal = _positive_number(
        acc.get("initial_capital_cny") if isinstance(acc, dict) else None
    )
    initial_principal = (
        explicit_initial_principal
        if explicit_initial_principal is not None
        else _initial_principal(acc)
    )
    seen_cash_event_ids = set()
    for ev in (acc.get("capital_events", []) if isinstance(acc, dict) else []):
        event_type = ev.get("type")
        if event_type not in {"capital_injection", "external_deposit", "external_withdrawal"}:
            continue
        cash_event_id = ev.get("cash_event_id")
        if cash_event_id:
            if cash_event_id in seen_cash_event_ids:
                continue
            seen_cash_event_ids.add(cash_event_id)
        dt = _parse_dt(ev.get("date"))
        if event_type in {"external_deposit", "external_withdrawal"}:
            amount = _to_float(ev.get("signed_amount_cny"), 0.0)
        else:
            amount = _to_float(ev.get("amount_cny"), 0.0)
        after = _to_float(ev.get("principal_after_cny"), 0.0)
        if dt and amount:
            cap_events.append({"dt": dt, "amount": amount, "after": after})
    cap_events.sort(key=lambda x: x["dt"])
    if explicit_initial_principal is None and cap_events:
        first_after = _to_float(cap_events[0].get("after"), 0.0)
        first_amount = _to_float(cap_events[0].get("amount"), 0.0)
        if first_after > first_amount:
            initial_principal = first_after - first_amount

    timeline = []
    timeline.extend((x["dt"], "fill", x) for x in fill_events)
    timeline.extend((x["dt"], "transfer", x) for x in transfer_events)
    timeline.extend((x["dt"], "mark", x) for x in mark_events)
    timeline.extend((x["dt"], "capital", x) for x in cap_events)

    for sym, q in (live_quotes or {}).items():
        if not isinstance(q, dict):
            continue
        px = _positive_number(q.get("price"))
        if px is not None:
            quote_dt = _parse_dt(q.get("as_of")) or datetime.datetime.now()
            visible_dt = _ashare_curve_timestamp(
                quote_dt,
                trade_date=q.get("trade_date"),
                allow_session_close=True,
            )
            timeline.append((quote_dt, "mark", {
                "dt": quote_dt,
                "visible_dt": visible_dt,
                "symbol": sym,
                "price": px,
                "ccy": "CNY",
            }))
    timeline.sort(
        key=lambda x: (
            x[0],
            {"capital": 0, "transfer": 1, "fill": 2, "mark": 3}.get(x[1], 9),
        )
    )

    cash = initial_principal
    nav_units = initial_principal if initial_principal > 0 else 1.0
    holdings = {}
    prices = {}
    currencies = {}
    points = []

    def equity_at():
        marked = 0.0
        for sym, sh in holdings.items():
            if abs(sh) <= 0.000001:
                continue
            px = prices.get(sym)
            if px is not None:
                marked += sh * px * _ccy_to_cny(currencies.get(sym, "CNY"), fx)
        return cash + marked

    for dt, typ, item in timeline:
        if typ == "capital":
            amount = _to_float(item.get("amount"), 0.0)
            eq_before = equity_at()
            unit_nav = eq_before / nav_units if nav_units else 1.0
            cash += amount
            if amount != 0 and unit_nav > 0:
                nav_units += amount / unit_nav
        elif typ in {"fill", "transfer"}:
            sym = item["symbol"]
            sh = item["shares"]
            prices[sym] = item["price"]
            currencies[sym] = item.get("ccy") or currencies.get(sym, "CNY")
            if typ == "fill" and item["side"] == "SELL":
                holdings[sym] = holdings.get(sym, 0.0) - sh
                cash += item["cost_cny"]
            else:
                holdings[sym] = holdings.get(sym, 0.0) + sh
                cash -= item["cost_cny"]
        elif typ == "mark":
            sym = item["symbol"]
            prices[sym] = item["price"]
            currencies[sym] = item.get("ccy") or currencies.get(sym, "CNY")
        eq = equity_at()
        visible_dt = (
            item.get("visible_dt")
            if typ == "mark"
            else _ashare_curve_timestamp(dt)
        )
        if eq > 0 and visible_dt is not None:
            unit_ret = (eq / nav_units - 1) * 100 if nav_units else 0.0
            points.append({"dt": visible_dt, "equity": eq, "ret_pct": unit_ret})

    points_by_timestamp = {}
    for point in points:
        points_by_timestamp[point["dt"]] = point
    compressed = [
        points_by_timestamp[point_dt]
        for point_dt in sorted(points_by_timestamp)
    ]
    reconciled_equity = _positive_number(current_equity_cny)
    if compressed and reconciled_equity is not None:
        compressed[-1]["equity"] = reconciled_equity
        compressed[-1]["ret_pct"] = (
            reconciled_equity / nav_units - 1
        ) * 100 if nav_units else 0.0
    return {
        "points": compressed,
        "first_dt": compressed[0]["dt"] if compressed else (
            fill_events[0]["dt"] if fill_events else transfer_events[0]["dt"]
        ),
        "last_dt": compressed[-1]["dt"] if compressed else None,
        "fx": fx,
        "note": (
            "fills.csv + position_transfers.csv + marks.csv + 当前 live quote 派生；"
            "末点与当前账户现金加实时持仓市值对账；"
            "仅保留 A股 09:30-11:30、13:00-15:00 交易时段，盘后快照归位至收盘点；"
            "公允价值转入不是券商成交，A股默认人民币计价"
        ),
    }


def _svg_curve(
    series,
    width=860,
    height=210,
    mode="asset",
    benchmark=None,
    x_domain=None,
):
    if not series:
        return _empty_curve_svg("暂无可绘制数据；等待成交或行情记录。")
    left, right, top, bottom = 54, 14, 18, 32
    plot_w = width - left - right
    plot_h = height - top - bottom
    visible_series = [p for p in series if _ashare_session_minute(p.get("dt")) is not None]
    visible_benchmark = [
        p for p in (benchmark or [])
        if _ashare_session_minute(p.get("dt")) is not None
    ]
    if not visible_series:
        return _empty_curve_svg("暂无 A 股交易时段内的可绘制数据。")
    series = visible_series
    benchmark = visible_benchmark
    domain_start = _dt_to_bj((x_domain or {}).get("start"))
    domain_end = _dt_to_bj((x_domain or {}).get("end"))
    fixed_x_domain = bool(domain_start and domain_end and domain_end > domain_start)
    compressed_lunch = fixed_x_domain and bool((x_domain or {}).get("compress_lunch"))
    session_dates = sorted({
        _dt_to_bj(p["dt"]).date()
        for p in (series + benchmark)
    })
    date_index = {day: index for index, day in enumerate(session_dates)}

    def trading_x(dt):
        bj_dt = _dt_to_bj(dt)
        if fixed_x_domain:
            if compressed_lunch:
                return _ashare_session_minute(bj_dt) - _ashare_session_minute(domain_start)
            return (bj_dt - domain_start).total_seconds() / 60.0
        return date_index[bj_dt.date()] * 240.0 + _ashare_session_minute(bj_dt)

    xs = [trading_x(p["dt"]) for p in series]
    ys = [float(p["value"]) for p in series]
    all_y = ys[:]
    if benchmark:
        all_y += [float(p["value"]) for p in benchmark]
    all_x = xs + [trading_x(p["dt"]) for p in benchmark]
    x_min, x_max = (
        (0.0, trading_x(domain_end))
        if fixed_x_domain else (min(all_x), max(all_x))
    )
    if x_max <= x_min:
        x_max = x_min + 1
    y_min, y_max = min(all_y), max(all_y)
    if mode == "return":
        max_abs = max(abs(y_min), abs(y_max), 0.25)
        y_min, y_max = -max_abs, max_abs
    elif abs(y_max - y_min) < 1e-9:
        pad = max(1.0, abs(y_max) * 0.01)
        y_min -= pad
        y_max += pad
    else:
        pad = (y_max - y_min) * 0.12
        y_min -= pad
        y_max += pad

    def xmap(dt):
        return left + (trading_x(dt) - x_min) / (x_max - x_min) * plot_w

    def ymap(v):
        return top + (y_max - float(v)) / (y_max - y_min) * plot_h

    def fmt_y(v):
        if mode == "asset":
            return "¥{:,.0f}".format(v)
        return "{:+.1f}%".format(v)

    def point_payload(points):
        out = []
        for point in points:
            dt = _dt_to_bj(point["dt"])
            out.append({
                "x": round(trading_x(dt), 4),
                "px": round(xmap(dt), 2),
                "py": round(ymap(point["value"]), 2),
                "value": round(float(point["value"]), 6),
                "ts": dt.isoformat(timespec="minutes"),
                "label": _fmt_curve_ts(dt),
            })
        return out

    def x_ticks():
        if fixed_x_domain:
            return [
                (xmap(tick_dt), tick_label)
                for tick_dt, tick_label in (x_domain.get("ticks") or [])
            ]
        if len(session_dates) == 1:
            ordered = sorted(series + benchmark, key=lambda p: p["dt"])
            if len(ordered) <= 1:
                chosen = ordered
            else:
                count = min(4, len(ordered))
                chosen = [ordered[round(i * (len(ordered) - 1) / (count - 1))] for i in range(count)]
            ticks = []
            seen = set()
            for point in chosen:
                dt = _dt_to_bj(point["dt"])
                key = dt.strftime("%H:%M")
                if key not in seen:
                    seen.add(key)
                    ticks.append((xmap(dt), key))
            return ticks

        count = min(6, len(session_dates))
        indexes = sorted({round(i * (len(session_dates) - 1) / (count - 1)) for i in range(count)})
        ticks = []
        for pos, index in enumerate(indexes):
            if pos == 0:
                raw_x = x_min
            elif pos == len(indexes) - 1:
                raw_x = x_max
            else:
                raw_x = min(x_max, max(x_min, index * 240.0 + 120.0))
            px = left + (raw_x - x_min) / (x_max - x_min) * plot_w
            ticks.append((px, session_dates[index].strftime("%m-%d")))
        return ticks

    def curve_path(points):
        if not fixed_x_domain or compressed_lunch:
            return _line_path([(xmap(p["dt"]), ymap(p["value"])) for p in points])
        parts = []
        previous_dt = None
        for point in points:
            point_dt = _dt_to_bj(point["dt"])
            crosses_lunch = bool(
                previous_dt
                and previous_dt.date() == point_dt.date()
                and previous_dt.time() <= datetime.time(11, 30)
                and point_dt.time() >= datetime.time(13, 0)
            )
            command = "M" if previous_dt is None or crosses_lunch else "L"
            parts.append("{} {:.1f},{:.1f}".format(
                command, xmap(point_dt), ymap(point["value"])
            ))
            previous_dt = point_dt
        return " ".join(parts)

    line_pts = [(xmap(p["dt"]), ymap(p["value"])) for p in series]
    bench_pts = [(xmap(p["dt"]), ymap(p["value"])) for p in (benchmark or [])]
    if mode == "return":
        max_abs = max(abs(y_min), abs(y_max))
        grid_vals = [-max_abs, -max_abs / 2, 0.0, max_abs / 2, max_abs]
    else:
        grid_vals = [y_min + (y_max - y_min) * i / 3 for i in range(4)]
    interaction_payload = {
        "mode": mode,
        "plot": {"left": left, "right": width - right, "top": top, "bottom": height - bottom},
        "x_domain": ({
            "start": domain_start.isoformat(timespec="minutes"),
            "end": domain_end.isoformat(timespec="minutes"),
        } if fixed_x_domain else None),
        "portfolio": point_payload(series),
        "benchmark": point_payload(benchmark or []),
    }
    parts = [
        '<svg class="portfolio-curve-svg" viewBox="0 0 {w} {h}" preserveAspectRatio="none" '
        'role="img" tabindex="0" aria-label="{lbl}">'.format(
            w=width, h=height, lbl=e("资产曲线" if mode == "asset" else "收益率曲线")),
        '<rect class="curve-bg" x="0" y="0" width="{w}" height="{h}" fill="#0e1322"/>'.format(w=width, h=height),
    ]
    for gv in grid_vals:
        y = ymap(gv)
        parts.append('<line class="curve-grid-line" x1="{l}" x2="{r}" y1="{y:.1f}" y2="{y:.1f}" stroke="#1e2742" stroke-width="1"/>'.format(
            l=left, r=width - right, y=y))
        parts.append('<text class="curve-axis-text curve-y-tick" x="8" y="{y:.1f}" fill="#6b7480" font-size="10" font-family="{font}" font-variant-numeric="tabular-nums" data-curve-text-anchor-x="8" data-curve-text-anchor-y="{y:.1f}">{txt}</text>'.format(
            y=y + 3, font=SVGFONT, txt=e(fmt_y(gv))))
    if mode == "return" and y_min <= 0 <= y_max:
        zy = ymap(0)
        parts.append('<line class="curve-zero-axis" x1="{l}" x2="{r}" y1="{y:.1f}" y2="{y:.1f}" stroke="#6b7480" stroke-width="1" stroke-dasharray="4 5" opacity=".55"/>'.format(
            l=left, r=width - right, y=zy))
    tick_entries = x_ticks()
    for index, (tick_x, tick_label) in enumerate(tick_entries):
        anchor = "start" if index == 0 else ("end" if index == len(tick_entries) - 1 else "middle")
        parts.append(
            '<line class="curve-x-grid" x1="{x:.1f}" x2="{x:.1f}" y1="{top}" y2="{bottom}" '
            'stroke="#1e2742" stroke-width="1" opacity=".58"/>'.format(
                x=tick_x, top=top, bottom=height - bottom
            )
        )
        parts.append(
            '<text class="curve-axis-text curve-x-tick" x="{x:.1f}" y="{y}" fill="#6b7480" font-size="10" '
            'text-anchor="{anchor}" font-family="{font}" data-curve-text-anchor-x="{x:.1f}" data-curve-text-anchor-y="{y}">{txt}</text>'.format(
                x=tick_x, y=height - 10, anchor=anchor, font=SVGFONT, txt=e(tick_label)
            )
        )
    if bench_pts:
        parts.append('<path class="curve-line curve-line-benchmark" d="{d}" fill="none" stroke="#8a929d" stroke-width="2" opacity=".82"/>'.format(
            d=curve_path(benchmark)))
    parts.append('<path class="curve-line curve-line-portfolio" d="{d}" fill="none" stroke="#46c98b" stroke-width="2.4"/>'.format(d=curve_path(series)))
    for p in line_pts[-1:]:
        parts.append('<circle class="curve-endpoint curve-endpoint-portfolio" cx="{:.1f}" cy="{:.1f}" r="3.5" fill="#46c98b" stroke="#0e1322" stroke-width="2"/>'.format(p[0], p[1]))
    if bench_pts:
        for p in bench_pts[-1:]:
            parts.append('<circle class="curve-endpoint curve-endpoint-benchmark" cx="{:.1f}" cy="{:.1f}" r="3" fill="#8a929d" stroke="#0e1322" stroke-width="2"/>'.format(p[0], p[1]))
    parts.extend([
        '<line class="curve-crosshair curve-crosshair-x" x1="0" x2="0" y1="{top}" y2="{bottom}" visibility="hidden"/>'.format(
            top=top, bottom=height - bottom
        ),
        '<line class="curve-crosshair curve-crosshair-y" x1="{left}" x2="{right}" y1="0" y2="0" visibility="hidden"/>'.format(
            left=left, right=width - right
        ),
        '<circle class="curve-hover-dot curve-hover-portfolio" r="4" visibility="hidden"/>',
        '<circle class="curve-hover-dot curve-hover-benchmark" r="3.5" visibility="hidden"/>',
        '<rect class="curve-interaction-layer" x="{left}" y="{top}" width="{width}" height="{height}" fill="transparent"/>'.format(
            left=left, top=top, width=plot_w, height=plot_h
        ),
        '<metadata class="curve-series-data">{payload}</metadata>'.format(
            payload=e(json.dumps(interaction_payload, ensure_ascii=False, separators=(",", ":")))
        ),
    ])
    parts.append('</svg>')
    return "".join(parts)


def _curve_range_defs():
    return [
        ("all", "全期", None),
        ("today", "今日", None),
        ("7d", "过去7日", datetime.timedelta(days=7)),
        ("1m", "过去1月", datetime.timedelta(days=31)),
        ("1y", "过去1年", datetime.timedelta(days=365)),
    ]


def _filter_curve_range(series, last_dt, delta):
    if not series or not last_dt or delta is None:
        return list(series or [])
    cutoff = last_dt - delta
    out = [p for p in series if p.get("dt") and p["dt"] >= cutoff]
    return out if out else list(series[:1])


def _filter_curve_today(series, today=None):
    """Keep only Beijing-today points that land in an A-share session.

    Curve inputs have already passed the mark-time normalization: lunch
    snapshots land at 11:30 and post-close snapshots at 15:00.  Rechecking
    the session here makes the dedicated tab immune to malformed or legacy
    points without changing the broader date-window behavior.
    """
    target_date = today or _bj_today()
    return [
        point for point in (series or [])
        if (point_dt := _dt_to_bj(point.get("dt")))
        and point_dt.date() == target_date
        and _ashare_session_minute(point_dt) is not None
    ]


def _rebase_return_series(series):
    """Rebase cumulative return points to the first valid point in the window."""
    if not series:
        return []
    base_nav = 1.0 + _to_float(series[0].get("value")) / 100.0
    if base_nav <= 0:
        return []
    rebased = []
    for point in series:
        nav = 1.0 + _to_float(point.get("value")) / 100.0
        row = dict(point)
        row["value"] = (nav / base_nav - 1.0) * 100.0
        rebased.append(row)
    return rebased


def _range_start_label(series, full_first_dt):
    if not series:
        return _fmt_curve_ts(full_first_dt)
    return _fmt_curve_ts(series[0].get("dt"))


def _inception_daily_sharpe(ret_series):
    if not ret_series:
        return None, 0
    by_day = {}
    for p in ret_series:
        dt = _dt_to_bj(p.get("dt"))
        if not dt:
            continue
        key = dt.date()
        prev = by_day.get(key)
        if prev is None or dt >= prev["dt"]:
            by_day[key] = {"dt": dt, "value": _to_float(p.get("value"))}
    daily = [by_day[k] for k in sorted(by_day)]
    if len(daily) < 3:
        return None, max(0, len(daily) - 1)
    returns = []
    prev_nav = 1.0 + daily[0]["value"] / 100.0
    for p in daily[1:]:
        nav = 1.0 + p["value"] / 100.0
        if prev_nav > 0 and nav > 0:
            returns.append(nav / prev_nav - 1.0)
        prev_nav = nav
    if len(returns) < 2:
        return None, len(returns)
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    if var <= 1e-12:
        return None, len(returns)
    return mean / (var ** 0.5) * (252 ** 0.5), len(returns)


def _fmt_sharpe(v):
    if v is None:
        return "--"
    return "{:+.2f}".format(v)


def _curve_panel(kind, range_key, series, stats_html, benchmark=None, x_domain=None):
    hidden = "" if (kind == "return" and range_key == "all") else " hidden"
    svg = _svg_curve(
        series,
        mode=("asset" if kind == "asset" else "return"),
        benchmark=benchmark,
        x_domain=x_domain,
    )
    legend = (
        '<div class="curve-legend" aria-hidden="true">'
        '<span><i class="curve-legend-dot portfolio"></i>{portfolio}</span>'
        + ('<span><i class="curve-legend-dot benchmark"></i>沪深300</span>' if benchmark else '')
        + '</div>'
    ).format(portfolio=("组合权益" if kind == "asset" else "组合收益"))
    tooltip = (
        '<div class="curve-tooltip" hidden role="status" aria-live="polite">'
        '<div class="curve-tooltip-time" data-role="time"></div>'
        '<div class="curve-tooltip-row" data-role="portfolio-row">'
        '<span><i class="curve-legend-dot portfolio"></i><b data-role="portfolio-label"></b></span>'
        '<strong data-role="portfolio-value"></strong></div>'
        '<div class="curve-tooltip-row" data-role="benchmark-row">'
        '<span><i class="curve-legend-dot benchmark"></i>沪深300</span>'
        '<strong data-role="benchmark-value"></strong></div>'
        '</div>'
    )
    return (
        '<div id="curve-pane-{kind}-{range}" class="curve-pane" role="tabpanel" '
        'data-curve-kind="{kind}" data-curve-range="{range}"{hidden}>'
        '<div class="curve-grid"><div class="curve-plot">{legend}{svg}{tooltip}</div>{stats}</div>'
        '</div>'
    ).format(
        kind=kind, range=range_key, hidden=hidden, legend=legend, svg=svg,
        tooltip=tooltip, stats=stats_html
    )


def render_portfolio_curve_module(
    acc,
    fills,
    marks,
    live_quotes,
    position_transfers=None,
    current_equity_cny=None,
    positions=None,
    cash_events=None,
    internal_truth_mode=False,
):
    data = _portfolio_curve_data(
        acc,
        fills,
        marks,
        live_quotes,
        position_transfers,
        current_equity_cny,
    )
    pts = data.get("points", [])
    if pts:
        asset_series = [{"dt": p["dt"], "value": p["equity"]} for p in pts]
        ret_series = _rebase_return_series([
            {"dt": p["dt"], "value": _to_float(p.get("ret_pct"))}
            for p in pts
        ])
    else:
        asset_series, ret_series = [], []

    internal_today = (
        _internal_today_curve_data(
            acc, positions or [], fills, cash_events or [], marks, live_quotes,
            current_equity_cny,
        )
        if internal_truth_mode else None
    )

    first_dt = data.get("first_dt")
    last_dt = data.get("last_dt") or (asset_series[-1]["dt"] if asset_series else None)
    bench_rows = (
        _benchmark_proxy_from_marks(marks, first_dt, live_quotes)
        if first_dt else []
    )
    bench_ret = []
    if bench_rows:
        base = bench_rows[0]["value"]
        if base:
            bench_ret = [
                {"dt": r["dt"], "value": (r["value"] / base - 1) * 100}
                for r in bench_rows
                if r["dt"] >= first_dt
            ]
    sharpe, sharpe_n = _inception_daily_sharpe(ret_series)
    sharpe_val = _fmt_sharpe(sharpe)

    panes = []
    ranges = _curve_range_defs()
    for range_key, range_label, delta in ranges:
        x_domain = _today_curve_x_domain() if range_key == "today" else None
        if (
            range_key == "today"
            and internal_today
            and internal_today.get("status") == "complete"
            and internal_today.get("session_date") == _bj_today().isoformat()
        ):
            today_points = internal_today.get("points") or []
            asset_window = [
                {"dt": point["dt"], "value": point["equity"]}
                for point in today_points
            ]
            ret_window = [
                {"dt": point["dt"], "value": point["ret_pct"]}
                for point in today_points
            ]
            bench_window = list(internal_today.get("benchmark") or [])
        elif range_key == "today" and internal_truth_mode:
            asset_window, ret_window, bench_window = [], [], []
        elif range_key == "today":
            asset_window = _filter_curve_today(asset_series)
            ret_window = _rebase_return_series(_filter_curve_today(ret_series))
            bench_window = _rebase_return_series(_filter_curve_today(bench_ret))
        else:
            asset_window = _filter_curve_range(asset_series, last_dt, delta)
            ret_window = _rebase_return_series(_filter_curve_range(ret_series, last_dt, delta))
            bench_window = _rebase_return_series(_filter_curve_range(bench_ret, last_dt, delta))
        if range_key != "today" and ret_window and bench_ret and not bench_window:
            bench_window = [bench_ret[-1]]

        asset_last = asset_window[-1]["value"] if asset_window else 0
        ret_last = ret_window[-1]["value"] if ret_window else 0
        bench_last = bench_window[-1]["value"] if bench_window else None
        today_empty = range_key == "today" and not asset_window
        asset_start = "--" if today_empty else _range_start_label(asset_window, first_dt)
        last_label = "--" if today_empty else _fmt_curve_ts(
            asset_window[-1]["dt"] if asset_window else last_dt
        )
        asset_val = "--" if today_empty else cny(asset_last)
        ret_val = "--" if today_empty else "{:+.2f}%".format(ret_last)
        bench_val = "{:+.2f}%".format(bench_last) if bench_last is not None else "--"

        asset_stats = (
            '<div class="curve-stats">'
            '<div class="curve-stat"><div class="cs-label">当前权益</div><div class="cs-val">{}</div></div>'
            '<div class="curve-stat"><div class="cs-label">窗口起点</div><div class="cs-val">{}</div></div>'
            '<div class="curve-stat"><div class="cs-label">最新点</div><div class="cs-val">{}</div></div>'
            '</div>'
        ).format(asset_val, e(asset_start), e(last_label))
        return_label = (
            "组合收益（期初权益简单口径）"
            if range_key == "today" and internal_truth_mode else "组合收益"
        )
        ret_stats = (
            '<div class="curve-stats">'
            '<div class="curve-stat"><div class="cs-label">{}</div><div class="cs-val">{}</div></div>'
            '<div class="curve-stat"><div class="cs-label">沪深300收益</div><div class="cs-val">{}</div></div>'
            '<div class="curve-stat"><div class="cs-label">动态夏普</div><div class="cs-val">{}</div></div>'
            '</div>'
        ).format(e(return_label), ret_val, e(bench_val), e(sharpe_val))
        panes.append(_curve_panel(
            "asset", range_key, asset_window, asset_stats, x_domain=x_domain
        ))
        panes.append(_curve_panel(
            "return", range_key, ret_window, ret_stats,
            benchmark=bench_window, x_domain=x_domain
        ))

    range_buttons = "".join(
        '<button class="curve-range" type="button" aria-selected="{sel}" data-curve-range="{key}">{label}</button>'.format(
            sel="true" if key == "all" else "false", key=e(key), label=e(label)
        )
        for key, label, _ in ranges
    )
    return (
        '<section class="curve-card" aria-label="组合曲线">'
        '<div class="curve-head">'
        '<span class="tick tick-cyan"></span>'
        '<span class="card-label">组合曲线</span>'
        '<div class="curve-controls">'
        '<div class="curve-ranges" role="tablist" aria-label="时间跨度筛选">{}</div>'
        '<div class="curve-tabs" role="tablist" aria-label="组合曲线切换">'
        '<button class="curve-tab" type="button" role="tab" aria-selected="false" data-curve-tab="asset">资产曲线</button>'
        '<button class="curve-tab" type="button" role="tab" aria-selected="true" data-curve-tab="return">收益率曲线</button>'
        '</div>'
        '</div></div>'
        '{}'
        '</section>'
    ).format(range_buttons, "".join(panes))


# ─── Phase 2a: Design Token CSS ───────────────────────────────────────────────
# All color/type/radius values from README §Design Tokens.
# .mono uses CIO-approved fallback chain (no CDN fonts).
CSS = """
/* ── Reset ─────────────────────────────────────── */
*{box-sizing:border-box;margin:0;padding:0}
html,body{margin:0;padding:0}

/* ── Theme tokens ───────────────────────────────── */
/* Keep the CIO desk dark by default.  The early head script only changes
   data-theme before the stylesheet is parsed, so a stored light preference
   does not flash the opposite canvas during navigation. */
:root,html[data-theme="dark"]{
  color-scheme:dark;
  --surface-page:#0a0e1a;--surface-card:#141a2b;--surface-raised:#0e1322;
  --surface-kpi:#121829;--surface-soft:#101626;--surface-panel:#10172a;
  --surface-inset:#0c1118;--border-subtle:#1e2742;--border:#28304a;
  --border-soft:#222c46;--border-strong:#2c3553;--text-primary:#e6eaf0;
  --text-strong:#d4dae2;--text:#c4ccd6;--text-muted:#8a929d;
  --text-dim:#6b7480;--text-quiet:#5e6671;--text-empty:#4a5663;
  --success:#46c98b;--danger:#f06363;--warning:#e0a93b;--info:#38bdf8;
  --curve-grid:#1e2742;--curve-axis:#6b7480;--curve-zero:#6b7480;
  --tooltip-bg:rgba(10,15,28,.96);--shadow:rgba(0,0,0,.28);
}
html[data-theme="light"]{
  color-scheme:light;
  --surface-page:#f3f6fa;--surface-card:#ffffff;--surface-raised:#f7f9fc;
  --surface-kpi:#f8fafc;--surface-soft:#f1f5f9;--surface-panel:#f8fafc;
  --surface-inset:#eef2f7;--border-subtle:#d9e1eb;--border:#c8d3e0;
  --border-soft:#dce4ee;--border-strong:#b8c6d6;--text-primary:#162033;
  --text-strong:#26344a;--text:#3d4c61;--text-muted:#5b6b80;
  --text-dim:#6f7f93;--text-quiet:#748398;--text-empty:#708096;
  --success:#168451;--danger:#c93636;--warning:#9a6500;--info:#0b6fb5;
  --curve-grid:#d9e2ec;--curve-axis:#62748a;--curve-zero:#718197;
  --tooltip-bg:rgba(255,255,255,.98);--shadow:rgba(37,55,77,.16);
}

/* ── Body + Page ────────────────────────────────── */
body{
  background:var(--surface-page);
  color:var(--text-primary);
  font:14px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',Roboto,Helvetica,Arial,sans-serif;
  -webkit-font-smoothing:antialiased;
  -moz-osx-font-smoothing:grayscale;
}
/* Phase 2a: CIO-approved mono chain — no CDN; Cascadia Code ships with Win11 */
.mono{
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
}
a{color:var(--info);text-decoration:none}

/* ── Scrollbar (design token spec) ──────────────── */
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-thumb{background:var(--border-strong);border-radius:5px;border:2px solid var(--surface-card)}
::-webkit-scrollbar-thumb:hover{background:var(--text-dim)}
::-webkit-scrollbar-track{background:transparent}

/* ── Glow pulse (header dot) ────────────────────── */
@keyframes glowpulse{0%,100%{opacity:1}50%{opacity:.45}}

/* ── Page wrapper ───────────────────────────────── */
.page{
  max-width:1680px;
  margin:0 auto;
  padding:28px 28px 64px;
  min-height:100vh;
}

/* ── Header + theme control ─────────────────────── */
.desk-header{display:flex;align-items:center;gap:16px;flex-wrap:wrap;padding-bottom:16px;border-bottom:1px solid var(--border-subtle);margin-bottom:14px}
.desk-header-title{font-size:18px;font-weight:600;letter-spacing:.2px;margin:0;color:var(--text-primary)}
.desk-header-sep{color:var(--text-quiet);font-weight:400}
.desk-header-date{font-size:12px;color:var(--text-muted)}
.desk-header-actions{margin-left:auto;display:flex;align-items:center;justify-content:flex-end;gap:14px;flex:1 1 300px;min-width:0;flex-wrap:wrap}
.desk-refresh{display:inline-flex;align-items:center;gap:7px;font-size:11.5px;color:var(--text-quiet);white-space:nowrap}
.desk-live-dot{width:5px;height:5px;border-radius:50%;background:var(--success)}
.desk-header-pulse{position:relative;display:inline-flex;width:9px;height:9px;flex-shrink:0}
.desk-header-pulse-core{position:absolute;inset:0;border-radius:50%;background:var(--success);animation:glowpulse 2.4s ease-in-out infinite}
.desk-header-pulse-halo{position:absolute;inset:-4px;border-radius:50%;background:var(--success);opacity:.18}
.theme-toggle{display:inline-flex;align-items:center;gap:8px;color:var(--text);font-size:12px;font-weight:600;white-space:nowrap;cursor:pointer;user-select:none}
.theme-toggle-input{appearance:none;-webkit-appearance:none;position:relative;width:38px;height:22px;margin:0;border:1px solid var(--border-strong);border-radius:999px;background:var(--surface-inset);cursor:pointer;transition:background .16s,border-color .16s,box-shadow .16s;flex:0 0 auto}
.theme-toggle-input::after{content:"";position:absolute;top:3px;left:3px;width:14px;height:14px;border-radius:50%;background:var(--text-muted);box-shadow:0 1px 2px var(--shadow);transition:transform .16s,background .16s}
.theme-toggle-input:checked{background:var(--info);border-color:var(--info)}
.theme-toggle-input:checked::after{transform:translateX(16px);background:#fff}
:focus-visible{outline:2px solid var(--info);outline-offset:2px}
.theme-toggle-input:focus-visible{box-shadow:0 0 0 3px color-mix(in srgb,var(--info) 28%,transparent)}

/* ── Card base ──────────────────────────────────── */
.card{
  background:#141a2b;
  border:1px solid #28304a;
  border-radius:12px;
  padding:18px 20px 20px;
  min-width:0;
}

/* ── Card header row pattern ────────────────────── */
/* tick(3×13px) + uppercase label + optional right meta */
.card-hd{display:flex;align-items:center;gap:10px;margin-bottom:14px;min-width:0;flex-wrap:wrap}
.card-hd-tight{display:flex;align-items:center;gap:10px;margin-bottom:6px;min-width:0;flex-wrap:wrap}
.tick{flex-shrink:0;width:3px;height:13px;border-radius:2px}
.tick-green{background:#46c98b}
.tick-red{background:#f06363}
.tick-amber{background:#e0a93b}
.tick-cyan{background:#38bdf8}
.card-label{
  font-size:12px;font-weight:600;letter-spacing:.5px;
  color:#c4ccd6;text-transform:uppercase;
}
.card-meta{
  margin-left:auto;
  font-size:11px;color:#6b7480;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
  min-width:0;overflow-wrap:anywhere;
}

/* ── KPI Tiles ──────────────────────────────────── */
.kpi-row{
  display:grid;
  grid-template-columns:repeat(6,1fr);
  gap:10px;
  margin-top:14px;
}
.kpi-tile{
  padding:14px 15px;
  border:1px solid #222c46;
  border-radius:10px;
  background:#121829;
}
.kpi-tile .kt-label{
  font-size:11px;letter-spacing:.3px;color:#7b838e;line-height:1.4;
}
.kpi-tile .kt-val{
  font-size:25px;font-weight:500;margin-top:5px;letter-spacing:-.5px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
  color:#e6eaf0;
}
.kpi-tile .kt-sub{
  font-size:10.5px;color:#5e6671;margin-top:4px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
}
.kt-val-green{color:#46c98b!important}
.kt-val-red{color:#f06363!important}
.kt-val-muted{color:#aab2bd!important}
/* floor-distance progress bar */
.kt-bar{height:3px;border-radius:2px;background:#1e2742;margin-top:8px;overflow:hidden}
.kt-bar-fill{height:100%;background:linear-gradient(90deg,#46c98b,#2f9d6c)}

/* ── Portfolio Curve Module ─────────────────────── */
.curve-card{
  margin-top:12px;padding:14px 16px 12px;
  background:#141a2b;border:1px solid #28304a;border-radius:12px;
}
.curve-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.curve-controls{margin-left:auto;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.curve-tabs,.curve-ranges{display:inline-flex;gap:6px;flex-wrap:wrap}
.curve-tab,.curve-range{
  appearance:none;border:1px solid #28304a;border-radius:7px;
  background:#0e1322;color:#8a929d;font-size:11px;font-weight:600;
  padding:6px 10px;cursor:pointer;
}
.curve-tab[aria-selected="true"],.curve-range[aria-selected="true"]{
  color:#e6eaf0;background:rgba(56,189,248,.12);border-color:rgba(56,189,248,.55);
}
.curve-pane{display:block}
.curve-pane[hidden]{display:none}
.curve-grid{
  display:grid;grid-template-columns:minmax(0,1fr) 190px;
  gap:14px;align-items:stretch;
}
.curve-plot{
  min-height:210px;border:1px solid #222c46;border-radius:8px;
  position:relative;background:#0e1322;overflow:hidden;cursor:crosshair;
}
.curve-plot svg{display:block;width:100%;height:210px;outline:none;touch-action:pan-y}
.curve-plot svg:focus-visible{box-shadow:inset 0 0 0 1px rgba(56,189,248,.7)}
.curve-line{pointer-events:none}
.curve-interaction-layer{pointer-events:all}
.curve-crosshair{
  stroke:#aab2bd;stroke-width:1;stroke-dasharray:3 4;opacity:.62;pointer-events:none;
}
.curve-hover-dot{pointer-events:none;stroke:#0e1322;stroke-width:2}
.curve-hover-portfolio{fill:#46c98b}
.curve-hover-benchmark{fill:#8a929d}
.curve-legend{
  position:absolute;z-index:2;top:8px;right:10px;display:flex;align-items:center;gap:12px;
  padding:4px 7px;border:1px solid rgba(40,48,74,.82);border-radius:6px;
  background:rgba(14,19,34,.88);color:#8a929d;font-size:10px;pointer-events:none;
}
.curve-legend span,.curve-tooltip-row span{display:inline-flex;align-items:center;gap:5px}
.curve-legend-dot{display:inline-block;width:7px;height:7px;border-radius:50%;flex:0 0 auto}
.curve-legend-dot.portfolio{background:#46c98b}
.curve-legend-dot.benchmark{background:#8a929d}
.curve-tooltip{
  position:absolute;z-index:4;min-width:180px;padding:9px 10px;border:1px solid #35405f;
  border-radius:7px;background:rgba(10,15,28,.96);box-shadow:0 8px 24px rgba(0,0,0,.28);
  color:#d9dee7;font-size:11px;line-height:1.35;pointer-events:none;
  font-variant-numeric:tabular-nums;
}
.curve-tooltip[hidden]{display:none}
.curve-tooltip-time{color:#8a929d;margin-bottom:6px;font-family:'Cascadia Code','Consolas',monospace}
.curve-tooltip-row{display:flex;align-items:center;justify-content:space-between;gap:18px;margin-top:4px}
.curve-tooltip-row strong{color:#eef2f7;font-family:'Cascadia Code','Consolas',monospace;font-weight:600}
.curve-stats{
  display:grid;grid-template-columns:1fr;gap:8px;
}
.curve-stat{
  border:1px solid #222c46;border-radius:8px;background:#10172a;
  padding:10px 11px;min-width:0;
}
.curve-stat .cs-label{font-size:10.5px;color:#7b838e;line-height:1.35}
.curve-stat .cs-val{
  margin-top:4px;font-size:16px;color:#e6eaf0;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
}
.curve-empty{
  height:210px;display:flex;align-items:center;justify-content:center;
  color:#7b838e;font-size:12px;text-align:center;padding:0 18px;
}

/* ── First-screen workbench ────────────────────── */
.top-grid{
  display:grid;
  grid-template-columns:minmax(0,1.18fr) minmax(440px,.82fr);
  gap:16px;
  align-items:start;
  margin-top:16px;
}

/* ── Main stack grid ────────────────────────────── */
.main-stack{display:flex;flex-direction:column;gap:16px;margin-top:18px}

/* ── Industry ETF expression lane ───────────────── */
.etf-lane-card{border-width:1px;background:var(--surface-card)}
.etf-lane-card.etf-lane-unclosed{border-color:color-mix(in srgb,var(--danger) 68%,var(--border));box-shadow:inset 3px 0 0 var(--danger)}
.etf-lane-card.etf-lane-closed{border-color:color-mix(in srgb,var(--success) 52%,var(--border));box-shadow:inset 3px 0 0 var(--success)}
.etf-lane-banner{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;padding:10px 12px;border:1px solid var(--border-soft);border-radius:8px;background:var(--surface-inset)}
.etf-lane-unclosed .etf-lane-banner{border-color:color-mix(in srgb,var(--danger) 42%,var(--border));background:color-mix(in srgb,var(--danger) 8%,var(--surface-inset))}
.etf-lane-banner>strong{font-size:17px;color:var(--text-primary)}
.etf-lane-unclosed .etf-lane-banner>strong{color:var(--danger)}
.etf-lane-banner>span{font-size:12px;color:var(--text-muted)}
.etf-lane-banner b{color:var(--text-primary);font-weight:600}
.etf-lane-metrics{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px;margin-top:10px}
.etf-lane-metric{padding:9px 10px;border:1px solid var(--border-soft);border-radius:7px;background:var(--surface-panel);min-width:0}
.etf-lane-metric span{display:block;font-size:10.5px;color:var(--text-muted)}
.etf-lane-metric strong{display:block;margin-top:2px;color:var(--text-primary);font-size:16px;font-weight:600;overflow-wrap:anywhere}
.etf-lane-details{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(160px,.5fr);gap:8px;margin-top:10px}
.etf-lane-detail{display:grid;grid-template-columns:92px minmax(0,1fr);gap:10px;padding:8px 10px;border-top:1px solid var(--border-subtle);min-width:0}
.etf-lane-detail-wide{grid-column:1/-1}
.etf-lane-detail span{font-size:10.5px;color:var(--text-muted)}
.etf-lane-detail strong{font-size:11.5px;color:var(--text);font-weight:500;overflow-wrap:anywhere}
.etf-route-table{margin-top:12px;border:1px solid var(--border-soft);border-radius:8px;overflow-x:auto}
.etf-route-head,.etf-route-row{display:grid;grid-template-columns:minmax(130px,1fr) minmax(150px,1fr) minmax(150px,.8fr) minmax(170px,1fr);gap:10px;min-width:720px;padding:8px 10px}
.etf-route-head{background:var(--surface-inset);color:var(--text-muted);font-size:10.5px;font-weight:600}
.etf-route-row{border-top:1px solid var(--border-subtle);color:var(--text);font-size:11.5px}

/* ── Section divider (below-the-fold label) ──────── */
.section-divider{
  display:flex;align-items:center;gap:14px;
  margin:34px 0 16px;
}
.section-divider span.sd-label{
  font-size:11px;font-weight:600;letter-spacing:.8px;
  color:#6b7480;text-transform:uppercase;white-space:nowrap;
}
.section-divider span.sd-line{flex:1;height:1px;background:#1e2742}

/* ── Pill / Badge ───────────────────────────────── */
/* semantic pill: text/bg/border per kind */
.pill{
  display:inline-block;
  font-size:10px;font-weight:600;letter-spacing:.2px;line-height:1.4;
  padding:2px 9px;border-radius:11px;border:1px solid;
  white-space:nowrap;word-break:keep-all;
}
.pill-armed{color:#e0a93b;background:rgba(224,169,59,.10);border-color:rgba(224,169,59,.32)}
.pill-active{color:#38bdf8;background:rgba(56,189,248,.10);border-color:rgba(56,189,248,.30)}
.pill-done{color:#46c98b;background:rgba(70,201,139,.11);border-color:rgba(70,201,139,.30)}
.pill-block{color:#f06363;background:rgba(240,99,99,.10);border-color:rgba(240,99,99,.32)}
.pill-dormant{color:#8a929d;background:rgba(138,146,157,.08);border-color:rgba(138,146,157,.24)}
.pill-pass{color:#9aa3ae;background:rgba(154,163,174,.07);border-color:rgba(154,163,174,.22)}
/* Phase B §3: verdict_normalized taxonomy — RETIRE/MIXED visual variants */
.pill-retire{border-style:dashed!important}
.pill-mixed{background-image:repeating-linear-gradient(135deg,
  rgba(224,169,59,.18) 0,rgba(224,169,59,.18) 4px,
  rgba(224,169,59,.06) 4px,rgba(224,169,59,.06) 8px)}

/* ── INBOX ──────────────────────────────────────── */
.inbox-panes{display:flex;gap:20px;align-items:flex-start}
.inbox-rail{width:296px;flex-shrink:0;display:flex;flex-direction:column;gap:10px}
/* tab buttons: Phase 2b functional — click triggers JS tab switch */
.ib-tab{
  display:flex;align-items:center;gap:13px;
  padding:13px 15px;
  border-radius:9px;background:#0e1322;
  text-align:left;width:100%;cursor:pointer;
  transition:border-color .15s,background .15s;
  font-family:inherit;
  appearance:none;-webkit-appearance:none;
}
/* inactive tab */
.ib-tab-inactive{border:1px solid #28304a;border-left:2px solid var(--tab-accent)}
/* active tab */
.ib-tab-active{border:1px solid var(--tab-accent);border-left:2px solid var(--tab-accent);
  background:var(--tab-tint)}
.ib-tab .ib-count{
  font-size:23px;font-weight:600;line-height:1;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.ib-tab .ib-label{
  font-size:11px;font-weight:600;letter-spacing:.4px;text-transform:uppercase;
}
.ib-tab .ib-sub{font-size:11.5px;color:#7b838e;margin-top:2px}
.ib-tab .ib-chev{font-size:15px;margin-left:auto}
/* mini status card */
.ib-status{
  padding:13px 15px;border:1px solid #1e2742;
  border-radius:9px;background:#101626;
}
.ib-status .ib-st-hd{
  font-size:10px;letter-spacing:.4px;color:#6b7480;text-transform:uppercase;
}
.ib-status .ib-st-row{
  display:flex;justify-content:space-between;
  margin-top:9px;font-size:12px;color:#9aa3ae;
}
.ib-status .ib-st-val{
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  color:#d4dae2;
}
/* right pane */
.inbox-pane{flex:1;min-width:0}
.ib-pane-hd{
  display:flex;align-items:center;gap:7px;margin-bottom:4px;
}
.ib-pane-dot{width:6px;height:6px;border-radius:50%}
.ib-pane-title{
  font-size:11px;font-weight:600;letter-spacing:.4px;
  color:#8a929d;text-transform:uppercase;
}
.ib-pane-hint{margin-left:auto;font-size:10.5px;color:#5e6671}
.ib-scroll{max-height:392px;overflow:hidden auto;padding-right:10px}
.ib-empty{
  font-size:12.5px;color:#4a5663;font-style:italic;
  padding:46px 0;text-align:center;
  border:1px dashed #28304a;border-radius:8px;margin-top:8px;
}
.ib-row{padding:10px 0;border-top:1px solid #1e2742}
.ib-row:first-child{border-top:none}
.ib-row-meta{display:flex;gap:8px;align-items:baseline;margin-bottom:3px}
.ib-row-ts{
  font-size:10.5px;color:#5e6671;flex-shrink:0;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.ib-row-who{font-size:10.5px;font-weight:600;color:#7e8893;flex-shrink:0}
.ib-row-body{font-size:12.5px;line-height:1.55;color:#9aa3ae}
.ib-row-link{color:#4a5663;font-size:11px;word-break:break-all;margin-top:4px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;}
/* URGENT / DECISION plain list (alert bar) */
.alert-bar-ul{margin:4px 0 0;padding:0;list-style:none}
.alert-bar-ul li{
  font-size:13px;line-height:1.55;
  padding:4px 0;border-top:1px solid rgba(255,255,255,.07);
}
.alert-bar-ul li:first-child{border-top:none}

/* ── INBOX alert bar (sticky at top) ────────────── */
.alert-bar{
  display:flex;align-items:stretch;gap:14px;
  padding:13px 18px;border-radius:12px;margin-bottom:14px;
  border:1px solid;border-left-width:4px;
}
.alert-urgent{
  background:linear-gradient(90deg,#4a1716,#2a1413);
  border-color:#7d2a26;border-left-color:#f06363;
  color:#ffb4a9;
  animation:urgentpulse 1.6s ease-in-out infinite;
}
@keyframes urgentpulse{
  0%,100%{box-shadow:0 0 0 0 rgba(240,99,99,.55)}
  50%{box-shadow:0 0 0 8px rgba(240,99,99,0)}
}
.alert-decision{
  background:linear-gradient(90deg,#2a2110,#1a160c);
  border-color:#6b5417;border-left-color:#e0a93b;color:#f0d77c;
}
.alert-clear{
  background:linear-gradient(90deg,#0f2417,#0c1c12);
  border-color:#1d5e30;border-left-color:#46c98b;color:#7cd99c;
}
.alert-bar .al-ic{font-size:20px;line-height:1;align-self:center;margin-right:2px}
.alert-bar .al-body{flex:1;display:flex;flex-direction:column;gap:2px;min-width:0}
.alert-bar .al-lbl{font-size:11px;letter-spacing:.5px;font-weight:700;opacity:.85;text-transform:uppercase}
.alert-bar .al-cnt{font-size:13px;font-weight:700;padding:3px 10px;border-radius:20px;
  background:rgba(255,255,255,.08);align-self:center;white-space:nowrap;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;}
.al-hint{font-size:12px;color:#8a929d;margin-top:2px}
.al-hint b{color:#c4ccd6}

/* ── Positions card ─────────────────────────────── */
.pos-block{padding-top:14px;border-top:1px solid #1e2742}
.pos-hd-row{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.pos-ticker{
  font-size:18px;font-weight:600;letter-spacing:.4px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pos-dir-badge{
  font-size:10.5px;font-weight:600;letter-spacing:.5px;
  padding:2px 8px;border-radius:5px;
}
.dir-long{color:#46c98b;background:rgba(70,201,139,.12);border:1px solid rgba(70,201,139,.30)}
.dir-short{color:#f06363;background:rgba(240,99,99,.10);border:1px solid rgba(240,99,99,.32)}
.dir-neutral{color:#8a929d;background:rgba(138,146,157,.08);border:1px solid rgba(138,146,157,.24)}
.pos-company{font-size:12px;color:#8a929d}
.pos-right-meta{
  margin-left:auto;font-size:11.5px;color:#8a929d;white-space:nowrap;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pos-size-chip{
  font-size:11px;font-weight:600;color:#c4ccd6;
  padding:3px 10px;border-radius:6px;
  background:#0e1322;border:1px solid #222c46;
  white-space:nowrap;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pos-kpi-grid{
  display:grid;grid-template-columns:repeat(5,1fr);
  gap:16px;margin-top:13px;
}
.pk-col .pk-label{
  font-size:10px;letter-spacing:.4px;color:#7b838e;text-transform:uppercase;
}
.pk-col .pk-val{
  font-size:16px;font-weight:500;margin-top:3px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pk-col .pk-sub{
  font-size:10px;color:#6b7480;margin-top:2px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pk-val-green{color:#46c98b}
.pk-val-red{color:#f06363}
.pk-val-amber{color:#e0a93b}
.pk-val-muted{color:#aab2bd}
/* position rail (stop→entry→ceiling) */
.pos-rail{height:6px;border-radius:3px;background:#0c1118;border:1px solid #222c46;
  position:relative;margin:10px 0 4px;overflow:hidden}
.pos-rail .seg{position:absolute;top:0;bottom:0;border-radius:2px}
.pos-rail-labels{display:flex;justify-content:space-between;
  font-size:10px;color:#6b7480;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;}
.pos-thesis{font-size:12px;color:#7b838e;margin-top:6px;line-height:1.5}
.pos-thesis b{color:#c4ccd6}

/* ── Positions table (5-col, dense, live-priced) ────────────────────────── */
.pos-table{
  width:100%;border-collapse:collapse;margin-top:6px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
}
.pos-table thead th{
  font-size:10.5px;letter-spacing:.4px;color:#7b838e;text-transform:uppercase;
  font-weight:600;text-align:right;padding:8px 12px 8px 0;
  border-bottom:1px solid #28304a;font-family:inherit;
  background:transparent;
}
.pos-table thead th.col-sym,
.pos-table thead th.col-note{text-align:left}
.pos-table tbody td{
  padding:11px 12px 11px 0;
  border-bottom:1px solid #1e2742;
  font-size:13px;color:#d4dae2;text-align:right;vertical-align:top;
}
.pos-table tbody td.col-sym,
.pos-table tbody td.col-note{text-align:left}
.pos-table tbody tr:last-child td{border-bottom:none}
.pos-table .pos-name{font-size:14px;font-weight:600;letter-spacing:0;color:#e6eaf0}
.pos-table .pos-code{
  display:block;font-size:10.5px;font-weight:500;letter-spacing:.2px;color:#7b838e;margin-top:3px;
}
.pos-table .pos-side{
  display:inline-block;margin-left:6px;font-size:9.5px;font-weight:600;letter-spacing:.4px;
  padding:1px 6px;border-radius:4px;vertical-align:1px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pos-side-long{color:#46c98b;background:rgba(70,201,139,.12);border:1px solid rgba(70,201,139,.30)}
.pos-side-short{color:#f06363;background:rgba(240,99,99,.10);border:1px solid rgba(240,99,99,.32)}
.pos-table .px-main{font-size:13.5px;font-weight:500;color:#e6eaf0}
.pos-table .px-sub{
  display:block;font-size:10.5px;color:#7b838e;margin-top:2px;
  font-family:inherit;
}
.pos-table .pnl-pos{color:#46c98b}
.pos-table .pnl-neg{color:#f06363}
.pos-table .pnl-zero{color:#aab2bd}
.pos-table .col-note{
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
  font-size:11.5px;color:#9aa3ae;line-height:1.45;max-width:340px;
}
.pos-table .note-anchor{color:#c4ccd6;font-weight:500}
/* live-source chips (Tushare / cached / stale / no-data) */
.live-chip{
  display:inline-block;margin-left:6px;font-size:9px;font-weight:600;letter-spacing:.3px;
  padding:1px 6px;border-radius:9px;vertical-align:2px;white-space:nowrap;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.lc-live{color:#46c98b;background:rgba(70,201,139,.13);border:1px solid rgba(70,201,139,.32)}
.lc-cached{color:#e0a93b;background:rgba(224,169,59,.12);border:1px solid rgba(224,169,59,.32)}
.lc-stale{color:#f06363;background:rgba(240,99,99,.13);border:1px solid rgba(240,99,99,.36)}
.lc-none{color:#f06363;font-weight:700}
/* stale data alert strip (sits below INBOX urgent banner) */
.stale-alert{
  display:flex;align-items:center;gap:10px;
  padding:8px 14px;border-radius:8px;margin-bottom:12px;
  background:linear-gradient(90deg,#2a1413,#1a0f0e);
  border:1px solid #7d2a26;border-left:3px solid #f06363;
  color:#ffb4a9;font-size:12px;line-height:1.5;
}
.stale-alert .sa-ic{font-size:14px;line-height:1}
.stale-alert b{color:#ffd4cc;font-weight:600}
/* compact thesis row below table */
.pos-table-foot{
  margin-top:10px;padding-top:10px;border-top:1px dashed #1e2742;
  font-size:11px;color:#7b838e;line-height:1.55;
}
.pos-table-foot b{color:#c4ccd6;font-weight:500}
.pos-table-foot .pf-row{margin-top:3px}
.pos-card{overflow:hidden}

/* Mechanical position-aging review, rendered inside the positions surface. */
.aging-block{
  margin-top:14px;padding-top:12px;border-top:1px dashed #2c3553;
}
.data-source-bar{margin-bottom:8px;padding:8px 12px;border:1px solid var(--border-soft);border-radius:8px;background:var(--surface-inset);color:var(--text-muted);font-size:11px;line-height:1.45}
.data-source-bar b{color:var(--text-primary);margin-right:6px}
.aging-hd{display:flex;align-items:center;gap:9px;margin-bottom:8px}
.aging-tick{width:3px;height:11px;border-radius:2px;background:#36b9e8;flex-shrink:0}
.aging-label{font-size:11.5px;font-weight:600;color:#cbd2dc}
.aging-meta{
  margin-left:auto;font-size:10px;color:#6f7885;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.aging-table{
  width:100%;border-collapse:collapse;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
}
.aging-table th{
  padding:7px 12px 7px 0;border-bottom:1px solid #28304a;
  font-size:10px;color:#737d89;font-weight:600;text-align:right;
}
.aging-table th:first-child,.aging-table td:first-child{text-align:left}
.aging-table td{
  padding:8px 12px 8px 0;border-bottom:1px solid #1e2742;
  font-size:11px;color:#aeb7c2;text-align:right;vertical-align:middle;
}
.aging-table tbody tr:last-child td{border-bottom:none}
.aging-name{display:block;color:#dbe1e8;font-weight:600}
.aging-code{display:block;color:#6f7885;font-size:9.5px;margin-top:2px}
.aging-status{
  display:inline-block;padding:2px 7px;border-radius:4px;font-size:9.5px;font-weight:600;
}
.aging-fresh{color:#46c98b;background:rgba(70,201,139,.10);border:1px solid rgba(70,201,139,.25)}
.aging-soon{color:#e0a93b;background:rgba(224,169,59,.10);border:1px solid rgba(224,169,59,.28)}
.aging-due,.aging-expired,.aging-gap{
  color:#f06363;background:rgba(240,99,99,.10);border:1px solid rgba(240,99,99,.28);
}

/* Phase B fix 2026-06-27 (Colin item 1): conditional/ARMED queue sub-block.
   Sits under the LIVE table to show HONA open_conditional + NFLX/CHTR/MNDY
   ARMED queue. Distinct visual hierarchy from LIVE rows via dashed top-border
   + dimmer color so CIO never mistakes them for filled positions. */
.pos-queue-block{
  margin-top:14px;padding-top:12px;border-top:1px dashed #2c3553;
}
.pos-queue-hd{
  display:flex;align-items:center;gap:9px;margin-bottom:8px;
}
.pos-queue-tick{flex-shrink:0;width:3px;height:11px;border-radius:2px;background:#e0a93b}
.pos-queue-label{
  font-size:11px;font-weight:600;letter-spacing:.4px;color:#c4ccd6;text-transform:uppercase;
}
.pos-queue-meta{
  margin-left:auto;font-size:10.5px;color:#6b7480;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pos-queue-table{
  width:100%;border-collapse:collapse;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  font-variant-numeric:tabular-nums;
}
.pos-queue-table thead th{
  font-size:10px;letter-spacing:.4px;color:#6b7480;text-transform:uppercase;
  font-weight:600;text-align:right;padding:6px 10px 6px 0;
  border-bottom:1px solid #1e2742;font-family:inherit;
}
.pos-queue-table thead th.col-sym,
.pos-queue-table thead th.col-note,
.pos-queue-table thead th.col-state{text-align:left}
.pos-queue-table tbody td{
  padding:9px 10px 9px 0;border-bottom:1px solid #161d31;
  font-size:12px;color:#aab2bd;text-align:right;vertical-align:top;
}
.pos-queue-table tbody td.col-sym,
.pos-queue-table tbody td.col-note,
.pos-queue-table tbody td.col-state{text-align:left}
.pos-queue-table tbody tr:last-child td{border-bottom:none}
.pos-queue-table .qt-tk{
  font-size:13px;font-weight:600;letter-spacing:.3px;color:#c4ccd6;
}
.pos-queue-table .qt-name{
  display:block;font-size:9.5px;color:#5e6671;margin-top:1px;
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
}
/* badges: state = open_conditional / open / armed */
.qt-badge{
  display:inline-block;font-size:9px;font-weight:700;letter-spacing:.4px;
  padding:2px 7px;border-radius:5px;text-transform:uppercase;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  white-space:nowrap;
}
.qt-badge-cond{color:#e0a93b;background:rgba(224,169,59,.14);border:1px solid rgba(224,169,59,.4)}
.qt-badge-open{color:#38bdf8;background:rgba(56,189,248,.13);border:1px solid rgba(56,189,248,.36)}
.qt-badge-armed{color:#e0a93b;background:rgba(224,169,59,.12);border:1px solid rgba(224,169,59,.32)}
.qt-note{
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
  font-size:10.5px;color:#7b838e;line-height:1.5;max-width:320px;
}
.qt-note b{color:#aab2bd;font-weight:500}
.qt-sub{display:block;font-size:9.5px;color:#5e6671;margin-top:1px}

/* ── Timeline ───────────────────────────────────── */
/* SVG timeline inline, legend row below */
.tl-legend{
  display:flex;gap:20px;margin-top:8px;padding-top:12px;
  border-top:1px solid #1e2742;flex-wrap:wrap;
}
.tl-leg-item{
  display:inline-flex;align-items:center;gap:7px;
  font-size:11.5px;color:#9aa3ae;
}
.tl-leg-dot{width:8px;height:8px;border-radius:50%;flex-shrink:0}

/* ── Armed / Triggers ───────────────────────────── */
.tg-row{padding:13px 0;border-top:1px solid #1e2742}
.tg-row:first-child{border-top:none}
.tg-hd{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.tg-sym{
  font-size:14px;font-weight:600;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.tg-dir{font-size:11px;font-weight:500}
.tg-dir-long{color:#46c98b}
.tg-dir-neutral{color:#8a929d}
/* when chip */
.tg-when{
  font-size:10.5px;padding:2px 8px;border-radius:11px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.tg-when-neutral{color:#8a929d;background:rgba(255,255,255,.03);border:1px solid #28304a}
.tg-when-soon{color:#e0a93b;background:rgba(224,169,59,.10);border:1px solid rgba(224,169,59,.30)}
.tg-when-imminent{color:#ffb4a9;background:rgba(240,99,99,.14);border:1px solid rgba(240,99,99,.40);font-weight:700}
.tg-trigger{font-size:12.5px;line-height:1.55;color:#9aa3ae;margin-top:6px}
.tg-trigger b{color:#d4dae2;font-weight:600}
.tg-ref{
  font-size:11px;color:#4a5663;margin-top:4px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
  word-break:break-all;
}

/* ── Funnel bars ────────────────────────────────── */
.funnel-rows{display:flex;flex-direction:column;gap:11px}
.funnel-row{display:grid;grid-template-columns:140px 1fr 32px;align-items:center;gap:12px}
.funnel-label{font-size:12px;color:#c0c8d2}
.funnel-track{height:15px;border-radius:4px;background:#1e2742;overflow:hidden}
.funnel-fill-red{height:100%;background:linear-gradient(90deg,#5a1f1d,#f06363);opacity:.85}
.funnel-fill-gray{height:100%;background:linear-gradient(90deg,#3a4049,#8a929d);opacity:.85}
.funnel-fill-green{height:100%;background:linear-gradient(90deg,#1f6b3a,#46c98b)}
.funnel-count{
  font-size:13px;font-weight:600;text-align:right;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.fc-red{color:#f06363}
.fc-gray{color:#8a929d}
.fc-green{color:#46c98b}
.funnel-caption{margin:16px 0 0;font-size:11.5px;line-height:1.55;color:#8a929d}
.funnel-caption b{color:#c0c8d2}

/* ── Research Archive (§J) ──────────────────────── */
/* toolbar chips — Phase 2a: rendered but not functional */
.toolbar{
  margin-left:auto;display:flex;align-items:center;
  gap:6px;flex-wrap:wrap;
}
.chip{
  font-size:11px;font-weight:600;padding:4px 11px;border-radius:7px;
  white-space:nowrap;word-break:keep-all;cursor:pointer;
  font-family:inherit;
  appearance:none;-webkit-appearance:none;
  transition:border-color .15s,background .15s,color .15s;
}
span.chip{cursor:pointer}
.chip-active{color:#7dd3fc;background:rgba(56,189,248,.16);border:1px solid rgba(56,189,248,.5)}
.chip-inactive{color:#7b838e;background:transparent;border:1px solid #2c3553}
.chip-sep{width:1px;height:18px;background:#2c3553;margin:0 3px;flex-shrink:0}
.archive-scroll{max-height:680px;overflow:hidden auto;padding-right:8px}
.archive-row{
  display:grid;grid-template-columns:344px 1fr;gap:24px;
  padding:14px 0;border-top:1px solid #1e2742;
}
.archive-row:first-child{border-top:none}
.ar-meta{display:flex;align-items:flex-start;gap:11px}
.ar-idx{
  flex-shrink:0;font-size:12.5px;font-weight:600;color:#38bdf8;
  min-width:20px;text-align:right;margin-top:1px;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.ar-ts-src{display:flex;align-items:baseline;gap:8px;margin-bottom:4px}
.ar-ts{
  font-size:10.5px;color:#5e6671;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.ar-src{font-size:10.5px;color:#7e8893}
.ar-title{font-size:13px;font-weight:600;color:#d4dae2;line-height:1.4}
.ar-pill-wrap{margin-top:7px}
.ar-pts{margin:2px 0 0;padding:0;list-style:none}
.ar-pts li{
  position:relative;padding:0 0 0 13px;margin:5px 0;
  font-size:12px;line-height:1.55;color:#909aa5;
}
.ar-pts li::before{
  content:'';position:absolute;left:0;top:8px;
  width:4px;height:4px;border-radius:50%;background:#3a4656;
}

/* ── Pipeline (§K) ──────────────────────────────── */
.pipeline-header{
  display:grid;grid-template-columns:228px 252px 1fr;gap:22px;
  padding:0 0 9px;border-bottom:1px solid #28304a;
}
.pl-col-hd{font-size:10.5px;letter-spacing:.4px;color:#6b7480;text-transform:uppercase}
.pipeline-scroll{max-height:520px;overflow:hidden auto;padding-right:8px}
.pipeline-row{
  display:grid;grid-template-columns:228px 252px 1fr;gap:22px;
  padding:14px 0;border-top:1px solid #1e2742;
}
.pl-idx-ts{display:flex;align-items:baseline;gap:9px}
.pl-idx{
  font-size:11px;color:#5e6671;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pl-ts{
  font-size:10.5px;color:#5e6671;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.pl-title{font-size:13px;font-weight:600;color:#d4dae2;line-height:1.4;margin-top:6px}
.pl-status{padding-left:12px;border-left-width:2px;border-left-style:solid}
.pl-status-text{font-size:11.5px;line-height:1.55;font-weight:500}
.pl-detail{font-size:12px;line-height:1.6;color:#909aa5}
.pl-detail2{font-size:11.5px;line-height:1.5;color:#6b7480;margin-top:5px}

/* ── Decision Wall (§L) ─────────────────────────── */
.dwall-header{
  display:grid;grid-template-columns:96px 200px 200px 1fr;
  gap:0 16px;align-items:center;
  padding:0 0 9px;border-bottom:1px solid #28304a;
}
.dw-col-hd{font-size:10.5px;letter-spacing:.4px;color:#6b7480;text-transform:uppercase}
.dwall-row{
  display:grid;grid-template-columns:96px 200px 200px 1fr;
  gap:0 16px;align-items:start;
  padding:12px 0;border-top:1px solid #1e2742;
}
.dw-date{
  font-size:11px;color:#6b7480;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}
.dw-subject{font-size:12.5px;font-weight:600;color:#d4dae2}
.dw-reason{font-size:12px;line-height:1.6;color:#909aa5}
/* pagination buttons (Phase 2b: functional) */
.dw-pagination{
  display:flex;align-items:center;justify-content:center;gap:16px;
  padding-top:16px;margin-top:8px;border-top:1px solid #28304a;
}
.dw-page-btn{
  font-size:12px;font-weight:600;padding:6px 16px;border-radius:7px;
  border:1px solid #2c3553;background:#101626;color:#c4ccd6;
  cursor:pointer;
  font-family:inherit;
  transition:border-color .15s,background .15s;
}
.dw-page-btn:hover:not(:disabled){border-color:#38bdf8;background:#0e1a2b}
.dw-page-btn-disabled,.dw-page-btn:disabled{opacity:.35;cursor:default}
.dw-page-num{
  font-size:12px;color:#9aa3ae;
  font-family:'Cascadia Code','Consolas','SF Mono','Menlo',ui-monospace,monospace;
}

/* ── Footer ─────────────────────────────────────── */
footer{
  margin-top:24px;padding-top:14px;
  border-top:1px solid #1e2742;
  color:#5e6671;font-size:12px;line-height:1.6;
}
footer b{color:#8a929d}

/* ── Row dividers (generic) ─────────────────────── */
.row-divider{padding:11px 0;border-top:1px solid #1e2742}
.row-divider:first-child{border-top:none}

/* ── Misc helpers ───────────────────────────────── */
.muted{color:#8a929d}
.faint{color:#5e6671}
.empty{color:#5e6671;font-style:italic;padding:14px 0;font-size:12.5px}
svg{display:block;width:100%;height:auto}

@media (max-width:1320px){
  .page{padding:22px 18px 48px}
  .kpi-row{grid-template-columns:repeat(3,1fr)}
  .curve-grid{grid-template-columns:1fr}
  .curve-stats{grid-template-columns:repeat(3,minmax(0,1fr))}
  .top-grid{grid-template-columns:1fr}
  .inbox-rail{width:260px}
  .etf-lane-metrics{grid-template-columns:repeat(3,minmax(0,1fr))}
}
@media (max-width:820px){
  html,body{max-width:100%;overflow-x:hidden}
  .page{overflow-x:hidden}
  .kpi-row{grid-template-columns:repeat(2,1fr)}
  .curve-card{padding:12px}
  .curve-controls{width:100%;margin-left:0;align-items:stretch}
  .curve-tabs,.curve-ranges{width:100%}
  .curve-tab,.curve-range{flex:1;text-align:center}
  .curve-legend{top:6px;right:7px;gap:8px;padding:3px 6px}
  .curve-tooltip{min-width:160px;padding:8px;font-size:10.5px}
  .curve-stats{grid-template-columns:1fr}
  .curve-stat .cs-val{font-size:13px;word-break:break-word}
  .inbox-panes{flex-direction:column}
  .inbox-rail{width:100%}
  .pos-table,.pos-queue-table{display:block;width:100%;max-width:100%;overflow-x:auto;white-space:nowrap}
  .etf-lane-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}
  .etf-lane-details{grid-template-columns:1fr}
  .etf-lane-detail-wide{grid-column:auto}
}

/* ── CIO Tasks sub-tabs (Phase B §5) ─────────────── */
.task-subtabs{display:flex;gap:6px;margin-bottom:10px;flex-wrap:wrap}
.task-subtab{
  font-size:11px;font-weight:600;letter-spacing:.3px;
  padding:5px 12px;border-radius:7px;cursor:pointer;
  color:#7dd3fc;background:rgba(56,189,248,.14);
  border:1px solid rgba(56,189,248,.45);
  font-family:inherit;
  appearance:none;-webkit-appearance:none;
  transition:border-color .15s,background .15s,color .15s;
}
.task-subtab-inactive{
  color:#7b838e;background:transparent;border-color:#2c3553;
}
.task-subtab:hover{border-color:#38bdf8}

/* ── Timeline tooltip (Phase 2b) ─────────────────── */
/* Base styles extracted from inline so each tooltip div is lighter */
.tl-tooltip{
  display:none;position:absolute;width:252px;
  background:#0e1322;border:1px solid #333d5c;border-radius:8px;
  padding:10px 12px;box-shadow:0 14px 36px rgba(0,0,0,.62);
  pointer-events:none;top:102px;z-index:40;
  font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
}
.tl-tt-hd{font-size:10px;letter-spacing:.4px;color:#6b7480;text-transform:uppercase;margin-bottom:4px}
.tl-tt-row{display:flex;align-items:flex-start;gap:7px;padding:5px 0;border-top:1px solid #1e2742}
.tl-tt-row:first-child{border-top:none}
.tl-tt-dot{width:6px;height:6px;border-radius:50%;flex-shrink:0;margin-top:4px}
.tl-tt-sym{font-size:11.5px;font-weight:600;color:#d4dae2}
.tl-tt-cat{font-weight:400}
.tl-tt-date{color:#6b7480;margin-left:6px}
.tl-tt-note{font-size:11px;color:#7b838e;margin-top:2px;line-height:1.4;word-break:break-word}

/* ── Light-mode component layer ─────────────────── */
/* The existing dense dashboard uses many specialized rows.  This layer binds
   every visual surface to the same tokens rather than applying an invert
   filter, preserving semantic state colours and readable market data. */
html[data-theme="light"] .card,html[data-theme="light"] .curve-card{background:var(--surface-card);border-color:var(--border)}
html[data-theme="light"] .kpi-tile,html[data-theme="light"] .curve-stat,html[data-theme="light"] .ib-status,html[data-theme="light"] .dw-page-btn{background:var(--surface-kpi);border-color:var(--border-soft)}
html[data-theme="light"] .curve-plot,html[data-theme="light"] .curve-tab,html[data-theme="light"] .curve-range,html[data-theme="light"] .ib-tab,html[data-theme="light"] .pos-size-chip,html[data-theme="light"] .tl-tooltip{background:var(--surface-raised);border-color:var(--border)}
html[data-theme="light"] .curve-legend{background:rgba(255,255,255,.9);border-color:var(--border);color:var(--text-muted)}
html[data-theme="light"] .curve-tooltip{background:var(--tooltip-bg);border-color:var(--border-strong);box-shadow:0 8px 24px var(--shadow);color:var(--text)}
html[data-theme="light"] .curve-tooltip-row strong,html[data-theme="light"] .kpi-tile .kt-val,html[data-theme="light"] .curve-stat .cs-val,html[data-theme="light"] .pos-table .pos-name,html[data-theme="light"] .pos-table .px-main{color:var(--text-primary)}
html[data-theme="light"] .card-label,html[data-theme="light"] .al-hint b,html[data-theme="light"] .pos-thesis b,html[data-theme="light"] .pos-table .note-anchor,html[data-theme="light"] .aging-label,html[data-theme="light"] .pos-queue-label,html[data-theme="light"] .funnel-label,html[data-theme="light"] .funnel-caption b{color:var(--text)}
html[data-theme="light"] .kt-label,html[data-theme="light"] .curve-stat .cs-label,html[data-theme="light"] .ib-tab .ib-sub,html[data-theme="light"] .pos-table thead th,html[data-theme="light"] .pk-col .pk-label,html[data-theme="light"] .pos-thesis,html[data-theme="light"] .qt-note,html[data-theme="light"] .pl-detail2,html[data-theme="light"] .tl-tt-note{color:var(--text-muted)}
html[data-theme="light"] .kt-sub,html[data-theme="light"] .card-meta,html[data-theme="light"] .ib-pane-hint,html[data-theme="light"] .ib-row-ts,html[data-theme="light"] .pos-table .pos-code,html[data-theme="light"] .pos-table .px-sub,html[data-theme="light"] .pl-col-hd,html[data-theme="light"] .dw-col-hd,html[data-theme="light"] footer{color:var(--text-quiet)}
html[data-theme="light"] .ib-row,html[data-theme="light"] .pos-block,html[data-theme="light"] .pos-table tbody td,html[data-theme="light"] .pos-table thead th,html[data-theme="light"] .aging-table td,html[data-theme="light"] .aging-table th,html[data-theme="light"] .pos-queue-table td,html[data-theme="light"] .pos-queue-table th,html[data-theme="light"] .tg-row,html[data-theme="light"] .ar-row,html[data-theme="light"] .pl-row,html[data-theme="light"] .dw-row,html[data-theme="light"] .row-divider,html[data-theme="light"] footer{border-color:var(--border-subtle)}
html[data-theme="light"] .ib-row-body,html[data-theme="light"] .ib-status .ib-st-row,html[data-theme="light"] .pos-table tbody td,html[data-theme="light"] .qt-note,html[data-theme="light"] .tg-trigger,html[data-theme="light"] .ar-desc,html[data-theme="light"] .pl-detail,html[data-theme="light"] .dw-reason{color:var(--text-muted)}
html[data-theme="light"] .ib-status .ib-st-val,html[data-theme="light"] .ar-title,html[data-theme="light"] .pl-title,html[data-theme="light"] .dw-subject,html[data-theme="light"] .tl-tt-sym,html[data-theme="light"] .aging-name{color:var(--text-strong)}
html[data-theme="light"] .ib-empty,html[data-theme="light"] .empty{color:var(--text-empty);border-color:var(--border)}
html[data-theme="light"] .section-divider span.sd-line,html[data-theme="light"] .kt-bar,html[data-theme="light"] .funnel-track{background:var(--border-subtle)}
html[data-theme="light"] .pos-rail{background:var(--surface-inset);border-color:var(--border-soft)}
html[data-theme="light"] .alert-urgent,html[data-theme="light"] .stale-alert{background:linear-gradient(90deg,#fff0f0,#fff7f7);border-color:#e7aaaa;color:#9c2b2b}
html[data-theme="light"] .stale-alert,html[data-theme="light"] .stale-alert *{color:#9c2b2b!important}
html[data-theme="light"] .alert-decision{background:linear-gradient(90deg,#fff8e6,#fffdf5);border-color:#dfbd6b;color:#795000}
html[data-theme="light"] .alert-clear{background:linear-gradient(90deg,#ebf8f0,#f7fcf9);border-color:#93cfad;color:#17613d}
html[data-theme="light"] .curve-bg{fill:var(--surface-raised)}
html[data-theme="light"] .curve-grid-line,html[data-theme="light"] .curve-x-grid{stroke:var(--curve-grid)}
html[data-theme="light"] .curve-zero-axis{stroke:var(--curve-zero)}
html[data-theme="light"] .curve-axis-text{fill:var(--curve-axis)}
html[data-theme="light"] .curve-line-portfolio{stroke:var(--success)}
html[data-theme="light"] .curve-line-benchmark{stroke:#5f6f85}
html[data-theme="light"] .curve-endpoint-portfolio{fill:var(--success);stroke:var(--surface-raised)}
html[data-theme="light"] .curve-endpoint-benchmark{fill:#5f6f85;stroke:var(--surface-raised)}
html[data-theme="light"] .curve-hover-dot{stroke:var(--surface-raised)}
html[data-theme="light"] .curve-hover-portfolio,html[data-theme="light"] .curve-legend-dot.portfolio{fill:var(--success);background:var(--success)}
html[data-theme="light"] .curve-hover-benchmark,html[data-theme="light"] .curve-legend-dot.benchmark{fill:#5f6f85;background:#5f6f85}
html[data-theme="light"] .curve-crosshair{stroke:#52647a}
@media (max-width:820px){.desk-header{gap:10px}.desk-header-actions{margin-left:0;justify-content:space-between;flex-basis:100%;gap:10px}.desk-header-title{font-size:16px}.desk-header-date{order:3;flex-basis:100%}}
"""


# ─── Pill helper ──────────────────────────────────────────────────────────────
def pill_cls(status):
    """Map status string → pill CSS class."""
    s = status or ""
    su = s.upper()
    if "待命" in s or "ARMED" in s: return "pill-armed"
    if "完成" in s or "DONE" in s: return "pill-done"
    if "ISSUED" in s or "已发" in s or "已成交" in s: return "pill-done"
    if "休眠" in s or "监控" in s or "DORMANT" in s: return "pill-dormant"
    if "RISK_QUESTION" in su or "RISK_PREMIUM" in su or "INSUFFICIENT" in su: return "pill-block"
    if "BLOCK" in s or "否决" in s: return "pill-block"
    if "PASS" in s or "放弃" in s: return "pill-pass"
    if "关闭" in s or "KILL" in s: return "pill-block"
    if "DEPRIORITIZE" in s: return "pill-dormant"
    if "CONDITIONAL" in s: return "pill-armed"
    if "NEEDS-MORE" in s: return "pill-armed"
    return "pill-active"


def pill(status):
    cls = pill_cls(status)
    return '<span class="pill {}">{}</span>'.format(cls, e(status))


# Phase B §3: verdict_normalized → 8-bucket pill class map.
# Each bucket maps to a (css_class, display_label) tuple. RETIRE adds dashed
# border (.pill-retire), MIXED gets striped background (.pill-mixed).
_VERDICT_NORMALIZED_PILL = {
    "ISSUED":    "pill-done",
    "ARMED":     "pill-armed",
    "BLOCK":     "pill-block",
    "PASS":      "pill-pass",
    "RETIRE":    "pill-block pill-retire",
    "LIVE":      "pill-active",
    "EXPLORING": "pill-active",
    "MIXED":     "pill-armed pill-mixed",
}


def pill_normalized(verdict_n, verdict_d="", raw_fallback=""):
    """Render a pill from verdict_normalized; show label = verdict_normalized,
    tooltip = verdict_detail (long), fall back to raw_fallback if no normalized.
    """
    if verdict_n:
        vn_upper = str(verdict_n).strip().upper()
        if (vn_upper == "BLOCK" or "RISK_QUESTION" in vn_upper
                or "RISK_PREMIUM" in vn_upper or "INSUFFICIENT" in vn_upper):
            tip = verdict_d or verdict_n
            return '<span class="pill pill-block" title="{tt}">{lbl}</span>'.format(
                tt=e(tip), lbl="风险质询")
    if verdict_n and verdict_n in _VERDICT_NORMALIZED_PILL:
        cls = _VERDICT_NORMALIZED_PILL[verdict_n]
        tip = verdict_d or verdict_n
        return '<span class="pill {c}" title="{tt}">{lbl}</span>'.format(
            c=cls, tt=e(tip), lbl=e(verdict_n))
    # fallback to legacy pill mapping using raw text
    raw = raw_fallback or verdict_d or ""
    return pill(raw) if raw else '<span class="pill pill-dormant">未分类</span>'


# Phase B §3+§4: format timestamp from created_at_full + precision.
# Output: "MM-DD HH:MM:SS" (drop year for density) or "MM-DD ~est" if date_only.
def fmt_created_at(full_ts, precision="", fallback_date=""):
    """full_ts: '2026-06-27 08:08:00' or empty string.
    precision: 'date_only' adds '~est' suffix.
    fallback_date: legacy 'YYYY-MM-DD' or '06-25' if full_ts empty."""
    if not full_ts:
        d = (fallback_date or "").strip()
        if d and len(d) >= 10 and d[4] == "-":
            d = d[5:]  # YYYY-MM-DD → MM-DD
        return d or "—"
    s = str(full_ts).strip()
    # Expect 'YYYY-MM-DD HH:MM:SS'; drop year, keep ' HH:MM:SS'
    if len(s) >= 19 and s[4] == "-":
        mm_dd_hms = s[5:19]  # 'MM-DD HH:MM:SS'
    elif len(s) >= 10 and s[4] == "-":
        mm_dd_hms = s[5:10]  # 'MM-DD'
    else:
        mm_dd_hms = s[:19]
    if precision == "date_only":
        # Strip the dummy 00:00:00 (or zero time) and append ~est marker
        if mm_dd_hms.endswith(" 00:00:00"):
            mm_dd_hms = mm_dd_hms[:-9]
        return mm_dd_hms + " ~est"
    return mm_dd_hms


# Pill CSS border-color for pipeline left-accent
def pill_border_color(status):
    cls = pill_cls(status)
    m = {
        "pill-armed": "rgba(224,169,59,.32)",
        "pill-active": "rgba(56,189,248,.30)",
        "pill-done": "rgba(70,201,139,.30)",
        "pill-block": "rgba(240,99,99,.32)",
        "pill-dormant": "rgba(138,146,157,.24)",
        "pill-pass": "rgba(154,163,174,.22)",
    }
    return m.get(cls, "#28304a")


def pill_text_color(status):
    cls = pill_cls(status)
    m = {
        "pill-armed": "#e0a93b",
        "pill-active": "#38bdf8",
        "pill-done": "#46c98b",
        "pill-block": "#f06363",
        "pill-dormant": "#8a929d",
        "pill-pass": "#9aa3ae",
    }
    return m.get(cls, "#8a929d")


def dir_cls(d):
    d = d or ""
    if "多" in d or "LONG" in d.upper(): return "tg-dir-long"
    if "空" in d or "SHORT" in d.upper(): return "tg-dir-neutral"
    return "tg-dir-neutral"


def pos_dir_cls(d):
    d = d or ""
    if "多" in d or "LONG" in d.upper(): return "dir-long"
    if "空" in d or "SHORT" in d.upper(): return "dir-short"
    return "dir-neutral"


# ─── SVG: Risk Ruler ──────────────────────────────────────────────────────────
# Phase 2a: replaced by the new CSS risk ruler banner (HTML, not SVG).
# The old svg_risk() is retained as fallback but the new render uses HTML.


# ─── SVG: Timeline ────────────────────────────────────────────────────────────
# Phase 2a: redesigned to match design tokens (colors, dot glow, cluster logic).
# Category colors: live=#f06363, armed=#e0a93b, calendar=#38bdf8
# Category priority for cluster dot: live(3) > armed(2) > calendar(1)

def svg_timeline(catalysts, today, position_symbols=None):
    """Horizontal timeline from catalysts (armed + calendar.json merged).
    position_symbols: set of live position tickers — red category.
    Phase 2a: design token colors, cluster logic with ≤3.2% proximity merge.
    Phase 2b: hover tooltip data embedded in each cluster <g> as data-tooltip JSON.
    Returns (svg_html, tooltip_divs_html) tuple."""
    position_symbols = position_symbols or set()

    CAT_LABEL = {
        "live":     "活仓催化",
        "armed":    "待命触发",
        "calendar": "日历事件",
    }

    # Timeline window
    tl_start = today - datetime.timedelta(days=4)
    dated = [c for c in catalysts if c.get("date")]
    if dated:
        tl_end = max(c["date"] for c in dated)
        if (tl_end - tl_start).days > 100:
            tl_end = tl_start + datetime.timedelta(days=100)
            dated = [c for c in dated if c["date"] <= tl_end]
    else:
        tl_end = tl_start + datetime.timedelta(days=63)
    span = max(1, (tl_end - tl_start).days)

    def pct(d):
        return (d - tl_start).days / span * 100

    # Category colours per design token
    CAT = {
        "live":     ("#f06363", "rgba(240,99,99,.5)",  3),
        "armed":    ("#e0a93b", "rgba(224,169,59,.5)", 2),
        "calendar": ("#38bdf8", "rgba(56,189,248,.45)", 1),
    }

    def cat_of(item):
        sym = item.get("symbol", "")
        if sym in position_symbols:
            return "live"
        if item.get("kind") == "armed":
            return "armed"
        return "calendar"

    # Group by date → per-date dict (include original items for tooltip)
    # Phase B §2: extended tooltip carries direction/trigger/verdict/ref pulled
    # from the original armed/calendar event (set on items in upcoming_catalysts).
    by_date = {}
    for item in dated:
        d = item["date"]
        cat = cat_of(item)
        by_date.setdefault(d, []).append({
            "sym": item.get("symbol", "?"),
            "cat": cat,
            "note": (item.get("note") or item.get("item") or "")[:80],
            "direction": item.get("direction", ""),
            "trigger": (item.get("trigger") or item.get("note") or "")[:80],
            "verdict_normalized": item.get("verdict_normalized", ""),
            "verdict_detail": item.get("verdict_detail", ""),
            "ref": item.get("ref", ""),
            "name": item.get("name", ""),
        })

    # Sort dates
    sorted_dates = sorted(by_date.keys())

    # Build initial groups (one per date)
    groups = []
    for d in sorted_dates:
        evs = by_date[d]
        best_pr = max(CAT[ev["cat"]][2] for ev in evs)
        best_cat = next(ev["cat"] for ev in evs if CAT[ev["cat"]][2] == best_pr)
        color, glow, _ = CAT[best_cat]
        labels = [ev["sym"] for ev in evs]
        label_colors = [CAT[ev["cat"]][0] for ev in evs]
        # tooltip events list for this date (Phase B §2: carry full enrich)
        tl_events = [{
            "sym": ev["sym"], "cat": ev["cat"], "date": d.strftime("%m/%d"),
            "note": ev["note"],
            "direction": ev.get("direction", ""),
            "trigger": ev.get("trigger", ""),
            "verdict_normalized": ev.get("verdict_normalized", ""),
            "verdict_detail": ev.get("verdict_detail", ""),
            "ref": ev.get("ref", ""),
            "name": ev.get("name", ""),
        } for ev in evs]
        groups.append({
            "date": d, "left": pct(d),
            "labels": labels, "label_colors": label_colors,
            "color": color, "glow": glow, "pr": best_pr,
            "tl_events": tl_events,
        })

    # Cluster near-adjacent groups (<3.2% apart)
    clusters = []
    for g in groups:
        if clusters and (g["left"] - clusters[-1]["_max"]) < 3.2:
            last = clusters[-1]
            last["labels"].extend(g["labels"])
            last["label_colors"].extend(g["label_colors"])
            last["_dates"].append(g["date"])
            last["_max"] = g["left"]
            last["tl_events"].extend(g["tl_events"])
            if g["pr"] > last["pr"]:
                last["pr"] = g["pr"]
                last["color"] = g["color"]
                last["glow"] = g["glow"]
        else:
            clusters.append({
                **g,
                "_min": g["left"], "_max": g["left"],
                "_dates": [g["date"]],
            })

    # SVG dimensions — Phase B fix 2026-06-27: bumped H to 148 to fit smaller
    # but vertically-staggered weekly tick row (ay+28) below per-cluster date (ay+14).
    W, H = 760, 148
    padL, padR = 20, 20
    ay = 96  # axis y (baseline)

    def X(p_pct):
        return padL + p_pct / 100 * (W - padL - padR)

    def fmt_date(d):
        return d.strftime("%m/%d")

    p = ['<svg viewBox="0 0 {} {}" font-family="{}" role="img" aria-label="催化时间线">'.format(W, H, SVGFONT)]

    # Axis baseline
    p.append('<line x1="{}" y1="{}" x2="{}" y2="{}" stroke="#28324f" stroke-width="1"/>'.format(padL, ay, W - padR, ay))

    # Weekly tick labels along bottom (smaller font; pushed lower to clear cluster date)
    cur = tl_start
    while cur <= tl_end:
        gx = X(pct(cur))
        p.append('<text x="{:.1f}" y="{}" fill="#4a5663" font-size="8" text-anchor="middle" font-variant-numeric="tabular-nums">{}</text>'.format(
            gx, ay + 28, cur.strftime("%m/%d")))
        cur += datetime.timedelta(days=7)

    # Today marker
    today_pct = pct(today)
    today_x = X(today_pct)
    p.append('<line x1="{x:.1f}" y1="14" x2="{x:.1f}" y2="{b}" stroke="#46c98b" stroke-width="1" stroke-dasharray="3 3"/>'.format(
        x=today_x, b=ay + 8))
    p.append('<text x="{:.1f}" y="10" fill="#46c98b" font-size="8.5" font-weight="600" text-anchor="middle">今天 {}</text>'.format(
        today_x, today.strftime("%m/%d")))

    # Render clusters
    # tooltip_divs: list of HTML strings for tooltip overlays
    tooltip_divs = []

    for ci, cl in enumerate(clusters):
        left_pct = (cl["_min"] + cl["_max"]) / 2
        cx = X(left_pct)
        color = cl["color"]
        glow = cl["glow"]
        labels = cl["labels"]
        label_colors = cl["label_colors"]

        # Date label
        ds = cl["_dates"]
        if len(ds) == 1:
            date_label = fmt_date(ds[0])
        else:
            date_label = fmt_date(ds[0]) + "–" + fmt_date(ds[-1])[3:]  # e.g. 07/28–30

        # Tooltip events for this cluster (use CSS classes, not inline style)
        # Phase B §2: extended hover info — direction, verdict chip, trigger,
        # ref (file path). All optional; fall back to note for calendar items.
        tl_evs = cl.get("tl_events", [])
        tt_rows = ""
        for ev in tl_evs:
            cat_c, _, _ = CAT[ev["cat"]]
            cat_label = CAT_LABEL[ev["cat"]]
            trigger_txt = ev.get("trigger") or ev.get("note") or ""
            trigger_txt = trigger_txt[:120]
            name_txt = ev.get("name", "")
            direction_txt = ev.get("direction", "")
            verdict_n = ev.get("verdict_normalized", "")
            verdict_d = ev.get("verdict_detail", "")
            ref_txt = ev.get("ref", "")

            # direction badge (做多/做空)
            dir_html = ""
            if direction_txt:
                if "多" in direction_txt or "LONG" in direction_txt.upper():
                    dir_color = "#46c98b"
                elif "空" in direction_txt or "SHORT" in direction_txt.upper():
                    dir_color = "#f06363"
                else:
                    dir_color = "#8a929d"
                dir_html = (
                    '<span class="tl-tt-dir" style="color:{c};margin-left:6px;'
                    'font-size:10px;font-weight:600">{d}</span>'
                ).format(c=dir_color, d=e(direction_txt))

            # verdict chip (small)
            verdict_html = ""
            if verdict_n:
                _pill_map = {
                    "ISSUED": ("pill-done", verdict_n),
                    "ARMED": ("pill-armed", verdict_n),
                    "BLOCK": ("pill-block", verdict_n),
                    "PASS": ("pill-pass", verdict_n),
                    "RETIRE": ("pill-block pill-retire", verdict_n),
                    "LIVE": ("pill-active", verdict_n),
                    "EXPLORING": ("pill-active", verdict_n),
                    "MIXED": ("pill-armed pill-mixed", verdict_n),
                }
                cls, lbl = _pill_map.get(verdict_n, ("pill-active", verdict_n))
                tip = (verdict_d or verdict_n)
                verdict_html = (
                    '<span class="pill {c}" style="margin-top:4px;display:inline-block" '
                    'title="{tt}">{lbl}</span>'
                ).format(c=cls, lbl=e(lbl), tt=e(tip))

            name_line = ('<div class="tl-tt-name" style="font-size:10.5px;color:#7b838e;'
                         'margin-top:2px">{}</div>').format(e(name_txt)) if name_txt else ""
            trigger_line = ('<div class="tl-tt-note">{}</div>').format(e(trigger_txt)) if trigger_txt else ""
            ref_line = ('<div class="tl-tt-ref" style="font-size:9.5px;color:#5e6671;'
                        'margin-top:3px;word-break:break-all;'
                        'font-family:\'Cascadia Code\',Consolas,monospace">{}</div>').format(e(ref_txt)) if ref_txt else ""

            tt_rows += (
                '<div class="tl-tt-row">'
                '<span class="tl-tt-dot" style="background:{cc}"></span>'
                '<div style="min-width:0">'
                '<div class="tl-tt-sym">{sym}'
                '{dir_html}'
                '<span class="tl-tt-cat" style="color:{cc};margin-left:6px">{cl}</span>'
                '<span class="tl-tt-date">{dt}</span>'
                '</div>'
                '{name_line}'
                '{trigger_line}'
                '{verdict_html}'
                '{ref_line}'
                '</div>'
                '</div>'
            ).format(
                cc=cat_c, sym=e(ev["sym"]), cl=e(cat_label), dt=e(ev["date"]),
                dir_html=dir_html,
                name_line=name_line,
                trigger_line=trigger_line,
                verdict_html=verdict_html,
                ref_line=ref_line,
            )

        # cx_pct for JS horizontal clamp
        cx_pct = (cx - padL) / (W - padL - padR) * 100  # 0..100%

        # Tooltip div — inline style only has left (JS sets it) and display:none
        tt_div = (
            '<div class="tl-tooltip" id="tl-tt-{ci}" data-cx-pct="{cxp:.2f}">'
            '<div class="tl-tt-hd">{dl} · {n} 事件</div>'
            '{rows}'
            '</div>'
        ).format(ci=ci, cxp=cx_pct, dl=e(date_label), n=len(tl_evs), rows=tt_rows)
        tooltip_divs.append(tt_div)

        # Wrapping <g> with data-ci for JS hover detection
        p.append('<g class="tl-cluster" data-ci="{}" style="cursor:pointer">'.format(ci))

        # Hit-test rect (invisible, covers the whole label+dot area)
        top_y = ay - 20 - len(labels[:4]) * 10 - 8
        p.append('<rect x="{:.1f}" y="{}" width="40" height="{}" fill="transparent" transform="translate(-20,0)"/>'.format(
            cx, max(8, top_y), ay + 20 - max(8, top_y)))

        # Stack ticker labels above dot (bottom-up, up to 4) — tighter, smaller font
        shown_labels = labels[:4]
        shown_colors = label_colors[:4]
        # labels sit above axis; bottom label at ay-20, each +10px up (was -22, +12)
        for i, (lbl, lc) in enumerate(zip(reversed(shown_labels), reversed(shown_colors))):
            ly = ay - 20 - i * 10
            # truncate long labels
            disp = lbl[:6] + ".." if len(lbl) > 8 else lbl
            p.append('<text x="{:.1f}" y="{}" fill="{}" font-size="8.5" font-weight="600" text-anchor="middle">{}</text>'.format(
                cx, ly, lc, e(disp)))

        # Dot
        p.append('<circle cx="{:.1f}" cy="{}" r="5" fill="{}" stroke="#141a2b" stroke-width="2"/>'.format(
            cx, ay, color))

        # Date label below dot (smaller font; sits between dot and weekly tick row at ay+28)
        p.append('<text x="{:.1f}" y="{}" fill="#5e6671" font-size="7.5" text-anchor="middle" font-variant-numeric="tabular-nums">{}</text>'.format(
            cx, ay + 14, date_label))

        p.append('</g>')  # end cluster group

    p.append('</svg>')
    svg_html = "".join(p)
    return svg_html, "".join(tooltip_divs)


def _prediction_ledger_kpi(predictions, calibration_predictions):
    """Describe legacy prediction records without implying a complete cohort."""
    ledger_rows = [row for row in (predictions or []) if isinstance(row, dict)]
    resolved_n = sum(1 for row in ledger_rows if row.get("ts_resolved"))
    calibration_rows = [
        row for row in (calibration_predictions or []) if isinstance(row, dict)
    ]

    def calibration_entry_is_closed(row):
        resolution = row.get("resolution")
        resolution_status = (
            resolution.get("status") if isinstance(resolution, dict) else ""
        )
        return any(
            str(status or "").strip().lower().startswith(("closed", "resolved"))
            for status in (row.get("status"), resolution_status)
        )

    calibration_has_closed = any(
        calibration_entry_is_closed(row) for row in calibration_rows
    )

    if ledger_rows:
        ledger_note = "旧台账已结案样本 {}/{} 条".format(
            resolved_n,
            len(ledger_rows),
        )
    else:
        ledger_note = "旧台账暂无记录"
    calibration_note = (
        "calibration 另有结案记录，尚未去重合并"
        if calibration_has_closed
        else "calibration 暂无可比结案记录"
    )
    return {
        "label": "预测台账记录",
        "value": str(len(ledger_rows)),
        "sub": " · ".join((
            ledger_note,
            calibration_note,
            "胜率暂不可确认",
            "历史回填未完成",
        )),
    }


# ─── render() ─────────────────────────────────────────────────────────────────
def render():
    # Load all data sources
    acc = rj("state/account.json")
    pos = rj("state/positions.json", {"positions": []})
    board = rj("state/board.json")
    preds = rcsv("ledger/predictions.csv")
    fills = rcsv("ledger/fills.csv")
    cash_events_root = rj("ledger/cash_events.json", {"events": []})
    cash_events = (
        cash_events_root.get("events", [])
        if isinstance(cash_events_root, dict) else []
    )
    position_transfers = rcsv("ledger/position_transfers.csv")
    marks = rcsv("ledger/marks.csv")
    inbox_raw = rtxt("state/INBOX.md")
    inbox = parse_inbox(inbox_raw)
    inbox_terminal = classify_inbox(inbox_raw, root=ROOT)
    cal = rj("state/calendar.json", {"events": []})
    cal_events = cal.get("events", [])
    # Phase B §5: state/cio_tasks.json drives the new "CIO 任务状态" tab.
    cio_tasks_data = rj("state/cio_tasks.json", {"tasks": []})
    cio_tasks = cio_tasks_data.get("tasks", []) if isinstance(cio_tasks_data, dict) else []
    dashboard_health = rj("state/dashboard_health.json", {})
    qmt_bridge_health = rj("state/qmt_bridge/health.json", {})
    qmt_snapshot = rj("state/qmt_builtin_readonly_latest.json", {})
    account_truth_policy = rj("state/account_truth_policy.json", {})
    internal_truth_mode = (
        account_truth_policy.get("mode") == "COLIN_CONFIRMED_INTERNAL_LEDGER"
        and account_truth_policy.get("qmt_required") is False
        and account_truth_policy.get("qmt_sync_enabled") is False
    )
    aging_data = rj("state/stale_position_reviews.json", {"positions": [], "summary": {}})
    aging_rows = aging_data.get("positions", []) if isinstance(aging_data, dict) else []
    aging_summary = aging_data.get("summary", {}) if isinstance(aging_data, dict) else {}
    # Phase B fix 2026-06-27 (Colin item 1): calibration.json drives the conditional /
    # ARMED queue section under the LIVE positions table. open + open_conditional get
    # surfaced alongside active positions when present.
    calib = rj("state/calibration.json", {"predictions": []})
    calib_predictions = calib.get("predictions", []) if isinstance(calib, dict) else []

    # Account KPIs — BASELINE (from state/account.json, never mutated by UI).
    # account.json is the cost-basis snapshot. Live equity is a derived value
    # computed below by marking open positions to market via fetch_live_prices().
    starting_eq = float(acc.get("equity_cny") or acc.get("available_capital") or 50000)
    performance_principal = _performance_principal(acc, starting_eq)
    hwm = float(acc.get("hwm_cny") or starting_eq)
    floor_v = float(acc.get("hard_floor_cny") or 25000)
    brake = float(acc.get("dd_brake") or 0.50)
    deployed_cost = float(acc.get("deployed") or 0)  # cost-basis CNY at entry
    fx = float(acc.get("fx_usdcny_assumption") or 7.10)
    # Prefer the reconciled cash ledger. Deriving cash as principal minus open
    # cost loses realized P&L and corporate-action proceeds (for example MBGL).
    avail_cash = _managed_available_cash(acc, starting_eq, deployed_cost)
    poslist = pos.get("positions", [])
    n_pos = len(poslist)

    # ── LIVE-MARK PASS ───────────────────────────────────────────────────────
    # Read the background Tushare cache for positions and the CSI 300 proxy.
    # Compute per-position native/CNY value + unrealized P&L, then derive
    # live equity / deployed / cash / distance-to-floor.
    live_symbols = [pp.get("symbol", "") for pp in poslist if pp.get("symbol")]
    live_symbols.extend(_latest_internal_fill_symbols(fills))
    live_symbols.append("399300.SZ")
    live_symbols = sorted({symbol for symbol in live_symbols if symbol})
    live_quotes = fetch_live_prices(live_symbols) if live_symbols else {}

    live_deployed_cny = 0.0           # Σ shares × live_px × fx
    pnl_unrealized_native = 0.0       # Σ shares × (live_px - entry_px) in native ccy
    pnl_unrealized_cny = 0.0          # ↑ × fx
    # Annotate poslist in-memory (NOT written to disk) with live-mark fields
    # so render_position() can read price/source/pnl without re-fetching.
    for pp in poslist:
        sym = (pp.get("symbol") or "").strip().upper()
        q = live_quotes.get(sym, {}) if sym else {}
        live_px = q.get("price")
        entry_px = pp.get("entry_price")
        shares = pp.get("shares")
        ccy = str(pp.get("currency") or pp.get("pnl_ccy") or "CNY").upper()
        ccy_to_cny = fx if ccy == "USD" else 1.0
        # Compute live native value and unrealized P&L when both available.
        try:
            shares_f = float(shares) if shares is not None else 0.0
        except Exception:
            shares_f = 0.0
        try:
            entry_f = float(entry_px) if entry_px is not None else 0.0
        except Exception:
            entry_f = 0.0
        if live_px is not None:
            live_val_native = shares_f * float(live_px)
            live_pnl_native = shares_f * (float(live_px) - entry_f)
            pp["_live"] = {
                "px": float(live_px),
                "ccy": ccy,
                "ccy_to_cny": ccy_to_cny,
                "change_pct": q.get("change_pct"),
                "source": q.get("source", "none_no_data"),
                "as_of": q.get("as_of", ""),
                "stale": q.get("stale", False),
                "age_min": q.get("age_min"),
                "price_status": q.get("price_status", "UNKNOWN"),
                "market_status": q.get("market_status", "UNKNOWN"),
                "degradation_reason": q.get("degradation_reason"),
                "live_val_native": live_val_native,
                "live_val_usd": live_val_native if ccy == "USD" else None,
                "live_val_cny": live_val_native * ccy_to_cny,
                "pnl_native": live_pnl_native,
                "pnl_usd": live_pnl_native if ccy == "USD" else None,
                "pnl_cny": live_pnl_native * ccy_to_cny,
                "pnl_pct": ((float(live_px) - entry_f) / entry_f * 100) if entry_f else 0.0,
            }
            live_deployed_cny += live_val_native * ccy_to_cny
            pnl_unrealized_native += live_pnl_native
            pnl_unrealized_cny += live_pnl_native * ccy_to_cny
        else:
            # No live price + no fallback → fall back to entry cost as live value
            # (so equity does not collapse to cash-only). Mark source for UI.
            cost_cny = pp.get("cost_basis_cny")
            try:
                cost_cny_f = float(cost_cny) if cost_cny is not None else (
                    shares_f * entry_f * fx)
            except Exception:
                cost_cny_f = 0.0
            pp["_live"] = {
                "px": None, "ccy": ccy, "ccy_to_cny": ccy_to_cny, "change_pct": None,
                "source": q.get("source", "none_no_data"),
                "as_of": q.get("as_of", "—"),
                "stale": True, "age_min": q.get("age_min"),
                "price_status": q.get("price_status", "NO_DATA"),
                "market_status": q.get("market_status", "UNKNOWN"),
                "degradation_reason": q.get("degradation_reason"),
                "live_val_native": shares_f * entry_f,
                "live_val_usd": shares_f * entry_f if ccy == "USD" else None,
                "live_val_cny": cost_cny_f,
                "pnl_native": 0.0,
                "pnl_usd": 0.0 if ccy == "USD" else None,
                "pnl_cny": 0.0, "pnl_pct": 0.0,
            }
            live_deployed_cny += cost_cny_f

    prediction_ledger_kpi = _prediction_ledger_kpi(preds, calib_predictions)
    pnl_unrealized = pnl_unrealized_cny  # already CNY

    # ── DERIVED LIVE EQUITY ──────────────────────────────────────────────────
    # live_equity = cash + live mark value + reconciled account adjustment.
    # Cash comes from the reconciled account venue ledger; mark-to-market only
    # shifts the open-position slice. The adjustment preserves broker-level
    # accrued fees or other small differences between cash + market value and
    # reported total assets.
    accounting_adjustment_cny = _to_float(acc.get("accounting_adjustment_cny"), 0.0)
    eq = avail_cash + live_deployed_cny + accounting_adjustment_cny
    deployed = live_deployed_cny
    # Flow-adjusted total P&L. Inherited positions enter at transfer fair value,
    # while external capital injections increase principal rather than return.
    pnl = eq - performance_principal
    pnl_realized = pnl - pnl_unrealized
    deploy_pct = deployed / eq * 100 if eq else 0
    cash_pct = avail_cash / eq * 100 if eq else 0
    dist_pct = (eq - floor_v) / eq * 100 if eq else 0

    # Count stale quotes and non-online fallbacks for top-of-page alert.
    degraded_detail = []
    for pp in poslist:
        L = pp.get("_live", {})
        src = str(L.get("source") or "none_no_data")
        if L.get("stale") or not _is_online_quote_source(src):
            sym = pp.get("symbol", "?")
            degraded_detail.append((sym, src, L.get("age_min"), bool(L.get("stale"))))
    degraded_count = len(degraded_detail)

    def _fmt_pnl_signed(x):
        if x > 0: return "+¥{:,.0f}".format(x)
        if x < 0: return "¥{:,.0f}".format(x)  # negative sign inside (¥-92 pattern)
        return "¥0"

    def _fmt_pnl_signed_cents(x):
        if x > 0: return "+¥{:,.2f}".format(x)
        if x < 0: return "¥{:,.2f}".format(x)
        return "¥0.00"

    pnl_disp = _fmt_pnl_signed(pnl)
    pnl_cls = "kt-val-muted"
    try:
        if pnl > 0: pnl_cls = "kt-val-green"
        elif pnl < 0: pnl_cls = "kt-val-red"
    except Exception:
        pass

    legacy_daily_pnl = _daily_portfolio_pnl(
        poslist, live_quotes, marks, avail_cash, fx
    )
    daily_pnl = (
        _internal_daily_account_pnl(
            poslist, fills, cash_events, live_quotes, marks, avail_cash, fx,
            session_date=legacy_daily_pnl.get("session_date"),
        )
        if internal_truth_mode else legacy_daily_pnl
    )
    daily_session = str(daily_pnl.get("session_date") or "")
    reconciled_daily = acc.get("daily_performance") or {}
    trusted_account_daily = (
        None if internal_truth_mode else _trusted_broker_account_daily_pnl(
            reconciled_daily,
            daily_session,
        )
    )
    trusted_position_daily = (
        None if internal_truth_mode else _trusted_broker_daily_position_pnl(
            reconciled_daily,
            daily_session,
        )
    )
    sold_daily = (
        {"pnl_cny": 0.0, "covered": 0, "total": 0, "missing": [],
         "rows": [], "status": "no_sells"}
        if internal_truth_mode else _qmt_same_day_sell_gross_pnl(
            qmt_snapshot, live_quotes, marks, daily_session, fx
        )
    )
    open_complete = daily_pnl.get("status") in {"complete", "no_positions"}
    sold_complete = sold_daily.get("status") in {"complete", "no_sells"}
    open_daily_value = daily_pnl.get("pnl_cny")
    sold_daily_value = sold_daily.get("pnl_cny")
    computed_internal_account_value = (
        open_daily_value if internal_truth_mode and open_complete
        else (
            float(open_daily_value or 0.0) + float(sold_daily_value or 0.0)
            if open_complete and sold_complete else None
        )
    )
    trusted_record = trusted_account_daily["record"] if trusted_account_daily else {}
    recorded_open_daily_value = _to_float(
        trusted_record.get("internal_open_position_estimate_cny"), None
    )
    recorded_sold_daily_value = _to_float(
        trusted_record.get("same_day_closed_position_gross_contribution_cny"), None
    )
    recorded_internal_account_value = _to_float(
        trusted_record.get("internal_gross_reconstruction_cny"), None
    )
    using_recorded_open = not open_complete and recorded_open_daily_value is not None
    using_recorded_sold = not sold_complete and recorded_sold_daily_value is not None
    display_open_daily_value = (
        recorded_open_daily_value if using_recorded_open else open_daily_value
    )
    display_sold_daily_value = (
        recorded_sold_daily_value if using_recorded_sold else sold_daily_value
    )
    internal_account_value = (
        computed_internal_account_value
        if computed_internal_account_value is not None
        else recorded_internal_account_value
    )

    daily_label = (
        "内部账本当日盈亏（费用待核）"
        if internal_truth_mode
        and daily_pnl.get("fees_status") == "PENDING_BROKER_STATEMENT"
        else (
            "内部账本当日净盈亏"
            if internal_truth_mode and daily_pnl.get("status") == "complete"
            else ("内部账本当日盈亏" if internal_truth_mode else "券商账户当日盈亏")
        )
    )
    if trusted_account_daily:
        daily_value = trusted_account_daily["pnl_cny"]
        return_pct = trusted_account_daily["return_pct"]
        daily_disp = "{} · {:+.2f}%".format(
            _fmt_pnl_signed_cents(daily_value), return_pct
        )
        daily_cls = "kt-val-green" if daily_value > 0 else ("kt-val-red" if daily_value < 0 else "kt-val-muted")
        daily_parts = [
            "{} · 券商账户级事实".format(trusted_account_daily["trade_date"]),
        ]
    else:
        daily_value = internal_account_value
        daily_disp = (
            _fmt_pnl_signed_cents(daily_value)
            if daily_value is not None else "内部重建缺数据"
        )
        daily_cls = (
            "kt-val-green" if daily_value is not None and daily_value > 0
            else ("kt-val-red" if daily_value is not None and daily_value < 0 else "kt-val-muted")
        )
        daily_parts = [
            "内部账本成交与现金事件重建"
            if internal_truth_mode else "内部重建，待券商同口径核对"
        ]

    if display_open_daily_value is not None:
        daily_parts.append(
            "当前{}仓当日变动 {}".format(
                daily_pnl.get("total", 0),
                _fmt_pnl_signed_cents(float(display_open_daily_value)),
            )
        )
        if using_recorded_open:
            daily_parts.append("当前持仓项采用账户记录内结构化复算")
    else:
        daily_parts.append("当前持仓日变动缺数据")

    sold_rows = sold_daily.get("rows") or []
    if display_sold_daily_value is not None and (sold_rows or using_recorded_sold):
        sold_names = "、".join(row.get("name") or row.get("symbol") for row in sold_rows)
        sold_scope = "已平" if all(row.get("fully_closed") for row in sold_rows) else "卖出"
        if not sold_names:
            sold_names = "仓位"
        daily_parts.append(
            "今日{}{}相对昨收贡献 {}".format(
                sold_scope,
                sold_names,
                _fmt_pnl_signed_cents(float(display_sold_daily_value)),
            )
        )
        if using_recorded_sold:
            daily_parts.append("同日卖出项采用账户记录内结构化复算")
    elif sold_daily.get("status") == "missing":
        daily_parts.append("同日卖出贡献缺 {}".format("、".join(sold_daily.get("missing") or [])))

    if internal_account_value is not None:
        daily_parts.append(
            "持仓与卖出毛合计 {}".format(
                _fmt_pnl_signed_cents(internal_account_value)
            )
        )
        if trusted_account_daily:
            gap = internal_account_value - trusted_account_daily["pnl_cny"]
            if abs(gap) >= 0.005:
                daily_parts.append(
                    "内部毛重建与券商账户值相差 {}".format(
                        _fmt_pnl_signed_cents(gap)
                    )
                )

    if trusted_position_daily and not trusted_account_daily:
        daily_parts.append(
            "券商当日持仓盈亏 {}（仅仍持仓口径，非账户级）".format(
                _fmt_pnl_signed_cents(trusted_position_daily["pnl_cny"])
            )
        )

    if trusted_account_daily:
        asset_change = _to_float(trusted_record.get("qmt_total_asset_change_cny"), None)
        gross_asset_gap = _to_float(
            trusted_record.get("reconstruction_minus_asset_change_cny"), None
        )
        sell_commission = _to_float(
            trusted_record.get("observed_sell_commission_cny"), None
        )
        pending_detail = _to_float(
            trusted_record.get("net_asset_change_minus_gross_less_observed_commission_cny"),
            None,
        )
        if asset_change is not None:
            daily_parts.append("账户总资产日变动 {}".format(_fmt_pnl_signed_cents(asset_change)))
        if gross_asset_gap is not None:
            daily_parts.append("毛当日盈亏与总资产日变动差 ¥{:,.2f}".format(abs(gross_asset_gap)))
        if sell_commission is not None:
            daily_parts.append("已观察卖出佣金 ¥{:,.4f}".format(abs(sell_commission)))
        if pending_detail is not None:
            daily_parts.append(
                "剩余 ¥{:,.4f} 仅标记为交割单/快照时点待解释".format(
                    abs(pending_detail)
                )
            )

    if daily_pnl.get("entry_based"):
        daily_parts.append("当日新仓按券商开仓价/成本价 {}".format(len(daily_pnl.get("entry_based") or [])))
    if daily_pnl.get("fallback"):
        daily_parts.append("marks前收 {}".format(len(daily_pnl.get("fallback") or [])))
    if daily_pnl.get("missing"):
        daily_parts.append("缺 {}".format("、".join(daily_pnl.get("missing")[:2])))
    # Keep the detailed reconciliation available to render-layer diagnostics,
    # but Colin explicitly wants this KPI tile to contain no explanatory text.
    _daily_reconciliation_detail = " · ".join(daily_parts)

    today = _bj_today()

    def cio_task_status(t):
        """Normalize cio_tasks status labels without changing canonical state."""
        s = str(t.get("status", "") or "").strip()
        sl = s.lower()
        if sl in ("pending", "planned", "plan", "todo", "to_do", "queued", "backlog"):
            return "pending"
        if sl in ("in_progress", "in-progress", "active", "running", "started", "doing"):
            return "in_progress"
        if sl in ("completed", "complete", "done", "closed", "resolved"):
            return "completed"
        if any(x in s for x in ("计划", "待开始", "待办", "排队")):
            return "pending"
        if any(x in s for x in ("进行中", "执行中", "处理中", "已开始")):
            return "in_progress"
        if any(x in s for x in ("已完成", "完成", "已关闭", "已解决")):
            return "completed"
        return "unknown"

    # Board data
    armed = board.get("armed", [])
    # Phase B §4: research_pipeline sorted by created_at_full DESC (newest first).
    # Empty string sorts to bottom by negation — entries lacking timestamp land last.
    rp = sorted(
        board.get("research_pipeline", []),
        key=lambda x: x.get("created_at_full", "0"),
        reverse=True
    )
    # Formal research files are a read-only archive source.  The browser keeps
    # its client-side sort toggle, while this merged server order makes the
    # newest formal research visible before JavaScript runs.
    af = _merged_research_archive_entries(board.get("agent_findings", []))
    dl = _merged_decision_log_entries(board.get("decision_log", []))

    # Funnel counts
    blocked_dl = sum(1 for d in dl if "BLOCK" in (d.get("verdict", "")))
    passed_dl = sum(1 for d in dl if d.get("verdict", "").startswith("PASS"))
    rejected_sys = 0
    issued = len(preds)

    # Catalysts
    catalysts = upcoming_catalysts(armed, cal_events, today, horizon_days=100)
    position_symbols = {pp.get("symbol", "") for pp in poslist}

    # ── HTML HEAD ──────────────────────────────────────────────────────────────
    # Minify CSS: strip /* comments */ and collapse whitespace for smaller HTML output.
    css_minified = re.sub(r'/\*.*?\*/', '', CSS, flags=re.DOTALL)
    css_minified = re.sub(r'\s*\n\s*', '\n', css_minified)
    css_minified = re.sub(r'[ \t]+', ' ', css_minified).strip()

    head = (
        '<!doctype html><html lang="zh" data-theme="dark"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="300">'
        '<title>KAT-Ashare · CIO A股交易台</title>'
        '<script>(function(){try{var t=localStorage.getItem("kat-ashare-theme");'
        'document.documentElement.dataset.theme=t==="light"?"light":"dark";}catch(e){'
        'document.documentElement.dataset.theme="dark";}})();</script>'
        '<style>' + css_minified + '</style>'
        '</head><body><div class="page">'
    )

    # ── HEADER (§B) ───────────────────────────────────────────────────────────
    today_str = today.strftime("%Y-%m-%d")
    header = (
        '<header class="desk-header">'
        # pulsing green dot + outer halo
        '<span class="desk-header-pulse">'
        '<span class="desk-header-pulse-core"></span>'
        '<span class="desk-header-pulse-halo"></span>'
        '</span>'
        '<h1 class="desk-header-title">'
        'KK Agentic Trading System '
        '<span class="desk-header-sep">·</span> CIO A股交易台</h1>'
        '<span class="mono desk-header-date">截至 {}</span>'.format(today_str) +
        '<div class="desk-header-actions">'
        '<span class="desk-refresh"><span class="desk-live-dot"></span>每 5 分钟自动刷新</span>'
        '<label class="theme-toggle" for="theme-toggle">'
        '<input class="theme-toggle-input" id="theme-toggle" type="checkbox" '
        'role="switch" aria-label="浅色模式" aria-checked="false">'
        '<span>浅色模式</span></label>'
        '</div>'
        '</header>'
    )

    # ── KPI TILES (§C) ────────────────────────────────────────────────────────
    # 6 tiles: shadow equity / deployed / cash / pnl / decisions / distance-to-floor
    def kpi_tile(label, val_html, val_cls, sub_html):
        sub_block = (
            '<div class="kt-sub">{}</div>'.format(sub_html)
            if sub_html is not None else ""
        )
        return (
            '<div class="kpi-tile">'
            '<div class="kt-label">{}</div>'
            '<div class="kt-val mono {}">{}</div>'
            '{}'
            '</div>'
        ).format(label, val_cls, val_html, sub_block)

    # ── KPI tiles use LIVE-marked values (not static account.json snapshot) ──
    # Equity performance is measured against flow-adjusted contributed capital.
    # Deployed-value drift remains the open-position unrealized P&L.
    eq_delta = pnl
    eq_delta_disp = (("+" if eq_delta >= 0 else "") +
                     "¥{:,.0f}".format(eq_delta))
    tile1 = kpi_tile(
        "影子权益 (LIVE)",
        "¥{:,.0f}".format(eq),
        "kt-val-green" if eq_delta > 0 else ("kt-val-red" if eq_delta < 0 else ""),
        "本金 ¥{:,.0f} · {} 累计".format(performance_principal, eq_delta_disp)
        + _principal_return_note(performance_principal)
    )

    deployed_delta = pnl_unrealized  # deployed delta == mark-to-market drift
    deployed_delta_disp = (("+" if deployed_delta >= 0 else "") +
                          "¥{:,.0f}".format(deployed_delta))
    tile2 = kpi_tile(
        "已部署 (LIVE)",
        "¥{:,.0f}".format(deployed),
        "kt-val-green" if deployed_delta > 0 else ("kt-val-red" if deployed_delta < 0 else ""),
        "成本 ¥{:,.0f} · {} · {} 仓".format(deployed_cost, deployed_delta_disp, n_pos)
    )

    tile3 = kpi_tile(
        "可用现金",
        "¥{:,.0f}".format(avail_cash),
        "",
        "{:.0f}% 干火药".format(cash_pct)
    )

    # tile4 主值 = 流量调整后总P&L；副标题拆分持仓未实现与现金/已实现残差。
    _sub_pnl = (
        '持仓未实现 {u} · {np} 仓<br>现金/已实现 {r} · 外部流入已剔除'.format(
            u=_fmt_pnl_signed(pnl_unrealized), np=n_pos,
            r=_fmt_pnl_signed(pnl_realized)
        )
    )
    tile4 = kpi_tile("总 P&amp;L (LIVE)", pnl_disp, pnl_cls, _sub_pnl)
    tile5 = kpi_tile(
        daily_label,
        daily_disp,
        daily_cls,
        None,
    )
    tile6 = kpi_tile(
        prediction_ledger_kpi["label"],
        prediction_ledger_kpi["value"],
        "",
        prediction_ledger_kpi["sub"],
    )

    kpi_section = (
        '<section class="kpi-row" aria-label="关键指标">'
        + tile1 + tile2 + tile3 + tile4 + tile5 + tile6 +
        '</section>'
    )

    # ── PORTFOLIO CURVE (§C2) ────────────────────────────────────────────────
    # Pure render-layer derivation: account.json + ledger/fills.csv +
    # ledger/marks.csv + current live quote cache. No canonical state writes.
    portfolio_curve = render_portfolio_curve_module(
        acc, fills, marks, live_quotes, position_transfers, eq,
        positions=poslist,
        cash_events=cash_events,
        internal_truth_mode=internal_truth_mode,
    )

    # ── ALERT BAR (INBOX priority gate) ───────────────────────────────────────
    blocking_entries = inbox_terminal["blocking"]
    urgent_active = [x for x in blocking_entries if x.get("section") == "URGENT"]
    decision_active = [x for x in blocking_entries if x.get("section") == "DECISION"]
    n_u = len(urgent_active)
    n_d = len(decision_active)
    n_future = len(inbox_terminal["future"])
    n_external = len(inbox_terminal["external"])
    n_resolved = len(inbox_terminal["resolved"])
    n_archive = len(inbox["ARCHIVE"])
    n_f = len(inbox["FYI"])
    fyi_items = inbox["FYI"]  # list of {ts, who, body, link}

    if n_u:
        alert_cls = "alert-urgent"
        ic = "&#9888;"
        lbl = "URGENT · CIO 必须立即处理"
        cnt = "{} 项".format(n_u)
        items_html = "".join(
            "<li>{}</li>".format(e(x.get("body", ""))) for x in urgent_active[:5]
        )
        alert_inner = (
            '<div class="al-ic" aria-label="URGENT">' + ic + '</div>'
            '<div class="al-body">'
            '<div class="al-lbl">' + lbl + '</div>'
            '<ul class="alert-bar-ul">' + items_html + '</ul>'
            '</div>'
            '<div class="al-cnt">' + cnt + '</div>'
        )
    elif n_d:
        alert_cls = "alert-decision"
        ic = "&#9678;"
        lbl = "待决策 · 等 CIO 看"
        cnt = "{} 项".format(n_d)
        items_html = "".join(
            "<li>{}</li>".format(e(x.get("body", ""))) for x in decision_active[:5]
        )
        alert_inner = (
            '<div class="al-ic" aria-label="待决策">' + ic + '</div>'
            '<div class="al-body">'
            '<div class="al-lbl">' + lbl + '</div>'
            '<ul class="alert-bar-ul">' + items_html + '</ul>'
            '</div>'
            '<div class="al-cnt">' + cnt + '</div>'
        )
    else:
        alert_cls = "alert-clear"
        ic = "&#10003;"
        lbl = "INBOX 当前清洁 · 无 URGENT / 无真实未处理"
        latest_fyi = fyi_items[-1] if fyi_items else None
        hint_html = ""
        if latest_fyi:
            hint_html = '<div class="al-hint"><b>最新 FYI</b> {}: {}</div>'.format(
                e(latest_fyi.get("ts", "")), e(latest_fyi.get("body", "")))
        alert_inner = (
            '<div class="al-ic" aria-label="清洁">' + ic + '</div>'
            '<div class="al-body">'
            '<div class="al-lbl">' + lbl + '</div>'
            + hint_html +
            '</div>'
            '<div class="al-cnt">FYI {}</div>'.format(n_f)
        )
    alert_bar = '<div class="alert-bar {}" role="alert">'.format(alert_cls) + alert_inner + '</div>'

    # ── DATA QUALITY ALERT (refresh error, stale quote, or filesystem fallback) ──
    # Sits above main alert bar so CIO sees data-quality regression instantly.
    stale_alert_html = ""
    quote_health = quote_cache_health()
    refresh_error = str(quote_health.get("last_error") or "").strip()
    refresh_category = str(quote_health.get("last_error_category") or "").strip()
    if degraded_count > 0 or refresh_error:
        if refresh_error:
            reason_map = {
                "TOKEN_NOT_INJECTED": "运行环境未注入TUSHARE_TOKEN",
                "NETWORK_PROXY_OR_CONNECTIVITY": "代理或网络无法连接Tushare验证端点",
                "NETWORK_CONNECTIVITY": "网络、DNS或TLS连接失败",
                "TUSHARE_TOKEN_VERIFICATION_WRAPPER": "Tushare token验证包装器报错（不等于订阅到期）",
                "UPSTREAM_OR_LOCAL_ERROR": "上游或本地刷新异常",
            }
            refresh_reason = reason_map.get(refresh_category, "Tushare 刷新异常")
        elif any(not _is_online_quote_source(src) for _, src, _, _ in degraded_detail):
            refresh_reason = "在线实时行情缓存尚未可用"
        else:
            refresh_reason = "在线行情缓存价格已过期"
        # Build short symbol-level breakdown so CIO knows what's degraded.
        parts = []
        for sym, src, age, is_stale in degraded_detail:
            if src == "marks_csv_fresh":
                lbl = "缓存"
            elif src.startswith("marks_csv_stale_"):
                lbl = "STALE {}m".format(age if age is not None else "?")
            elif _is_online_quote_source(src) and is_stale:
                lbl = "STALE {}m".format(age if age is not None else "?")
            elif src == "none_no_data":
                lbl = "无数据"
            else:
                lbl = src
            parts.append("{} {}".format(sym, lbl))
        detail_str = " · ".join(parts)
        if degraded_count:
            headline = "{} 个标的实时价 fallback 到 cached/stale 数据".format(
                degraded_count
            )
        else:
            headline = "在线实时行情刷新失败"
        if any(not _is_online_quote_source(src) for _, src, _, _ in degraded_detail):
            action = "已降级到 ledger/marks.csv。"
        elif degraded_count:
            action = "保留缓存价格并标记为过期。"
        else:
            action = "当前缓存价格仍可用，等待下一次刷新。"
        stale_alert_html = (
            '<div class="stale-alert" role="alert" aria-label="实时数据 fallback 警告">'
            '<span class="sa-ic">&#9888;</span>'
            '<div>'
            '<b>{headline}</b>'
            ' — {reason}，{action}'
            '<span style="color:#c4ccd6"> {dt}</span>'
            '</div>'
            '</div>'
        ).format(
            headline=e(headline),
            reason=e(refresh_reason),
            action=e(action),
            dt=e(detail_str),
        )

    quote_error_category = str(quote_health.get("last_error_category") or "").strip()
    quote_error_note = {
        "TOKEN_NOT_INJECTED": "token未注入",
        "NETWORK_PROXY_OR_CONNECTIVITY": "代理/网络连接失败",
        "NETWORK_CONNECTIVITY": "DNS/TLS/网络失败",
        "TUSHARE_TOKEN_VERIFICATION_WRAPPER": "token验证包装器异常，未判定为订阅到期",
        "UPSTREAM_OR_LOCAL_ERROR": "上游或本地刷新异常",
    }.get(quote_error_category, "")
    live_sources = sorted({
        str((pp.get("_live") or {}).get("source") or "none_no_data")
        for pp in poslist
    })
    price_states = sorted({
        str((pp.get("_live") or {}).get("price_status") or "UNKNOWN")
        for pp in poslist
    })
    market_states = sorted({
        str((pp.get("_live") or {}).get("market_status") or "UNKNOWN")
        for pp in poslist
    })
    quote_source_bar = (
        '<div class="data-source-bar" aria-label="价格数据源状态">'
        '<b>价格源</b> {sources} · 价格状态 {price_states} · 市场状态 {market_states}'
        '{error}</div>'
    ).format(
        sources=e("、".join(live_sources) or "无"),
        price_states=e("、".join(price_states) or "UNKNOWN"),
        market_states=e("、".join(market_states) or "UNKNOWN"),
        error=(" · 刷新降级：" + e(quote_error_note)) if quote_error_note else "",
    )

    qmt_fact = acc.get("broker_fact_source") or {}
    if not internal_truth_mode and not qmt_fact and isinstance(qmt_snapshot, dict):
        asset = qmt_snapshot.get("asset") or {}
        qmt_fact = {
            "queried_at_bj": qmt_snapshot.get("queried_at_bj"),
            "exporter_version": qmt_snapshot.get("exporter_version"),
            "nonzero_positions": len([
                row for row in qmt_snapshot.get("positions", [])
                if _to_float(row.get("volume"), 0.0) > 0
            ]),
            "current_client_ordinary_orders": len(qmt_snapshot.get("orders", [])),
            "history_status": (qmt_snapshot.get("history_query") or {}).get("status"),
            "cloud_conditional_orders_visibility": "UNAVAILABLE",
        }
    if internal_truth_mode:
        ledger_meta = acc.get("internal_ledger") or {}
        ordinary_orders = ledger_meta.get("ordinary_orders")
        if not isinstance(ordinary_orders, dict):
            ordinary_orders = {"status": "UNKNOWN", "count": None}
        order_count = ordinary_orders.get("count")
        order_text = (
            str(order_count)
            if ordinary_orders.get("status") == "COLIN_CONFIRMED" and order_count is not None
            else "UNKNOWN（不等于0）"
        )
        pending_fees = ledger_meta.get("pending_fee_fill_ids") or []
        historical_pending = ledger_meta.get("historical_pending_fee_positions") or []
        fee_text = "待核" if pending_fees or historical_pending or str(ledger_meta.get("cash_status") or "").find("待核") >= 0 else "已确认"
        qmt_source_bar = (
            '<div class="data-source-bar" aria-label="内部账本账户事实源状态">'
            '<b>账户/持仓事实源</b> Colin确认+内部账本 · {asof} · {positions}仓 · '
            '普通委托 {orders} · 费用 {fees} · QMT不要求且同步已禁用</div>'
        ).format(
            asof=e(_display_field(
                ledger_meta.get("last_fill_reported_at_bj")
                or acc.get("as_of")
                or ledger_meta.get("migrated_at_bj")
            )),
            positions=e(len([row for row in pos.get("positions", []) if _to_float(row.get("shares"), 0) > 0])),
            orders=e(order_text),
            fees=e(fee_text),
        )
    else:
        qmt_status = str(qmt_bridge_health.get("status") or "UNVERIFIED")
        qmt_version = str(qmt_fact.get("exporter_version") or "UNKNOWN")
        qmt_source_bar = (
            '<div class="data-source-bar" aria-label="完整QMT账户事实源状态">'
            '<b>账户/持仓事实源</b> 完整QMT内置只读 {version} · {asof} · {positions}仓 · '
            '当前客户端可见普通委托 {orders} · 历史成交 {history} · 云条件单不可见 · '
            'bridge {status}</div>'
        ).format(
            version=e(qmt_version),
            asof=e(_display_field(qmt_fact.get("queried_at_bj"))),
            positions=e(_display_field(qmt_fact.get("nonzero_positions"))),
            orders=e(_display_field(qmt_fact.get("current_client_ordinary_orders"))),
            history=e(_display_field(qmt_fact.get("history_status"))),
            status=e(qmt_status),
        )

    # ── INBOX CARD (§E) ───────────────────────────────────────────────────────
    # Phase 2b: All three panes embedded in DOM; JS toggles visibility.
    # Default active tab: fyi (per README §Interactions default 'fyi').

    def ib_tab_html(key, label, sub, accent, count, is_active):
        tint_map = {
            "#f06363": "rgba(240,99,99,.10)",
            "#e0a93b": "rgba(224,169,59,.10)",
            "#8a929d": "rgba(138,146,157,.10)",
        }
        tint = tint_map.get(accent, "rgba(138,146,157,.10)")
        if is_active:
            style = (
                '--tab-accent:{accent};--tab-tint:{tint};'
                'border:1px solid {accent};border-left:2px solid {accent};'
                'background:{tint};'
            ).format(accent=accent, tint=tint)
            chev_color = accent
        else:
            style = '--tab-accent:{accent};border:1px solid #28304a;border-left:2px solid {accent};background:#0e1322;'.format(accent=accent)
            chev_color = "#3a4656"
        return (
            '<button class="ib-tab" style="{style}" data-tab="{key}" '
            'role="tab" aria-selected="{sel}" tabindex="{ti}" type="button">'
            '<span class="ib-count mono" style="color:{accent}">{count}</span>'
            '<div style="flex:1;min-width:0">'
            '<div class="ib-label" style="color:{accent}">{label}</div>'
            '<div class="ib-sub">{sub}</div>'
            '</div>'
            '<span class="ib-chev" style="color:{chev}">›</span>'
            '</button>'
        ).format(style=style, key=key, accent=accent, count=count,
                 label=label, sub=sub, chev=chev_color,
                 sel="true" if is_active else "false",
                 ti="0" if is_active else "-1")

    # Phase B §5: FYI relabeled to LOG; new "CIO 任务状态" tab.
    log_sub = "{} 条 · 时间倒序".format(n_f) if n_f else "无"
    urgent_sub = "无 · 全部已读" if n_u == 0 else "{} 条".format(n_u)
    dec_sub = (
        "未处理 {} · 未来 {} · 外部 {} · 已处理 {}".format(
            n_d, n_future, n_external, n_resolved
        )
    )

    # CIO tasks tab — count tasks by normalized status so label drift does not
    # make planned/in-progress work disappear from the render.
    n_t_pending = sum(1 for t in cio_tasks if cio_task_status(t) == "pending")
    n_t_inprog = sum(1 for t in cio_tasks if cio_task_status(t) == "in_progress")
    n_t_done = sum(1 for t in cio_tasks if cio_task_status(t) == "completed")
    n_t_unknown = sum(1 for t in cio_tasks if cio_task_status(t) == "unknown")
    n_t_total = len(cio_tasks)
    tasks_sub = "{} 进 · {} 待 · {} 完".format(n_t_inprog, n_t_pending, n_t_done)
    if n_t_unknown:
        tasks_sub += " · {} 未识别".format(n_t_unknown)

    task_source_asof = str(cio_tasks_data.get("as_of", "") or "").strip() if isinstance(cio_tasks_data, dict) else ""
    task_source_date = task_source_asof[:10]
    task_source_stale = bool(task_source_date and task_source_date < today.isoformat())
    health_status = str(dashboard_health.get("status", "") or "").strip().upper() if isinstance(dashboard_health, dict) else ""
    health_asof = str(dashboard_health.get("as_of", "") or "").strip() if isinstance(dashboard_health, dict) else ""
    health_date = health_asof[:10]
    health_stale = bool(health_date and health_date < today.isoformat())
    if health_status == "OK" and not health_stale:
        health_label = "OK " + (health_asof[11:16] if len(health_asof) >= 16 else health_asof)
        health_color = "#46c98b"
    elif health_status:
        suffix = " · 滞后" if health_stale else ""
        health_label = health_status + (" " + health_asof[11:16] if len(health_asof) >= 16 else "") + suffix
        health_color = "#f06363" if health_status == "FAIL" else "#e0a93b"
    else:
        health_label = "未校验"
        health_color = "#e0a93b"

    rail_html = (
        ib_tab_html("urgent", "URGENT", urgent_sub, "#f06363", n_u, False) +
        ib_tab_html("decision", "待决策", dec_sub, "#e0a93b", n_d, False) +
        ib_tab_html("log", "LOG", log_sub, "#8a929d", n_f, True) +
        ib_tab_html("tasks", "CIO 任务状态", tasks_sub, "#38bdf8", n_t_total, False)
    )

    # Status mini-card
    last_ts = max((item.get("ts", "") for item in fyi_items), default="") or "—"
    sources = len(set(item.get("who", "") for item in fyi_items if item.get("who")))
    status_card = (
        '<div class="ib-status">'
        '<div class="ib-st-hd">留言板状态</div>'
        '<div class="ib-st-row"><span>LOG 累计</span>'
        '<span class="ib-st-val">{}</span></div>'.format(n_f) +
        '<div class="ib-st-row"><span>最后留言</span>'
        '<span class="ib-st-val">{}</span></div>'.format(e(last_ts[5:] if len(last_ts) > 10 else last_ts)) +
        '<div class="ib-st-row"><span>留言来源</span>'
        '<span class="ib-st-val">{}</span></div>'.format(sources) +
        '<div class="ib-st-row"><span>历史归档</span>'
        '<span class="ib-st-val">{}</span></div>'.format(n_archive) +
        '<div class="ib-st-row"><span>任务源</span>'
        '<span class="ib-st-val" style="color:{}">{}</span></div>'.format(
            "#e0a93b" if task_source_stale else "#cbd3dd",
            e((task_source_asof or "—") + (" · 滞后" if task_source_stale else ""))
        ) +
        '<div class="ib-st-row"><span>看板校验</span>'
        '<span class="ib-st-val" style="color:{}">{}</span></div>'.format(
            health_color,
            e(health_label)
        ) +
        '</div>'
    )

    # FYI pane content (reversed = newest first)
    fyi_sorted = sorted(fyi_items, key=lambda item: item.get("ts", ""), reverse=True)
    if fyi_sorted:
        fyi_rows = ""
        for item in fyi_sorted:
            link_html = ""
            if item.get("link"):
                link_html = '<div class="ib-row-link">{}</div>'.format(e(item["link"]))
            fyi_rows += (
                '<div class="ib-row">'
                '<div class="ib-row-meta">'
                '<span class="ib-row-ts">{}</span>'
                '<span class="ib-row-who">{}</span>'
                '</div>'
                '<div class="ib-row-body">{}</div>'
                '{}'
                '</div>'
            ).format(e(item.get("ts", "")), e(item.get("who", "")),
                     e(item.get("body", "")), link_html)
        fyi_body = '<div class="ib-scroll">' + fyi_rows + '</div>'
    else:
        fyi_body = '<div class="ib-empty">无 FYI 留言</div>'

    # URGENT pane content
    if urgent_active:
        urgent_rows = "".join(
            '<div class="ib-row"><div class="ib-row-body" style="color:#ffb4a9">{}</div></div>'.format(
                e(x.get("body", ""))
            )
            for x in urgent_active
        )
        urgent_body = '<div class="ib-scroll">' + urgent_rows + '</div>'
    else:
        urgent_body = '<div class="ib-empty">无 URGENT 留言 · 全部已读</div>'

    # DECISION pane content.  Keep retained evidence visible, but separate true
    # blockers from future tracking, external waiting, and canonical resolution.
    def _terminal_rows(title, rows, color, badge):
        if not rows:
            return ""
        body = '<div class="ib-pane-hint" style="margin:8px 0;color:{}">{} · {}</div>'.format(
            color, e(title), len(rows)
        )
        for item in rows:
            terminal = item.get("terminal_normalized") or {}
            detail = ""
            if terminal.get("status") == STATUS_CIO_RESOLVED:
                detail = terminal.get("canonical_ref", "")
            elif terminal.get("status") == STATUS_TRACK_FUTURE:
                detail = "下次复核 " + terminal.get("next_review_date", "")
            elif terminal.get("status") == STATUS_WAIT_EXTERNAL:
                detail = "等待 " + terminal.get("waiting_for", "")
            elif item.get("classification_errors"):
                detail = "；".join(item.get("classification_errors") or [])
            body += (
                '<div class="ib-row"><div class="ib-row-meta">'
                '<span class="pill" style="color:{color}">{badge}</span>'
                '<span class="ib-row-link">{detail}</span></div>'
                '<div class="ib-row-body">{text}</div></div>'
            ).format(
                color=color,
                badge=e(badge),
                detail=e(detail),
                text=e(item.get("body", "")),
            )
        return body

    decision_terminal_rows = (
        _terminal_rows("真实未处理", decision_active, "#f06363", "阻断发布")
        + _terminal_rows("未来日期跟踪", inbox_terminal["future"], "#38bdf8", "未来跟踪")
        + _terminal_rows("等待 Colin / 外部事实", inbox_terminal["external"], "#e0a93b", "外部等待")
        + _terminal_rows("CIO 已处理并保留证据", inbox_terminal["resolved"], "#46c98b", "已处理")
    )
    if decision_terminal_rows:
        dec_body = '<div class="ib-scroll">' + decision_terminal_rows + '</div>'
    else:
        dec_body = '<div class="ib-empty">无当前待决策、未来跟踪或外部等待</div>'

    # Phase B §5: CIO 任务状态 pane with 3 nested sub-tabs (计划/进行中/已完成).
    # Each sub-tab renders a slice of cio_tasks filtered by status field.
    def _duration_human(start_ts, end_ts):
        """Return '~50min' / '~3h12m' / '~2d' style human duration. ts ISO 'YYYY-MM-DD HH:MM:SS'."""
        try:
            t0 = datetime.datetime.fromisoformat(start_ts)
            t1 = datetime.datetime.fromisoformat(end_ts) if end_ts else datetime.datetime.now()
            secs = max(0, int((t1 - t0).total_seconds()))
        except Exception:
            return ""
        if secs < 60:
            return "{}s".format(secs)
        mins = secs // 60
        if mins < 60:
            return "{}min".format(mins)
        hrs = mins // 60
        rem_m = mins - hrs * 60
        if hrs < 24:
            return "{}h{}m".format(hrs, rem_m) if rem_m else "{}h".format(hrs)
        days = hrs // 24
        rem_h = hrs - days * 24
        return "{}d{}h".format(days, rem_h) if rem_h else "{}d".format(days)

    def _task_row(t, chip_label, chip_cls, primary_ts_label, primary_ts_val, extra_meta_html):
        """Render a single CIO task row inside the tasks pane."""
        tid = t.get("id", "")
        subject = t.get("subject", "") or t.get("active_form", "")
        desc = t.get("description", "")
        return (
            '<div class="ib-row">'
            '<div class="ib-row-meta">'
            '<span class="ib-row-ts">[#{tid}]</span>'
            '<span class="ib-row-who">{cl}</span>'
            '<span class="pill {chip_cls}" style="margin-left:auto">{lbl}</span>'
            '</div>'
            '<div class="ib-row-body" title="{tt}">{subj}</div>'
            '<div class="ib-row-link" style="color:#5e6671;margin-top:2px">'
            '{prefix} {ts} {extra}'
            '</div>'
            '</div>'
        ).format(
            tid=e(tid),
            cl=e(t.get("owner", "CIO") or "CIO"),
            chip_cls=chip_cls, lbl=e(chip_label),
            tt=e(desc[:300]),
            subj=e(subject),
            prefix=e(primary_ts_label),
            ts=e(primary_ts_val or "—"),
            extra=extra_meta_html or "",
        )

    # Build 3 sub-tab bodies
    pending_rows = ""
    pending_tasks = [t for t in cio_tasks if cio_task_status(t) == "pending"]
    for t in pending_tasks:
        pending_rows += _task_row(
            t, "待开始", "pill-dormant",
            "创建", t.get("created_at", "")[:19],
            ""
        )
    if not pending_rows:
        pending_body = '<div class="ib-empty">无计划中任务</div>'
    else:
        pending_body = '<div class="ib-scroll">' + pending_rows + '</div>'

    inprog_rows = ""
    inprog_tasks = [t for t in cio_tasks if cio_task_status(t) == "in_progress"]
    for t in inprog_tasks:
        started = t.get("started_at", "")
        dur = _duration_human(started, None) if started else ""
        extra = '<span style="color:#e0a93b">· 持续 ~{}</span>'.format(e(dur)) if dur else ""
        inprog_rows += _task_row(
            t, "进行中", "pill-armed",
            "开始", started[:19] if started else "—",
            extra
        )
    if not inprog_rows:
        inprog_body = '<div class="ib-empty">无进行中任务</div>'
    else:
        inprog_body = '<div class="ib-scroll">' + inprog_rows + '</div>'

    done_rows = ""
    # Newest completed first for relevance
    done_tasks = sorted(
        [t for t in cio_tasks if cio_task_status(t) == "completed"],
        key=lambda t: t.get("completed_at", "") or "0", reverse=True
    )
    for t in done_tasks:
        started = t.get("started_at", "")
        completed = t.get("completed_at", "")
        dur = _duration_human(started, completed) if started and completed else ""
        extra = '<span style="color:#46c98b">· 用时 {}</span>'.format(e(dur)) if dur else ""
        done_rows += _task_row(
            t, "完成", "pill-done",
            "完成", completed[:19] if completed else "—",
            extra
        )
    if not done_rows:
        done_body = '<div class="ib-empty">无已完成任务</div>'
    else:
        done_body = '<div class="ib-scroll">' + done_rows + '</div>'

    # Sub-tab pills (visually) + sub-panes. Default sub-tab = in_progress.
    task_source_note = ""
    if task_source_asof:
        task_source_note = (
            '<div class="ib-row-link" style="margin:-2px 0 10px;color:{c}">'
            '数据源 state/cio_tasks.json · as_of {asof}{suffix}</div>'
        ).format(
            c="#e0a93b" if task_source_stale else "#5e6671",
            asof=e(task_source_asof),
            suffix=" · 早于今日, 需 CIO 同步后才会显示今日任务" if task_source_stale else "",
        )
    tasks_body = (
        task_source_note
        +
        '<div class="task-subtabs" role="tablist" aria-label="CIO 任务状态分类">'
        '<button class="task-subtab" data-subtab="inprog" '
        'role="tab" aria-selected="true" type="button">进行中 {n_inp}</button>'
        '<button class="task-subtab task-subtab-inactive" data-subtab="pending" '
        'role="tab" aria-selected="false" type="button">计划 {n_pend}</button>'
        '<button class="task-subtab task-subtab-inactive" data-subtab="done" '
        'role="tab" aria-selected="false" type="button">已完成 {n_done}</button>'
        '</div>'
        '<div id="task-subpane-inprog" role="tabpanel">{inprog_body}</div>'
        '<div id="task-subpane-pending" role="tabpanel" style="display:none">{pending_body}</div>'
        '<div id="task-subpane-done" role="tabpanel" style="display:none">{done_body}</div>'
    ).format(
        n_inp=n_t_inprog, n_pend=n_t_pending, n_done=n_t_done,
        inprog_body=inprog_body, pending_body=pending_body, done_body=done_body
    )

    # Phase 2b: all four panes in DOM; JS switches display. Default: log visible.
    def ib_pane(pane_id, dot_color, title, hint, body_html, visible):
        return (
            '<div class="inbox-pane" id="{id}" role="tabpanel" style="{ds}">'
            '<div class="ib-pane-hd">'
            '<span class="ib-pane-dot" style="background:{dc}"></span>'
            '<span class="ib-pane-title">{title}</span>'
            '{hint_html}'
            '</div>'
            '{body}'
            '</div>'
        ).format(
            id=pane_id,
            ds="" if visible else "display:none",
            dc=dot_color,
            title=title,
            hint_html='<span class="ib-pane-hint">{}</span>'.format(hint) if hint else "",
            body=body_html
        )

    inbox_pane_html = (
        ib_pane("ib-pane-urgent", "#f06363", "URGENT · 待处理", "", urgent_body, False) +
        ib_pane("ib-pane-decision", "#e0a93b", "INBOX 终态 · 当前与跟踪", "未处理 · 未来 · 外部 · 已处理", dec_body, False) +
        ib_pane("ib-pane-log", "#8a929d", "LOG · 时间倒序", "↕ 滚动查看全部", fyi_body, True) +
        ib_pane("ib-pane-tasks", "#38bdf8", "CIO 任务状态", "计划 · 进行中 · 已完成", tasks_body, False)
    )

    inbox_card = (
        '<section class="card" aria-label="INBOX workers留言板">'
        '<div class="card-hd">'
        '<span class="tick tick-amber"></span>'
        '<span class="card-label">INBOX · workers 留言板</span>'
        '<span class="card-meta">URGENT {} · 未处理 {} · 未来 {} · 外部 {} · 已处理 {} · LOG {} · Archive {} · 任务 {}</span>'
        '</div>'.format(n_u, n_d, n_future, n_external, n_resolved, n_f, n_archive, n_t_total) +
        '<div class="inbox-panes">'
        '<div class="inbox-rail" role="tablist" aria-label="INBOX 分类">'
        + rail_html + status_card +
        '</div>'
        '<div style="flex:1;min-width:0">'
        + inbox_pane_html +
        '</div>'
        '</div>'
        '</section>'
    )

    # ── POSITIONS TABLE (§F) ──────────────────────────────────────────────────
    # 7-col semantic <table>: 标的 | 成本价 | 现价 | 持仓 | 持仓价值 | 浮动盈亏 | 备注
    # Live price from the Tushare background cache with marks.csv fallback. Numbers
    # right-aligned, monospace, tabular-nums. Color: green=up / red=down.
    def fmt_money(v, ccy="CNY"):
        try:
            val = float(v)
        except Exception:
            return "—"
        ccy = (ccy or "CNY").upper()
        if ccy == "USD":
            return "${:,.2f}".format(val)
        if ccy == "CNY":
            return "¥{:,.2f}".format(val)
        return "{:,.2f} {}".format(val, ccy)

    def render_position_row(pp):
        sym = pp.get("symbol", "?")
        name = str(pp.get("name") or "").strip()
        entry = pp.get("entry_price")
        shares = pp.get("shares")
        size_pct = pp.get("size_pct")
        stop = pp.get("stop")
        stop_pct = pp.get("stop_pct", "")
        target = pp.get("target", "")
        target_pct = pp.get("target_pct", "")
        ceil_v = pp.get("add_on_price_ceiling")
        horizon = pp.get("horizon", "")
        prob = pp.get("prob_P")
        L = pp.get("_live", {})
        ccy = str(pp.get("currency") or pp.get("pnl_ccy") or L.get("ccy") or "CNY").upper()

        # Col 1: 标的 (name first, code as secondary text)
        main_label = name or sym
        sub_label = sym if name else ""
        col_sym = (
            '<span class="pos-name">{name}</span>'
            '<span class="pos-code">{code}</span>'
        ).format(name=e(main_label), code=e(sub_label))

        # Col 2: 成本价 — only the per-share entry price.
        try:
            shares_f = float(shares) if shares is not None else 0.0
        except Exception:
            shares_f = 0.0
        col_cost = '<span class="px-main">{}</span>'.format(fmt_money(entry, ccy))

        # Col 3: 现价 — price/change main line plus the existing quote time only.
        live_px = L.get("px")
        if live_px is None:
            col_live = '<span class="px-main pnl-zero">— (--%)</span>'
        else:
            chg_pct = L.get("change_pct")
            if chg_pct is not None:
                chg_cls = "pnl-pos" if chg_pct > 0 else ("pnl-neg" if chg_pct < 0 else "pnl-zero")
                chg_text = "{:+.2f}%".format(chg_pct)
            else:
                chg_cls = "pnl-zero"
                chg_text = "--%"
            quote_timestamp = _fmt_quote_timestamp(L.get("as_of"))
            col_live = (
                '<span class="px-main">{px} <span class="{cls}">({chg})</span></span>{timestamp}'
            ).format(
                px=fmt_money(live_px, ccy),
                cls=chg_cls,
                chg=chg_text,
                timestamp=(
                    '<span class="px-sub quote-as-of">{}</span>'.format(e(quote_timestamp))
                    if quote_timestamp else ""
                ),
            )

        # Col 4: 持仓 — pure share count, without a unit sub-line.
        try:
            shares_main = "{:g}".format(shares_f) if shares is not None else "—"
        except Exception:
            shares_main = str(shares) if shares is not None else "—"
        col_shares = '<span class="px-main">{}</span>'.format(shares_main)

        # Col 5: 持仓价值 — shares × live native price + CNY risk rail
        live_val_native = L.get("live_val_native")
        live_val_cny = L.get("live_val_cny")
        if live_val_native is None or live_px is None:
            col_value = '<span class="px-main pnl-zero">—</span><span class="px-sub">无实时数据</span>'
        else:
            native_v = float(live_val_native)
            cny_v = float(live_val_cny or 0)
            if ccy == "CNY":
                sub = "CNY"
            else:
                sub = "&asymp;&yen;{:,.0f} <span style=\"color:#6b7480\">@fx{:.2f}</span>".format(cny_v, fx)
            col_value = (
                '<span class="px-main">{native}</span>'
                '<span class="px-sub">{sub}</span>'
            ).format(native=fmt_money(native_v, ccy), sub=sub)

        # Col 6: 浮动盈亏 — one line with explicit signs for amount and return.
        pnl_native = L.get("pnl_native")
        if pnl_native is None or live_px is None:
            col_pnl = '<span class="px-main pnl-zero">— (--%)</span>'
        else:
            pnl_v = float(pnl_native)
            pnl_cls_c = "pnl-pos" if pnl_v > 0 else ("pnl-neg" if pnl_v < 0 else "pnl-zero")
            sign = "+" if pnl_v >= 0 else "-"
            try:
                pnl_pct_raw = L.get("pnl_pct")
                pnl_pct = float(pnl_pct_raw) if pnl_pct_raw is not None else None
            except Exception:
                pnl_pct = None
            pnl_pct_text = "{:+.2f}%".format(pnl_pct) if pnl_pct is not None else "--%"
            col_pnl = (
                '<span class="px-main {cls}">{sign}{amount} ({pct})</span>'
            ).format(
                cls=pnl_cls_c,
                sign=sign,
                amount=fmt_money(abs(pnl_v), ccy),
                pct=pnl_pct_text,
            )

        # Col 7: 备注 — size_pct + horizon + stop + add-on ceiling + P
        note_bits = []
        if size_pct is not None:
            try: note_bits.append('<span class="note-anchor">{:.1f}%</span>'.format(float(size_pct)))
            except Exception: pass
        if horizon: note_bits.append(e(horizon))
        if stop:
            stop_extra = " ({})".format(e(stop_pct)) if stop_pct else ""
            note_bits.append('止损 <span class="pnl-neg">{}{}</span>'.format(fmt_money(stop, ccy), stop_extra))
        if target:
            tgt_extra = " ({})".format(e(target_pct)) if target_pct else ""
            note_bits.append('目标 <span class="pnl-pos">{}{}</span>'.format(e(target), tgt_extra))
        if ceil_v:
            note_bits.append('加仓顶 {}'.format(fmt_money(ceil_v, ccy)))
        if prob is not None:
            try: note_bits.append("P {:.2f}".format(float(prob)))
            except Exception: pass
        col_note = " · ".join(note_bits) if note_bits else "—"

        return (
            '<tr>'
            '<td class="col-sym">{c1}</td>'
            '<td>{c2}</td>'
            '<td>{c3}</td>'
            '<td>{c4}</td>'
            '<td>{c5}</td>'
            '<td>{c6}</td>'
            '<td class="col-note">{c7}</td>'
            '</tr>'
        ).format(c1=col_sym, c2=col_cost, c3=col_live, c4=col_shares, c5=col_value, c6=col_pnl, c7=col_note)

    # Phase B fix 2026-06-27 (Colin item 1): build conditional/ARMED queue from
    # calibration.json. Filter: include rows where resolution.status in (open,
    # open_conditional) AND symbol not already in LIVE poslist (avoid double-print).
    # Each entry gets a state badge so CIO can never mistake it for a LIVE row.
    live_position_syms = {(pp.get("symbol") or "").upper() for pp in poslist}

    def _queue_state_meta(p):
        """Return (badge_cls, badge_label, sort_priority).
        sort: open_conditional (with imminent trigger) > ARMED (with date) > open."""
        status = ((p.get("resolution") or {}).get("status", "") or "").lower()
        dec_type = (p.get("decision_type", "") or "").lower()
        if status == "open_conditional":
            return ("qt-badge-cond", "等触发 · CONDITIONAL", 1)
        if "armed" in dec_type or "armed" in status:
            return ("qt-badge-armed", "ARMED · 条件单", 2)
        if status == "open":
            return ("qt-badge-open", "OPEN · 已发", 3)
        return ("qt-badge-armed", e(status or dec_type or "—").upper(), 4)

    queue_entries = []
    for p in calib_predictions:
        sym = (p.get("symbol") or "").upper()
        if not sym or sym in live_position_syms:
            continue
        status = ((p.get("resolution") or {}).get("status", "") or "").lower()
        # skip already-resolved (closed_hit/closed_miss/skipped_pre_trigger/etc.)
        if status not in ("open", "open_conditional"):
            continue
        queue_entries.append(p)

    # Sort: open_conditional first (most actionable), then ARMED by catalyst date hint
    def _q_sort(p):
        cls, _lbl, prio = _queue_state_meta(p)
        # Secondary sort by decision_date desc
        dd = p.get("decision_date", "") or ""
        return (prio, -ord(dd[0]) if dd else 0, dd)
    queue_entries.sort(key=_q_sort)

    # Fetch live prices for queue symbols too.
    queue_syms = [(p.get("symbol") or "").upper() for p in queue_entries]
    queue_live = fetch_live_prices(queue_syms) if queue_syms else {}

    def render_queue_row(p):
        sym = (p.get("symbol") or "?").upper()
        name = p.get("symbol", "") + (" · " + p.get("decision_type", "")) if p.get("decision_type") else sym
        badge_cls, badge_lbl, _ = _queue_state_meta(p)
        ccy = str(p.get("currency") or "CNY").upper()
        size_pct = p.get("size_pct_equity") if p.get("size_pct_equity") is not None else p.get("size_pct")
        shares = p.get("shares")
        entry = p.get("entry_price") if p.get("entry_price") is not None else p.get("entry_price_usd")
        stop = p.get("stop_price") if p.get("stop_price") is not None else p.get("stop_price_usd")
        tlo = p.get("target_price_low") if p.get("target_price_low") is not None else p.get("target_price_usd_low")
        thi = p.get("target_price_high") if p.get("target_price_high") is not None else p.get("target_price_usd_high")
        prob = p.get("prob_P") if p.get("prob_P") is not None else p.get("stated_probability")
        thesis = p.get("thesis_summary", "") or ""
        ref = p.get("decision_ref", "")
        dec_type = p.get("decision_type", "")
        catalyst_hint = ""
        # decision_date often = catalyst-anchored date for conditional entries
        if p.get("decision_date"):
            catalyst_hint = p.get("decision_date")

        # Col 1: symbol + decision type
        col_sym = (
            '<span class="qt-tk">{}</span>'
            '<span class="qt-name">{}</span>'
        ).format(e(sym), e(dec_type[:48] if dec_type else ""))

        # Col 2: state badge + (optional) catalyst date sub
        col_state = (
            '<span class="qt-badge {bc}">{bl}</span>'
            '{date_sub}'
        ).format(
            bc=badge_cls, bl=e(badge_lbl),
            date_sub=('<span class="qt-sub">触发参考 {}</span>'.format(e(catalyst_hint))
                      if catalyst_hint else "")
        )

        # Col 3: size / shares
        size_bits = []
        if size_pct is not None:
            try: size_bits.append("{:.1f}%".format(float(size_pct)))
            except Exception: pass
        if shares is not None:
            try: size_bits.append("{:g} 股".format(float(shares)))
            except Exception: pass
        col_size = " · ".join(size_bits) if size_bits else "—"

        # Col 4: entry / stop / target
        plan_bits = []
        if entry is not None:
            try: plan_bits.append("入 {}".format(fmt_money(entry, ccy)))
            except Exception: pass
        if stop is not None:
            try: plan_bits.append('止损 <span class="pnl-neg">{}</span>'.format(fmt_money(stop, ccy)))
            except Exception: pass
        if tlo is not None or thi is not None:
            try:
                if tlo and thi and tlo != thi:
                    plan_bits.append('目标 <span class="pnl-pos">{}-{}</span>'.format(fmt_money(tlo, ccy), fmt_money(thi, ccy)))
                elif tlo:
                    plan_bits.append('目标 <span class="pnl-pos">{}</span>'.format(fmt_money(tlo, ccy)))
            except Exception: pass
        if prob is not None:
            try: plan_bits.append("P {:.2f}".format(float(prob)))
            except Exception: pass
        col_plan = " · ".join(plan_bits) if plan_bits else "—"

        # Col 5: live price if available + thesis summary
        L = queue_live.get(sym, {}) if sym else {}
        live_px = L.get("px") if isinstance(L, dict) else None
        live_html = ""
        if live_px is not None:
            chg = L.get("change_pct")
            chg_str = ""
            if chg is not None:
                cls = "pnl-pos" if chg > 0 else ("pnl-neg" if chg < 0 else "pnl-zero")
                sign = "+" if chg >= 0 else ""
                chg_str = ' · 日 <span class="{c}">{s}{p:.2f}%</span>'.format(
                    c=cls, s=sign, p=chg)
            live_html = '<b>现价 {}</b>{}<br>'.format(fmt_money(live_px, ccy), chg_str)

        # 1-line thesis (truncate at ~160 chars)
        thesis_short = thesis if len(thesis) <= 160 else (thesis[:158] + "..")
        ref_html = ""
        if ref:
            ref_html = '<br><span style="color:#5e6671;font-size:9.5px;word-break:break-all;font-family:Cascadia Code,Consolas,monospace">{}</span>'.format(e(ref))
        col_note = '<div class="qt-note">{}{}{}</div>'.format(live_html, e(thesis_short), ref_html)

        return (
            '<tr>'
            '<td class="col-sym">{c1}</td>'
            '<td class="col-state">{c2}</td>'
            '<td>{c3}</td>'
            '<td>{c4}</td>'
            '<td class="col-note">{c5}</td>'
            '</tr>'
        ).format(c1=col_sym, c2=col_state, c3=col_size, c4=col_plan, c5=col_note)

    if queue_entries:
        # MECE counts: classify each entry exactly once via _queue_state_meta
        # (CONDITIONAL > ARMED > OPEN). Avoids double-count when an entry is both
        # resolution.status=open AND decision_type contains "armed".
        n_cond = 0
        n_armed_q = 0
        n_open = 0
        for p in queue_entries:
            badge_cls, _lbl, _prio = _queue_state_meta(p)
            if badge_cls == "qt-badge-cond":
                n_cond += 1
            elif badge_cls == "qt-badge-armed":
                n_armed_q += 1
            elif badge_cls == "qt-badge-open":
                n_open += 1
        queue_meta_bits = []
        if n_cond: queue_meta_bits.append("{} CONDITIONAL".format(n_cond))
        if n_armed_q: queue_meta_bits.append("{} ARMED".format(n_armed_q))
        if n_open: queue_meta_bits.append("{} OPEN".format(n_open))
        queue_meta_html = " · ".join(queue_meta_bits) or "{} 项".format(len(queue_entries))
        queue_rows_html = "".join(render_queue_row(p) for p in queue_entries)
        queue_block_html = (
            '<div class="pos-queue-block" aria-label="条件单待命队列">'
            '<div class="pos-queue-hd">'
            '<span class="pos-queue-tick"></span>'
            '<span class="pos-queue-label">条件单 · 待命入场队列</span>'
            '<span class="pos-queue-meta">{meta} · 非 LIVE 持仓</span>'
            '</div>'
            '<table class="pos-queue-table" aria-label="条件单待命队列表格">'
            '<thead><tr>'
            '<th class="col-sym">标的</th>'
            '<th class="col-state">状态</th>'
            '<th>仓位</th>'
            '<th>计划入场 / 止损 / 目标</th>'
            '<th class="col-note">现价 / thesis</th>'
            '</tr></thead>'
            '<tbody>{rows}</tbody>'
            '</table>'
            '</div>'
        ).format(meta=queue_meta_html, rows=queue_rows_html)
    else:
        queue_block_html = ""

    def _aging_delta(value, overdue_label="逾期"):
        if value is None:
            return "未登记"
        try:
            days = int(value)
        except Exception:
            return "未登记"
        if days > 0:
            return "{}天".format(days)
        if days == 0:
            return "今天"
        return "{}{}天".format(overdue_label, abs(days))

    def _aging_status_meta(status):
        return {
            "FRESH": ("aging-fresh", "正常"),
            "REVIEW_SOON": ("aging-soon", "即将复核"),
            "REVIEW_DUE": ("aging-due", "应复核"),
            "CATALYST_OVERDUE": ("aging-expired", "催化剂逾期"),
            "HORIZON_EXPIRED": ("aging-expired", "持有期到期"),
            "METADATA_GAP": ("aging-gap", "资料缺口"),
        }.get(status, ("aging-gap", e(status or "未知")))

    aging_block_html = ""
    if aging_rows:
        aging_row_html = []
        for row in aging_rows:
            status_cls, status_label = _aging_status_meta(row.get("status"))
            catalyst_status = row.get("catalyst_status")
            catalyst_text = {
                "NOT_REGISTERED": "未登记",
                "PENDING": row.get("catalyst_due_date") or "待发生",
                "OVERDUE": "逾期 " + str(row.get("catalyst_due_date") or ""),
            }.get(catalyst_status, catalyst_status or "未登记")
            last_underwritten = row.get("last_underwritten_date") or "未登记"
            aging_row_html.append(
                '<tr>'
                '<td><span class="aging-name">{name}</span>'
                '<span class="aging-code">{symbol}</span></td>'
                '<td>{age}</td>'
                '<td>{underwritten}</td>'
                '<td>{next_review}</td>'
                '<td>{midpoint}</td>'
                '<td>{hard}</td>'
                '<td>{catalyst}</td>'
                '<td><span class="aging-status {status_cls}">{status_label}</span></td>'
                '</tr>'.format(
                    name=e(row.get("name") or row.get("symbol") or "?"),
                    symbol=e(row.get("symbol") or "?"),
                    age=_aging_delta(row.get("age_days"), overdue_label=""),
                    underwritten=e(last_underwritten),
                    next_review=e(_aging_delta(row.get("days_to_next_review"))),
                    midpoint=e(_aging_delta(row.get("days_to_midpoint"))),
                    hard=e(_aging_delta(row.get("days_to_hard_horizon"))),
                    catalyst=e(catalyst_text),
                    status_cls=status_cls,
                    status_label=e(status_label),
                )
            )
        aging_meta = (
            "{total}仓 · 应复核 {due} · 即将复核 {soon} · 截至 {as_of}"
        ).format(
            total=len(aging_rows),
            due=aging_summary.get("review_due", 0),
            soon=aging_summary.get("review_soon", 0),
            as_of=e(aging_data.get("as_of") or "—"),
        )
        aging_block_html = (
            '<div class="aging-block" aria-label="持仓老化与强制重估">'
            '<div class="aging-hd">'
            '<span class="aging-tick"></span>'
            '<span class="aging-label">持仓老化 · 强制重估</span>'
            '<span class="aging-meta">{meta}</span>'
            '</div>'
            '<table class="aging-table" aria-label="持仓老化状态表">'
            '<thead><tr>'
            '<th>标的</th><th>已持有</th><th>最近重承保</th>'
            '<th>距下次复核</th><th>距中点</th><th>距上限</th>'
            '<th>催化剂期限</th><th>状态</th>'
            '</tr></thead>'
            '<tbody>{rows}</tbody>'
            '</table>'
            '</div>'
        ).format(meta=aging_meta, rows="".join(aging_row_html))

    if poslist:
        rows_html = "".join(render_position_row(pp) for pp in poslist)
        # Footer aggregates thesis refs + mark notes so we don't lose narrative.
        foot_bits = []
        for pp in poslist:
            sym = pp.get("symbol", "?")
            name = str(pp.get("name") or "").strip()
            label = "{} ({})".format(name, sym) if name else sym
            refs = " · ".join(filter(None, [pp.get("thesis_ref", ""), pp.get("rework_ref", "")]))
            mark_txt = pp.get("mark", "")
            inner = []
            if mark_txt:
                inner.append('<b>当前标记:</b> ' + e(mark_txt))
            if refs:
                inner.append('thesis: ' + e(refs))
            if inner:
                foot_bits.append(
                    '<div class="pf-row"><b>{}</b> · {}</div>'.format(
                        e(label), " · ".join(inner)))
        foot_html = ""
        if foot_bits:
            foot_html = '<div class="pos-table-foot">' + "".join(foot_bits) + '</div>'

        pos_content = (
            '<table class="pos-table" aria-label="当前持仓 mark-to-market 表格">'
            '<thead><tr>'
            '<th class="col-sym">标的</th>'
            '<th>成本价</th>'
            '<th>现价</th>'
            '<th>持仓</th>'
            '<th>持仓价值</th>'
            '<th>浮动盈亏</th>'
            '<th class="col-note">备注</th>'
            '</tr></thead>'
            '<tbody>'
            + rows_html +
            '</tbody>'
            '</table>'
            + aging_block_html
            + foot_html
            + queue_block_html  # Phase B fix Colin item 1: conditional/ARMED queue
        )
    else:
        # Even with zero LIVE positions, surface the queue so HONA conditional
        # and ARMED queue stay visible.
        if queue_block_html:
            pos_content = (
                '<div class="empty" style="padding-bottom:6px">尚无 LIVE 持仓 · '
                '下表是已发条件单 / ARMED 待命队列。</div>'
                + aging_block_html
                + queue_block_html
            )
        else:
            pos_content = '<div class="empty">尚未发出任何决策。在 thesis 通过前瞻数字核查 + 质询队 risk-pricing 之前,不发单。</div>'

    # Card header right-meta: live deploy % + stale flag if any + queue count
    queue_n = len(queue_entries)
    queue_suffix = (" · 队列 {} 项".format(queue_n)) if queue_n else ""
    if degraded_count:
        pos_right_meta = "{n} LIVE · 部署 {p:.0f}% · &#9888; {s} 标的数据降级{qs}".format(
            n=n_pos, p=deploy_pct, s=degraded_count, qs=queue_suffix)
    else:
        pos_right_meta = "{n} LIVE · 部署 {p:.0f}%{qs}".format(
            n=n_pos, p=deploy_pct, qs=queue_suffix)
    pos_card = (
        '<section class="card pos-card" aria-label="当前持仓与待命队列">'
        '<div class="card-hd-tight">'
        '<span class="tick tick-green"></span>'
        '<span class="card-label">当前持仓 + 待命队列</span>'
        '<span class="card-meta">' + pos_right_meta + '</span>'
        '</div>'
        + pos_content +
        '</section>'
    )

    # ── CATALYST TIMELINE (§G) ────────────────────────────────────────────────
    tl_svg, tl_tooltips = svg_timeline(catalysts, today, position_symbols)
    n_cat = len(catalysts)
    tl_card = (
        '<section class="card" aria-label="时间线">'
        '<div class="card-hd-tight">'
        '<span class="tick tick-cyan"></span>'
        '<span class="card-label">时间线</span>'
        '<span class="card-meta">{} 事件 / 100d</span>'.format(n_cat) +
        '</div>'
        # SVG + tooltip overlay wrapper (position:relative so tooltips anchor correctly)
        '<div style="margin-top:10px;position:relative" id="tl-wrap">'
        + tl_svg
        + tl_tooltips +
        '</div>'
        '<div class="tl-legend" aria-label="图例">'
        '<span class="tl-leg-item"><span class="tl-leg-dot" style="background:#f06363"></span>活仓催化 · 仓位风险事件</span>'
        '<span class="tl-leg-item"><span class="tl-leg-dot" style="background:#e0a93b"></span>待命触发 · ARMED 条件单</span>'
        '<span class="tl-leg-item"><span class="tl-leg-dot" style="background:#38bdf8"></span>日历事件 · 全市场 catalysts</span>'
        '</div>'
        '</section>'
    )

    # ── ARMED TRIGGERS (§H) ──────────────────────────────────────────────────
    def armed_date_tag(a):
        try:
            d = datetime.date.fromisoformat(a.get("catalyst_date", "")[:10])
            n = (d - today).days
            if n < 0: return d, n, "past"
            if n <= 14: return d, n, "imminent"
            if n <= 35: return d, n, "soon"
            return d, n, ""
        except Exception:
            return None, None, ""

    armed_sorted = sorted(armed, key=lambda a: (armed_date_tag(a)[1] is None, armed_date_tag(a)[1] or 9999))

    if armed_sorted:
        tg_rows = ""
        for a in armed_sorted:
            d, n, urg = armed_date_tag(a)
            sym = a.get("symbol", "?")
            direction = a.get("direction", "")
            trigger = a.get("trigger", "")
            ref = a.get("ref", "")
            status = a.get("status", "")

            if d is not None:
                when_label = "{} · {}".format(d.strftime("%m/%d"), days_until(d, today))
                when_cls = {"imminent": "tg-when-imminent", "soon": "tg-when-soon"}.get(urg, "tg-when-neutral")
                when_html = '<span class="tg-when {}">{}</span>'.format(when_cls, e(when_label))
            else:
                when_html = '<span class="tg-when tg-when-neutral">无日期</span>'

            dir_c = "tg-dir-long" if "多" in direction or "LONG" in direction.upper() else "tg-dir-neutral"
            dir_label = "做多" if "多" in direction else ("delta 中性" if "delta" in direction.lower() else e(direction))

            tg_rows += (
                '<div class="tg-row">'
                '<div class="tg-hd">'
                '<span class="tg-sym">{sym}</span>'
                '<span class="tg-dir {dc}">{dl}</span>'
                '{when}'
                '<span style="margin-left:auto">{status}</span>'
                '</div>'
                '<div class="tg-trigger"><b>触发:</b> {trigger}</div>'
                '<div class="tg-ref">{ref}</div>'
                '</div>'
            ).format(
                sym=e(sym), dc=dir_c, dl=dir_label,
                when=when_html,
                status=pill(status),
                trigger=e(trigger),
                ref=e(ref)
            )
    else:
        tg_rows = '<div class="empty">暂无待命项。</div>'

    armed_card = (
        '<section class="card" aria-label="待命监控">'
        '<div class="card-hd-tight">'
        '<span class="tick tick-amber"></span>'
        '<span class="card-label">待命 · 监控</span>'
        '<span style="font-size:11px;color:#6b7480;margin-left:4px">按催化日期升序</span>'
        '<span class="card-meta">{}</span>'.format(len(armed)) +
        '</div>'
        + tg_rows +
        '</section>'
    )

    # ── RESEARCH ARCHIVE (§J) ─────────────────────────────────────────────────
    # Phase 2b: filter chips + sort toggle wired via JS.
    # Each archive-row carries data-status for JS filter; data-seq for sort order.
    def af_status_key(f):
        """Map finding → 5-bucket key (case-aware markers; fallback to status/subject).

        Bug fix: 之前 3 档 fallback all → 'active',造成 "进行中 27" 假象。
        新 5 档:issued / armed / block / hold / active(真进行中)。
        finding 34-39 新 schema 用 status 而非 verdict;subject 描述性文字含偶发
        关键词("HARD BLOCKER" 等),仅作为最末 fallback 防漏分。
        """
        if f.get("archive_source") == "formal_research_file":
            return "source"
        vn = (f.get("verdict_normalized", "") or "").strip().upper()
        if vn == "ISSUED":
            return "issued"
        if vn == "ARMED":
            return "armed"
        if (vn == "BLOCK" or "RISK_QUESTION" in vn
                or "RISK_PREMIUM" in vn or "INSUFFICIENT" in vn):
            return "block"
        if vn in ("PASS", "RETIRE", "MIXED"):
            return "hold"
        if vn in ("LIVE", "EXPLORING"):
            return "active"

        v = f.get("verdict", "") or ""
        status = f.get("status", "") or ""
        subject = f.get("subject", "") or f.get("topic", "") or ""
        # 决策语义优先 verdict/status,避免 subject 描述性文字误伤(如 #38 subject
        # 含 "HARD BLOCKER" 但 status="RETIRE final" 才是真 disposition)。
        primary = " ".join([v, status])
        up = primary.upper()
        # Order matters: ARMED > issued > block > hold > active.
        # ARMED first so #30 "KBR conditional armed·LGND KILL" lands in armed
        # (KBR primary disposition), not block (KILL secondary).
        if "ARMED" in up or "条件单" in primary or "条件做多" in primary or "待命" in primary:
            return "armed"
        if "ISSUED" in up or "ISSUE-READY" in up or "已发" in primary or "已成交" in primary or "DONE" in up or "完成" in primary:
            return "issued"
        if ("BLOCK" in up or "RISK_QUESTION" in up or "RISK_PREMIUM" in up
                or "INSUFFICIENT" in up or "否决" in primary or "关闭" in primary or "KILL" in up):
            return "block"
        if ("PASS" in up or "监控" in primary or "休眠" in primary or "DORMANT" in up
                or "DEPRIORITIZE" in up or "RETIRE" in up or "放弃" in primary):
            return "hold"
        if "LIVE" in up or "进行中" in primary or "下一重心" in primary or "IN PROGRESS" in up:
            return "active"
        # primary 空(只 subject 有内容)→ 退化用 subject
        sub_up = subject.upper()
        if "ARMED" in sub_up or "条件单" in subject:
            return "armed"
        if "ISSUED" in sub_up or "已发" in subject:
            return "issued"
        # fallback: 未命中 marker 的 scan finding (e.g. "3 个候选" / "空档期")
        # 视为 dormant 历史而非 active 进行中 — 避免 "进行中" 计数虚高。
        return "hold"

    if af:
        # Counts for chip labels (5 buckets)
        n_all = len(af)
        n_issued = sum(1 for f in af if af_status_key(f) == "issued")
        n_armed = sum(1 for f in af if af_status_key(f) == "armed")
        n_active = sum(1 for f in af if af_status_key(f) == "active")
        n_block = sum(1 for f in af if af_status_key(f) == "block")
        n_hold = sum(1 for f in af if af_status_key(f) == "hold")
        n_source = sum(1 for f in af if af_status_key(f) == "source")

        # Phase B fix 2026-06-27: default sort = 时间倒序 (latest first per Colin item 3);
        # 序号顺序 still selectable via toggle.
        chips_html = (
            '<div class="toolbar" id="ar-chips">'
            '<span class="chip chip-active" data-filter="all">全部 {}</span>'
            '<span class="chip chip-inactive" data-filter="issued">ISSUED 报告 {}</span>'
            '<span class="chip chip-inactive" data-filter="armed">ARMED {}</span>'
            '<span class="chip chip-inactive" data-filter="active">进行中 {}</span>'
            '<span class="chip chip-inactive" data-filter="block">风险质询 {}</span>'
            '<span class="chip chip-inactive" data-filter="hold">PASS·休眠 {}</span>'
            '<span class="chip chip-inactive" data-filter="source">正式文件 {}</span>'
            '<span class="chip-sep"></span>'
            '<button class="chip chip-active" id="ar-sort-btn" data-sort="rev" type="button">⌃ 时间倒序</button>'
            '</div>'
        ).format(n_all, n_issued, n_armed, n_active, n_block, n_hold, n_source)

        archive_rows = ""
        for i, f in enumerate(af, 1):
            # Schema bridge: legacy rows use title/subject + points/finding;
            # normalized rows use topic + key_findings/evidence_strength/caveats/next_actions.
            pts_html = ""
            pts_src = f.get("points") or f.get("finding") or []
            if isinstance(pts_src, str):
                pts_src = [pts_src]
            if not pts_src:
                pts_src = []
                for label, key in (
                    ("Findings", "key_findings"),
                    ("Evidence", "evidence_strength"),
                    ("Caveats", "caveats"),
                    ("Next", "next_actions"),
                ):
                    val = f.get(key)
                    if val:
                        pts_src.append("{}: {}".format(label, val))
                if not pts_src and f.get("raw_disposition"):
                    pts_src.append("Disposition: {}".format(f.get("raw_disposition")))
            for pt in pts_src:
                pts_html += "<li>{}</li>".format(e(pt))

            verdict_text = (
                f.get("verdict") or f.get("status")
                or f.get("raw_disposition") or f.get("verdict_detail") or ""
            )
            # Phase B §3: prefer created_at_full + precision; fall back to legacy date.
            ts_disp = fmt_created_at(
                f.get("created_at_full", ""),
                f.get("created_at_precision", ""),
                f.get("date", "") or f.get("created_at", "")
            )
            title_text = f.get("title") or f.get("subject") or f.get("topic") or ""
            src_text = " · ".join(
                x for x in (
                    f.get("source_label", ""), f.get("agent", ""),
                    f.get("type", ""), f.get("source_path", ""),
                ) if x
            )
            sk = af_status_key(f)
            # Phase B §3: use verdict_normalized for the pill; fall back to raw verdict text.
            if f.get("archive_source") == "formal_research_file":
                pill_html = (
                    '<span class="pill pill-pass" '
                    'title="仅标识正式文件存在，不代表评级或投资结论">正式研究文件</span>'
                )
            else:
                pill_html = pill_normalized(
                    f.get("verdict_normalized", ""),
                    f.get("verdict_detail", ""),
                    verdict_text
                )

            # Phase B fix 2026-06-27: data-ts attribute carries created_at_full
            # (or fallback date as 'YYYY-MM-DD 00:00:00') so client-side sort by
            # time-desc lands newest entries on top.
            raw_ts_full = (f.get("created_at_full", "") or "").strip()
            if not raw_ts_full:
                fb_d = ((f.get("date", "") or f.get("created_at", "")) or "").strip()
                raw_ts_full = (fb_d + " 00:00:00") if fb_d else "0000-00-00 00:00:00"
            archive_rows += (
                '<div class="archive-row" data-status="{sk}" data-seq="{seq}" data-ts="{ts_iso}">'
                '<div class="ar-meta">'
                '<span class="ar-idx">{seq}</span>'
                '<div style="flex:1;min-width:0">'
                '<div class="ar-ts-src">'
                '<span class="ar-ts">{ts}</span>'
                '<span class="ar-src">{src}</span>'
                '</div>'
                '<div class="ar-title">{title}</div>'
                '<div class="ar-pill-wrap">{pill_html}</div>'
                '</div>'
                '</div>'
                '<ul class="ar-pts">{pts}</ul>'
                '</div>'
            ).format(
                sk=sk, seq=i,
                ts_iso=e(raw_ts_full),
                ts=e(ts_disp),
                src=e(src_text),
                title=e(title_text),
                pill_html=pill_html,
                pts=pts_html
            )

        af_content = '<div class="archive-scroll" id="ar-scroll">' + archive_rows + '</div>'
    else:
        chips_html = ""
        af_content = '<div class="empty">暂无子 agent 发现。</div>'

    archive_card = (
        '<section class="card" aria-label="研究档案">'
        '<div class="card-hd" style="flex-wrap:wrap">'
        '<span class="tick tick-cyan"></span>'
        '<span class="card-label">研究档案</span>'
        + chips_html +
        '</div>'
        + af_content +
        '</section>'
    )

    # ── PIPELINE (§K) ─────────────────────────────────────────────────────────
    # 同 archive 5-档 categorization 应用到 status 字段；默认展示全部，
    # 让 CIO 在第一眼看到完整研究队列而不是预过滤的未完成子集。
    def rp_status_key(r):
        status = (r.get("status", "") or "")
        up = status.upper()
        if "ARMED" in up or "条件单" in status or "条件做多" in status or "待命" in status:
            return "armed"
        if "ISSUED" in up or "ISSUE-READY" in up or "已发" in status or "已成交" in status or "DONE" in up or "完成" in status:
            return "issued"
        if ("BLOCK" in up or "RISK_QUESTION" in up or "RISK_PREMIUM" in up
                or "INSUFFICIENT" in up or "否决" in status or "关闭" in status or "KILL" in up):
            return "block"
        if ("PASS" in up or "监控" in status or "休眠" in status or "DORMANT" in up
                or "DEPRIORITIZE" in up or "RETIRE" in up or "放弃" in status):
            return "hold"
        if "LIVE" in up or "进行中" in status or "下一重心" in status:
            return "active"
        return "hold"

    if rp:
        # Counts for chip labels (5 buckets)
        rp_n_all = len(rp)
        rp_n_issued = sum(1 for r in rp if rp_status_key(r) == "issued")
        rp_n_armed = sum(1 for r in rp if rp_status_key(r) == "armed")
        rp_n_active = sum(1 for r in rp if rp_status_key(r) == "active")
        rp_n_block = sum(1 for r in rp if rp_status_key(r) == "block")
        rp_n_hold = sum(1 for r in rp if rp_status_key(r) == "hold")

        rp_chips_html = (
            '<div class="toolbar" id="rp-chips" role="tablist" aria-label="研究管线筛选">'
            '<button class="chip chip-active" data-filter="all" type="button" role="tab" aria-selected="true" aria-controls="rp-scroll">全部 {}</button>'
            '<button class="chip chip-inactive" data-filter="issued" type="button" role="tab" aria-selected="false" aria-controls="rp-scroll">ISSUED/完成 {}</button>'
            '<button class="chip chip-inactive" data-filter="armed" type="button" role="tab" aria-selected="false" aria-controls="rp-scroll">ARMED {}</button>'
            '<button class="chip chip-inactive" data-filter="active" type="button" role="tab" aria-selected="false" aria-controls="rp-scroll">未完成 {}</button>'
            '<button class="chip chip-inactive" data-filter="block" type="button" role="tab" aria-selected="false" aria-controls="rp-scroll">风险质询 {}</button>'
            '<button class="chip chip-inactive" data-filter="hold" type="button" role="tab" aria-selected="false" aria-controls="rp-scroll">PASS·休眠 {}</button>'
            '</div>'
        ).format(rp_n_all, rp_n_issued, rp_n_armed, rp_n_active, rp_n_block, rp_n_hold)

        pl_rows = ""
        for i, r in enumerate(rp, 1):
            status_text = r.get("status", "")
            # Phase B §4: use verdict_normalized when present for pill colors.
            v_norm = r.get("verdict_normalized", "")
            if v_norm and v_norm in _VERDICT_NORMALIZED_PILL:
                # extract first class for border lookup (e.g. "pill-block pill-retire" → "pill-block")
                cls_first = _VERDICT_NORMALIZED_PILL[v_norm].split()[0]
                _bd_map = {
                    "pill-armed": "rgba(224,169,59,.32)",
                    "pill-active": "rgba(56,189,248,.30)",
                    "pill-done": "rgba(70,201,139,.30)",
                    "pill-block": "rgba(240,99,99,.32)",
                    "pill-dormant": "rgba(138,146,157,.24)",
                    "pill-pass": "rgba(154,163,174,.22)",
                }
                _tx_map = {
                    "pill-armed": "#e0a93b",
                    "pill-active": "#38bdf8",
                    "pill-done": "#46c98b",
                    "pill-block": "#f06363",
                    "pill-dormant": "#8a929d",
                    "pill-pass": "#9aa3ae",
                }
                bd_color = _bd_map.get(cls_first, "#28304a")
                tx_color = _tx_map.get(cls_first, "#8a929d")
                # Status text shows verdict_normalized first, then detail (or raw status)
                stat_label = v_norm
                stat_detail = r.get("verdict_detail", "") or status_text
            else:
                bd_color = pill_border_color(status_text)
                tx_color = pill_text_color(status_text)
                stat_label = status_text
                stat_detail = ""
            note = r.get("note", "")
            sk = rp_status_key(r)
            ts_disp = fmt_created_at(
                r.get("created_at_full", ""),
                r.get("created_at_precision", ""),
                ""
            )
            stat_detail_html = ('<div class="pl-status-text" style="color:#7b838e;'
                                'font-size:10.5px;margin-top:3px">{}</div>'.format(e(stat_detail))
                                ) if stat_detail else ""
            pl_rows += (
                '<div class="pipeline-row" data-status="{sk}">'
                '<div>'
                '<div class="pl-idx-ts">'
                '<span class="pl-idx">{i}.</span>'
                '<span class="pl-ts">{ts}</span>'
                '</div>'
                '<div class="pl-title">{title}</div>'
                '</div>'
                '<div class="pl-status" style="border-left-color:{bd}">'
                '<div class="pl-status-text" style="color:{tx}">{stat}</div>'
                '{stat_detail_html}'
                '</div>'
                '<div>'
                '<div class="pl-detail">{det}</div>'
                '{note_html}'
                '</div>'
                '</div>'
            ).format(
                sk=sk, i=i,
                ts=e(ts_disp),
                title=e(r.get("title", "")),
                bd=bd_color, tx=tx_color,
                stat=e(stat_label),
                stat_detail_html=stat_detail_html,
                det=e(r.get("detail", "")),
                note_html='<div class="pl-detail2">{}</div>'.format(e(note)) if note else ""
            )
        pl_content = (
            '<div class="pipeline-header">'
            '<span class="pl-col-hd">待办 / 主题</span>'
            '<span class="pl-col-hd">状态</span>'
            '<span class="pl-col-hd">详情</span>'
            '</div>'
            '<div class="pipeline-scroll" id="rp-scroll">' + pl_rows + '</div>'
        )
    else:
        rp_chips_html = ""
        pl_content = '<div class="empty">暂无。</div>'

    pipeline_card = (
        '<section class="card" aria-label="研究管线">'
        '<div class="card-hd" style="flex-wrap:wrap">'
        '<span class="tick tick-amber"></span>'
        '<span class="card-label">研究管线</span>'
        '<span class="card-meta">{} · 时间倒序</span>'.format(len(rp)) +
        rp_chips_html +
        '</div>'
        + pl_content +
        '</section>'
    )

    # ── DECISION WALL (§L) ────────────────────────────────────────────────────
    # Phase 2b: ALL rows embedded in DOM; JS controls display:none/block per page+filter.
    PER_PAGE = 6
    n_dl = len(dl)
    n_pages = max(1, -(-n_dl // PER_PAGE))  # ceil division

    # Phase B fix 2026-06-27 (Colin item 2 + 6):
    # (a) Prefer verdict_normalized 8-bucket taxonomy over raw verdict text mapping.
    # (b) Sort decision_log DESC by created_at_full so latest decisions sit on top.
    # (c) Rename "已发" chip to "ISSUED+LIVE" to disambiguate vs Archive's "ISSUED 报告"
    #     and Funnel's "已发出决策" (= len(preds), canonical ledger count).
    def dw_verdict_key(d):
        """Map decision entry → filter key for JS using verdict_normalized first."""
        vn = (d.get("verdict_normalized", "") or "").strip().upper()
        if vn == "ISSUED" or vn == "LIVE":
            return "issued"
        if vn == "ARMED":
            return "armed"
        if (vn == "BLOCK" or "RISK_QUESTION" in vn or "RISK_PREMIUM" in vn
                or "INSUFFICIENT" in vn or vn == "RETIRE"):
            return "block"
        if vn == "PASS":
            return "pass"
        # Fallback to legacy verdict text mapping for entries lacking taxonomy
        pc = pill_cls(d.get("verdict", ""))
        if pc == "pill-done": return "issued"
        if pc == "pill-armed": return "armed"
        if pc == "pill-block": return "block"
        if pc in ("pill-pass", "pill-dormant"): return "pass"
        return "other"

    # Phase B fix 2026-06-27 (Colin item 2): sort by created_at_full DESC, tie-break
    # by original insertion order (preserved via stable sort).
    def _dw_sort_key(d):
        ts = (d.get("created_at_full", "") or "").strip()
        if not ts:
            fb = (d.get("date", "") or "").strip()
            ts = (fb + " 00:00:00") if fb else "0000-00-00 00:00:00"
        return ts
    dl_sorted = sorted(dl, key=_dw_sort_key, reverse=True)

    if dl_sorted:
        # Filter chip counts (use sorted list now)
        n_issued = sum(1 for d in dl_sorted if dw_verdict_key(d) == "issued")
        n_armed_dl = sum(1 for d in dl_sorted if dw_verdict_key(d) == "armed")
        n_block_dl = sum(1 for d in dl_sorted if dw_verdict_key(d) == "block")
        n_pass_dl = sum(1 for d in dl_sorted if dw_verdict_key(d) == "pass")
        n_other_dl = sum(1 for d in dl_sorted if dw_verdict_key(d) == "other")

        # Phase B fix 2026-06-27 (Colin item 6): rename "已发" → "ISSUED+LIVE 状态"
        # so Colin sees it's a verdict-status filter on this log (board.json),
        # NOT the canonical ledger count (which is the funnel's "已发出决策" = len(preds)).
        dw_chips = (
            '<div class="toolbar" id="dw-chips">'
            '<span class="chip chip-active" data-filter="all">全部 {all}</span>'
            '<span class="chip chip-inactive" data-filter="issued">ISSUED+LIVE 状态 {iss}</span>'
            '<span class="chip chip-inactive" data-filter="armed">ARMED 待命 {arm}</span>'
            '<span class="chip chip-inactive" data-filter="block">风险质询/RETIRE {blk}</span>'
            '<span class="chip chip-inactive" data-filter="pass">PASS {pas}</span>'
            '<span class="chip chip-inactive" data-filter="other">其他 {oth}</span>'
            '</div>'
        ).format(all=len(dl_sorted), iss=n_issued, arm=n_armed_dl,
                 blk=n_block_dl, pas=n_pass_dl, oth=n_other_dl)

        # ALL rows embedded; JS toggles display. Each row carries data-verdict for filter.
        dw_rows = ""
        for idx, d in enumerate(dl_sorted):
            vk = dw_verdict_key(d)
            # Initial display: only first PER_PAGE rows visible (page 0, filter "all")
            display = "" if idx < PER_PAGE else "display:none"
            # Phase B fix 2026-06-27 (Colin item 2): timestamp with second precision via
            # fmt_created_at(created_at_full, precision); legacy date_only keeps ~est marker.
            ts_disp = fmt_created_at(
                d.get("created_at_full", ""),
                d.get("created_at_precision", ""),
                d.get("date", "")
            )
            # Phase B fix 2026-06-27: prefer verdict_normalized for chip color
            v_norm = d.get("verdict_normalized", "")
            v_detail = d.get("verdict_detail", "")
            v_raw = d.get("verdict", "")
            if v_norm:
                pill_html = pill_normalized(v_norm, v_detail, v_raw)
            else:
                pill_html = pill(v_raw)
            dw_rows += (
                '<div class="dwall-row dec-row" data-verdict="{vk}" data-idx="{idx}" style="{ds}">'
                '<span class="dw-date">{date}</span>'
                '<span class="dw-subject">{subj}</span>'
                '<span>{pill_html}</span>'
                '<span class="dw-reason">{reason}</span>'
                '</div>'
            ).format(
                vk=vk,
                idx=idx,
                ds=display,
                date=e(ts_disp),
                subj=e(d.get("subject", "")),
                pill_html=pill_html,
                reason=e(d.get("reason", ""))
            )

        dw_pagination = (
            '<div class="dw-pagination">'
            '<button id="dw-prev" class="dw-page-btn dw-page-btn-disabled" aria-label="上一页" disabled>‹ 上一页</button>'
            '<span class="dw-page-num" id="dw-page-num">第 1 / {} 页</span>'.format(n_pages) +
            '<button id="dw-next" class="dw-page-btn{}" aria-label="下一页"{}>下一页 ›</button>'.format(
                " dw-page-btn-disabled" if n_pages <= 1 else "",
                " disabled" if n_pages <= 1 else "") +
            '</div>'
        )

        # Phase B fix 2026-06-27 (Colin item 2): rename section "决策日志 · 否决墙" → "决策日志"
        # (drop "否决墙" — log shows all verdicts, not just BLOCKs). "决策时间" replaces "日期".
        dw_content = (
            '<div class="card-hd" style="flex-wrap:wrap;margin-bottom:14px">'
            '<span class="tick tick-red"></span>'
            '<span class="card-label">决策日志</span>'
            '<span style="font-size:11px;color:#6b7480;margin-left:4px">时间倒序 · 秒级精度</span>'
            + dw_chips +
            '</div>'
            '<div class="dwall-header">'
            '<span class="dw-col-hd">决策时间</span>'
            '<span class="dw-col-hd">标的 / 事项</span>'
            '<span class="dw-col-hd">状态</span>'
            '<span class="dw-col-hd">理由</span>'
            '</div>'
            '<div id="dw-body">'
            + dw_rows +
            '</div>'
            + dw_pagination
        )
    else:
        dw_content = '<div class="empty">暂无决策记录。</div>'

    dwall_card = '<section class="card" aria-label="决策日志">' + dw_content + '</section>'


    # ── ASSEMBLE PAGE ─────────────────────────────────────────────────────────
    # Tier 1 (first viewport): alert-bar -> KPI -> portfolio curve -> INBOX -> 持仓
    # Tier 2 (analysis): 催化时间线 -> 待命
    # Tier 3 (reference / below-the-fold): 研究档案 -> 管线 -> 决策日志

    below_fold_divider = (
        '<div class="section-divider">'
        '<span class="sd-label">参考存档 · 研究记忆 · below the fold</span>'
        '<span class="sd-line"></span>'
        '</div>'
    )

    footer = (
        '<footer>'
        '<b>文件系统 = 唯一真相源</b> · 账户/持仓由完整QMT内置只读桥同步后渲染 · '
        '<code>state/*.json</code> + <code>ledger/predictions.csv</code> + '
        '<code>state/board.json</code> · 无第二真相源。'
        '</footer>'
    )

    body = (
        '<main>'
        + stale_alert_html
        + qmt_source_bar
        + quote_source_bar
        + alert_bar
        + kpi_section
        + portfolio_curve
        + '<div class="main-stack">'
        + inbox_card
        + pos_card
        + tl_card
        + armed_card
        + '</div>'
        + below_fold_divider
        + '<div class="main-stack">'
        + archive_card
        + pipeline_card
        + dwall_card
        + '</div>'
        + footer
        + '</main>'
    )

    # ── Phase 2b: Inline Vanilla JS ───────────────────────────────────────────
    # Zero dependencies. DOMContentLoaded. No inline onclick. No external src.
    # 4 handlers: INBOX tabs / Decision Wall filter+pagination /
    #             Research Archive filter+sort / Catalyst Timeline hover tooltip.
    JS = r"""
<script>
document.addEventListener('DOMContentLoaded', function() {

/* ── 0. THEME PREFERENCE ───────────────────────────────────────────────── */
(function() {
  var control = document.getElementById('theme-toggle');
  var root = document.documentElement;
  if (!control) return;
  function applyTheme(theme, persist) {
    var light = theme === 'light';
    root.dataset.theme = light ? 'light' : 'dark';
    control.checked = light;
    control.setAttribute('aria-checked', light ? 'true' : 'false');
    if (persist) {
      try { localStorage.setItem('kat-ashare-theme', light ? 'light' : 'dark'); } catch (err) {}
    }
  }
  applyTheme(root.dataset.theme, false);
  control.addEventListener('change', function() {
    applyTheme(control.checked ? 'light' : 'dark', true);
  });
})();

/* ── 0. PORTFOLIO CURVE TAB SWITCHING ───────────────────────────────────── */
(function() {
  var tabs = document.querySelectorAll('.curve-tab');
  var ranges = document.querySelectorAll('.curve-range');
  var state = { kind: 'return', range: 'all' };
  if (!tabs.length) return;
  function applyCurveState() {
    tabs.forEach(function(btn) {
      var active = btn.getAttribute('data-curve-tab') === state.kind;
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      btn.tabIndex = active ? 0 : -1;
    });
    ranges.forEach(function(btn) {
      var active = btn.getAttribute('data-curve-range') === state.range;
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      btn.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll('.curve-pane').forEach(function(pane) {
      var show = pane.getAttribute('data-curve-kind') === state.kind &&
                 pane.getAttribute('data-curve-range') === state.range;
      pane.hidden = !show;
    });
  }
  tabs.forEach(function(btn) {
    btn.addEventListener('click', function() {
      state.kind = btn.getAttribute('data-curve-tab') || 'asset';
      applyCurveState();
    });
    btn.addEventListener('keydown', function(ev) {
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();
        state.kind = btn.getAttribute('data-curve-tab') || 'asset';
        applyCurveState();
      }
    });
  });
  ranges.forEach(function(btn) {
    btn.addEventListener('click', function() {
      state.range = btn.getAttribute('data-curve-range') || 'all';
      applyCurveState();
    });
    btn.addEventListener('keydown', function(ev) {
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();
        state.range = btn.getAttribute('data-curve-range') || 'all';
        applyCurveState();
      }
    });
  });
  applyCurveState();
})();

/* ── 0b. PORTFOLIO CURVE HOVER / CROSSHAIR ──────────────────────────────── */
(function() {
  function nearest(points, px) {
    if (!points || !points.length) return null;
    var lo = 0;
    var hi = points.length - 1;
    while (lo < hi) {
      var mid = Math.floor((lo + hi) / 2);
      if (points[mid].px < px) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0 && Math.abs(points[lo - 1].px - px) <= Math.abs(points[lo].px - px)) {
      return points[lo - 1];
    }
    return points[lo];
  }

  function formatValue(mode, value) {
    var number = Number(value || 0);
    if (mode === 'asset') {
      return '¥' + Math.round(number).toLocaleString('zh-CN');
    }
    return (number >= 0 ? '+' : '') + number.toFixed(2) + '%';
  }

  document.querySelectorAll('.curve-plot').forEach(function(plot) {
    var svg = plot.querySelector('.portfolio-curve-svg');
    var tooltip = plot.querySelector('.curve-tooltip');
    if (!svg || !tooltip) return;
    var metadata = svg.querySelector('.curve-series-data');
    var data;
    try {
      data = JSON.parse((metadata && metadata.textContent) || '{}');
    } catch (err) {
      return;
    }
    if (!data.portfolio || !data.portfolio.length) return;

    var interaction = svg.querySelector('.curve-interaction-layer');
    var crossX = svg.querySelector('.curve-crosshair-x');
    var crossY = svg.querySelector('.curve-crosshair-y');
    var portfolioDot = svg.querySelector('.curve-hover-portfolio');
    var benchmarkDot = svg.querySelector('.curve-hover-benchmark');
    var timeEl = tooltip.querySelector('[data-role="time"]');
    var portfolioLabel = tooltip.querySelector('[data-role="portfolio-label"]');
    var portfolioValue = tooltip.querySelector('[data-role="portfolio-value"]');
    var benchmarkRow = tooltip.querySelector('[data-role="benchmark-row"]');
    var benchmarkValue = tooltip.querySelector('[data-role="benchmark-value"]');
    var pinned = false;
    var activeIndex = data.portfolio.length - 1;

    function setVisible(element, visible) {
      if (element) element.setAttribute('visibility', visible ? 'visible' : 'hidden');
    }

    function hideHover() {
      tooltip.hidden = true;
      setVisible(crossX, false);
      setVisible(crossY, false);
      setVisible(portfolioDot, false);
      setVisible(benchmarkDot, false);
    }

    function showPoint(point, clientX, clientY) {
      if (!point) return;
      activeIndex = Math.max(0, data.portfolio.indexOf(point));
      var benchmarkPoint = nearest(data.benchmark || [], point.px);
      crossX.setAttribute('x1', point.px);
      crossX.setAttribute('x2', point.px);
      crossY.setAttribute('y1', point.py);
      crossY.setAttribute('y2', point.py);
      portfolioDot.setAttribute('cx', point.px);
      portfolioDot.setAttribute('cy', point.py);
      setVisible(crossX, true);
      setVisible(crossY, true);
      setVisible(portfolioDot, true);

      if (benchmarkPoint) {
        benchmarkDot.setAttribute('cx', benchmarkPoint.px);
        benchmarkDot.setAttribute('cy', benchmarkPoint.py);
        setVisible(benchmarkDot, true);
        benchmarkRow.hidden = false;
        benchmarkValue.textContent = formatValue(data.mode, benchmarkPoint.value);
      } else {
        setVisible(benchmarkDot, false);
        benchmarkRow.hidden = true;
      }

      timeEl.textContent = point.label;
      portfolioLabel.textContent = data.mode === 'asset' ? '组合权益' : '组合收益';
      portfolioValue.textContent = formatValue(data.mode, point.value);
      tooltip.hidden = false;

      var plotBox = plot.getBoundingClientRect();
      var svgBox = svg.getBoundingClientRect();
      var viewBox = svg.viewBox.baseVal;
      var localX = clientX == null
        ? (svgBox.left - plotBox.left) + point.px / viewBox.width * svgBox.width
        : clientX - plotBox.left;
      var localY = clientY == null
        ? (svgBox.top - plotBox.top) + point.py / viewBox.height * svgBox.height
        : clientY - plotBox.top;
      var tipX = localX + 12;
      var tipY = Math.max(8, localY - tooltip.offsetHeight - 12);
      if (tipX + tooltip.offsetWidth > plot.clientWidth - 8) {
        tipX = Math.max(8, localX - tooltip.offsetWidth - 12);
      }
      if (tipY < 8) tipY = Math.min(plot.clientHeight - tooltip.offsetHeight - 8, localY + 12);
      tooltip.style.left = Math.max(8, tipX) + 'px';
      tooltip.style.top = Math.max(8, tipY) + 'px';
    }

    function pointFromEvent(ev) {
      var box = svg.getBoundingClientRect();
      var viewBox = svg.viewBox.baseVal;
      var px = (ev.clientX - box.left) / box.width * viewBox.width;
      return nearest(data.portfolio, px);
    }

    interaction.addEventListener('pointermove', function(ev) {
      if (!pinned) showPoint(pointFromEvent(ev), ev.clientX, ev.clientY);
    });
    interaction.addEventListener('pointerleave', function() {
      if (!pinned) hideHover();
    });
    interaction.addEventListener('click', function(ev) {
      pinned = !pinned;
      if (pinned) showPoint(pointFromEvent(ev), ev.clientX, ev.clientY);
      else hideHover();
    });
    svg.addEventListener('keydown', function(ev) {
      if (ev.key === 'Escape') {
        pinned = false;
        hideHover();
        return;
      }
      if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
      ev.preventDefault();
      activeIndex += ev.key === 'ArrowLeft' ? -1 : 1;
      activeIndex = Math.max(0, Math.min(data.portfolio.length - 1, activeIndex));
      pinned = true;
      showPoint(data.portfolio[activeIndex], null, null);
    });
    svg.addEventListener('blur', function() {
      if (!pinned) hideHover();
    });

    /*
     * Geometry deliberately uses preserveAspectRatio="none" so the plot can
     * occupy every available column pixel.  SVG text would otherwise inherit
     * different x/y scales; counter-scale each label around its own anchor.
     */
    function correctAxisTextScale() {
      var box = svg.getBoundingClientRect();
      var viewBox = svg.viewBox.baseVal;
      var sx = box.width / viewBox.width;
      var sy = box.height / viewBox.height;
      if (!isFinite(sx) || !isFinite(sy) || sx <= 0 || sy <= 0) return;
      var ratio = sy / sx;
      svg.querySelectorAll('.curve-axis-text').forEach(function(label) {
        var x = Number(label.getAttribute('data-curve-text-anchor-x'));
        var y = Number(label.getAttribute('data-curve-text-anchor-y'));
        if (!isFinite(x) || !isFinite(y)) return;
        label.setAttribute(
          'transform',
          'translate(' + x + ' ' + y + ') scale(' + ratio + ' 1) translate(' + (-x) + ' ' + (-y) + ')'
        );
      });
      if (pinned) showPoint(data.portfolio[activeIndex], null, null);
    }

    correctAxisTextScale();
    if (window.ResizeObserver) {
      new ResizeObserver(correctAxisTextScale).observe(svg);
    } else {
      window.addEventListener('resize', correctAxisTextScale);
    }
  });
})();

/* ── 1. INBOX TAB SWITCHING (4 tabs) ─────────────────────────────────────── */
(function() {
  var PER_TAB = {
    urgent:   {pane:'ib-pane-urgent',   dot:'#f06363'},
    decision: {pane:'ib-pane-decision', dot:'#e0a93b'},
    log:      {pane:'ib-pane-log',      dot:'#8a929d'},
    tasks:    {pane:'ib-pane-tasks',    dot:'#38bdf8'}
  };
  var TINTS = {
    '#f06363': 'rgba(240,99,99,.10)',
    '#e0a93b': 'rgba(224,169,59,.10)',
    '#8a929d': 'rgba(138,146,157,.10)',
    '#38bdf8': 'rgba(56,189,248,.10)'
  };
  var curTab = 'log';

  function switchTab(key) {
    if (!(key in PER_TAB)) return;
    curTab = key;
    document.querySelectorAll('.ib-tab').forEach(function(btn) {
      var k = btn.getAttribute('data-tab');
      var cfg = PER_TAB[k];
      if (!cfg) return;
      var accent = btn.style.getPropertyValue('--tab-accent') ||
        (k==='urgent' ? '#f06363' : k==='decision' ? '#e0a93b' :
         k==='tasks' ? '#38bdf8' : '#8a929d');
      var chev = btn.querySelector('.ib-chev');
      if (k === key) {
        var tint = TINTS[accent] || 'rgba(138,146,157,.10)';
        btn.style.border = '1px solid ' + accent;
        btn.style.borderLeft = '2px solid ' + accent;
        btn.style.background = tint;
        btn.setAttribute('aria-selected', 'true');
        btn.tabIndex = 0;
        if (chev) chev.style.color = accent;
      } else {
        btn.style.border = '1px solid var(--border)';
        btn.style.borderLeft = '2px solid ' + accent;
        btn.style.background = 'var(--surface-raised)';
        btn.setAttribute('aria-selected', 'false');
        btn.tabIndex = -1;
        if (chev) chev.style.color = '#3a4656';
      }
    });
    Object.keys(PER_TAB).forEach(function(k) {
      var el = document.getElementById(PER_TAB[k].pane);
      if (el) el.style.display = (k === key) ? '' : 'none';
    });
  }

  var rail = document.querySelector('.inbox-rail');
  if (rail) {
    rail.addEventListener('click', function(ev) {
      var btn = ev.target.closest('[data-tab]');
      if (btn) switchTab(btn.getAttribute('data-tab'));
    });
    rail.addEventListener('keydown', function(ev) {
      var btn = ev.target.closest('[data-tab]');
      if (btn && (ev.key === 'Enter' || ev.key === ' ')) {
        ev.preventDefault();
        switchTab(btn.getAttribute('data-tab'));
      }
    });
  }
  switchTab('log');
})();

/* ── 1b. CIO TASKS sub-tabs (计划 / 进行中 / 已完成) ────────────────────── */
(function() {
  var subtabs = document.querySelectorAll('.task-subtab');
  if (!subtabs.length) return;
  var SUB = {
    inprog:  'task-subpane-inprog',
    pending: 'task-subpane-pending',
    done:    'task-subpane-done'
  };
  function switchSub(key) {
    if (!(key in SUB)) return;
    subtabs.forEach(function(b) {
      var k = b.getAttribute('data-subtab');
      var active = (k === key);
      b.setAttribute('aria-selected', active ? 'true' : 'false');
      b.classList.toggle('task-subtab-inactive', !active);
    });
    Object.keys(SUB).forEach(function(k) {
      var el = document.getElementById(SUB[k]);
      if (el) el.style.display = (k === key) ? '' : 'none';
    });
  }
  subtabs.forEach(function(b) {
    b.addEventListener('click', function() {
      switchSub(b.getAttribute('data-subtab'));
    });
  });
})();

/* ── 2. DECISION WALL: FILTER CHIPS + PAGINATION ────────────────────────── */
(function() {
  var PER_PAGE = 6;
  var curFilter = 'all';
  var curPage = 0;

  var rows = Array.from(document.querySelectorAll('.dec-row'));
  var prevBtn = document.getElementById('dw-prev');
  var nextBtn = document.getElementById('dw-next');
  var pageNum = document.getElementById('dw-page-num');
  var chips = document.getElementById('dw-chips');

  if (!rows.length) return;

  function filteredRows() {
    if (curFilter === 'all') return rows;
    return rows.filter(function(r) {
      return r.getAttribute('data-verdict') === curFilter;
    });
  }

  function render() {
    var fr = filteredRows();
    var total = fr.length;
    var totalPages = Math.max(1, Math.ceil(total / PER_PAGE));
    // clamp page
    if (curPage >= totalPages) curPage = totalPages - 1;
    if (curPage < 0) curPage = 0;

    var start = curPage * PER_PAGE;
    var end = start + PER_PAGE;

    // Hide all, show current page of filtered rows
    rows.forEach(function(r) { r.style.display = 'none'; });
    fr.slice(start, end).forEach(function(r) { r.style.display = ''; });

    // Update page indicator
    if (pageNum) pageNum.textContent = '第 ' + (curPage + 1) + ' / ' + totalPages + ' 页';

    // Update prev/next
    var atFirst = curPage === 0;
    var atLast = curPage >= totalPages - 1;
    if (prevBtn) {
      prevBtn.disabled = atFirst;
      prevBtn.classList.toggle('dw-page-btn-disabled', atFirst);
    }
    if (nextBtn) {
      nextBtn.disabled = atLast;
      nextBtn.classList.toggle('dw-page-btn-disabled', atLast);
    }
  }

  // Filter chip clicks
  if (chips) {
    chips.addEventListener('click', function(ev) {
      var chip = ev.target.closest('[data-filter]');
      if (!chip) return;
      curFilter = chip.getAttribute('data-filter');
      curPage = 0;
      // Update chip active/inactive visual
      chips.querySelectorAll('[data-filter]').forEach(function(c) {
        c.classList.toggle('chip-active', c === chip);
        c.classList.toggle('chip-inactive', c !== chip);
      });
      render();
    });
  }

  // Pagination buttons
  if (prevBtn) prevBtn.addEventListener('click', function() {
    if (curPage > 0) { curPage--; render(); }
  });
  if (nextBtn) nextBtn.addEventListener('click', function() {
    var fr = filteredRows();
    var totalPages = Math.max(1, Math.ceil(fr.length / PER_PAGE));
    if (curPage < totalPages - 1) { curPage++; render(); }
  });

  // Initial render
  render();
})();

/* ── 3. RESEARCH ARCHIVE: FILTER CHIPS + SORT TOGGLE ────────────────────── */
/* Phase B fix 2026-06-27 (Colin item 3): default sort = 时间倒序 (rev). Sort key
   reads each row's data-ts attribute (created_at_full ISO) so newest land top. */
(function() {
  var curFilter = 'all';
  var curSort = 'rev';

  var scroll = document.getElementById('ar-scroll');
  var chips = document.getElementById('ar-chips');
  var sortBtn = document.getElementById('ar-sort-btn');

  if (!scroll) return;

  var allRows = Array.from(scroll.querySelectorAll('.archive-row'));

  function render() {
    // Filter
    var filtered = allRows.filter(function(r) {
      if (curFilter === 'all') return true;
      return r.getAttribute('data-status') === curFilter;
    });
    // Sort
    if (curSort === 'rev') {
      // Sort by data-ts (created_at_full ISO) DESC; tie-break by data-seq DESC.
      filtered = filtered.slice().sort(function(a, b) {
        var ta = a.getAttribute('data-ts') || '';
        var tb = b.getAttribute('data-ts') || '';
        if (ta !== tb) return ta < tb ? 1 : -1;
        var sa = parseInt(a.getAttribute('data-seq') || '0', 10);
        var sb = parseInt(b.getAttribute('data-seq') || '0', 10);
        return sb - sa;
      });
    } else {
      // seq mode: ascending data-seq (original numeric order)
      filtered = filtered.slice().sort(function(a, b) {
        var sa = parseInt(a.getAttribute('data-seq') || '0', 10);
        var sb = parseInt(b.getAttribute('data-seq') || '0', 10);
        return sa - sb;
      });
    }
    // Re-order in DOM (append in order; hidden rows stay out)
    allRows.forEach(function(r) { r.style.display = 'none'; });
    filtered.forEach(function(r) {
      r.style.display = '';
      scroll.appendChild(r);
    });
    allRows.forEach(function(r) {
      if (!filtered.includes(r)) {
        r.style.display = 'none';
        scroll.appendChild(r);
      }
    });
    scroll.scrollTop = 0;
  }

  if (chips) {
    chips.addEventListener('click', function(ev) {
      var chip = ev.target.closest('[data-filter]');
      if (!chip) return;
      curFilter = chip.getAttribute('data-filter');
      chips.querySelectorAll('[data-filter]').forEach(function(c) {
        c.classList.toggle('chip-active', c === chip);
        c.classList.toggle('chip-inactive', c !== chip);
      });
      render();
    });
  }

  if (sortBtn) {
    sortBtn.addEventListener('click', function() {
      curSort = (curSort === 'seq') ? 'rev' : 'seq';
      sortBtn.setAttribute('data-sort', curSort);
      sortBtn.textContent = (curSort === 'rev') ? '⌃ 时间倒序' : '⌄ 序号顺序';
      sortBtn.classList.toggle('chip-active', curSort === 'rev');
      sortBtn.classList.toggle('chip-inactive', curSort === 'seq');
      render();
    });
  }

  // Initial render to apply default sort "rev"
  render();
})();

/* ── 3b. PIPELINE: FILTER CHIPS (default "全部") ─────────────────────────── */
(function() {
  var scroll = document.getElementById('rp-scroll');
  var chips = document.getElementById('rp-chips');
  if (!scroll || !chips) return;

  var allRows = Array.from(scroll.querySelectorAll('.pipeline-row'));
  // Default chip is "all" — set on server side via chip-active/aria-selected.
  var curFilter = 'all';

  function render() {
    allRows.forEach(function(r) {
      if (curFilter === 'all') {
        r.style.display = '';
      } else {
        r.style.display = (r.getAttribute('data-status') === curFilter) ? '' : 'none';
      }
    });
    scroll.scrollTop = 0;
  }

  chips.addEventListener('click', function(ev) {
    var chip = ev.target.closest('[data-filter]');
    if (!chip) return;
    curFilter = chip.getAttribute('data-filter');
    chips.querySelectorAll('[data-filter]').forEach(function(c) {
      c.classList.toggle('chip-active', c === chip);
      c.classList.toggle('chip-inactive', c !== chip);
      c.setAttribute('aria-selected', c === chip ? 'true' : 'false');
    });
    render();
  });

  // Initial render to apply default filter "all"
  render();
})();

/* ── 4. CATALYST TIMELINE HOVER TOOLTIPS ────────────────────────────────── */
(function() {
  var wrap = document.getElementById('tl-wrap');
  if (!wrap) return;

  var svg = wrap.querySelector('svg');
  if (!svg) return;

  var clusters = wrap.querySelectorAll('.tl-cluster');

  function showTooltip(ci) {
    var tt = document.getElementById('tl-tt-' + ci);
    if (!tt) return;

    // Compute horizontal position with edge clamp
    // cx_pct is the % position along the SVG content width (0..100)
    var cxPct = parseFloat(tt.getAttribute('data-cx-pct') || '50');
    var svgRect = svg.getBoundingClientRect();
    var wrapRect = wrap.getBoundingClientRect();
    var TT_W = 252;
    // Convert cx_pct to pixel offset within SVG, then relative to wrap
    var svgLeft = svgRect.left - wrapRect.left;
    var svgContentW = svgRect.width;
    // SVG internal padding: padL=20, padR=20, total SVG viewBox W=760
    // The actual content occupies (760-40)/760 of the svgRect.width
    var padFrac = 20 / 760;
    var contentLeft = svgLeft + svgContentW * padFrac;
    var contentW = svgContentW * (720 / 760);
    var dotX = contentLeft + cxPct / 100 * contentW;  // px from wrap left

    // Tooltip left: centered on dot, clamped so it stays within wrap
    var wrapW = wrapRect.width;
    var ideal = dotX - TT_W / 2;
    var clamped = Math.max(0, Math.min(wrapW - TT_W, ideal));

    tt.style.left = clamped.toFixed(1) + 'px';
    tt.style.display = '';
  }

  function hideTooltip(ci) {
    var tt = document.getElementById('tl-tt-' + ci);
    if (tt) tt.style.display = 'none';
  }

  clusters.forEach(function(cl) {
    var ci = cl.getAttribute('data-ci');
    cl.addEventListener('mouseenter', function() { showTooltip(ci); });
    cl.addEventListener('mouseleave', function() { hideTooltip(ci); });
    // Touch fallback: toggle on tap
    cl.addEventListener('touchstart', function(ev) {
      ev.preventDefault();
      var tt = document.getElementById('tl-tt-' + ci);
      if (tt) tt.style.display = (tt.style.display === 'none' || !tt.style.display) ? '' : 'none';
    }, {passive: false});
  });
})();

}); // end DOMContentLoaded
</script>
"""

    # Minify JS: strip // comments and compress whitespace
    js_lines = []
    for ln in JS.splitlines():
        stripped = ln.strip()
        # Drop pure comment lines (// ...) and empty lines
        if stripped.startswith('//') or stripped == '':
            continue
        js_lines.append(stripped)
    js_min = '\n'.join(js_lines)

    return head + header + body + js_min + '</div></body></html>'


# ─── HTTP server ──────────────────────────────────────────────────────────────
def _dashboard_health_payload(quote_health=None, qmt_bridge=None, account_truth_policy=None):
    quotes = quote_health if quote_health is not None else quote_cache_health()
    qmt = qmt_bridge if qmt_bridge is not None else rj(
        "state/qmt_bridge/health.json", {}
    )
    quote_ok = str((quotes or {}).get("status") or "").lower() == "ok"
    qmt_status = str((qmt or {}).get("status") or "").strip().upper()
    if account_truth_policy is None and qmt_bridge is None:
        account_truth_policy = rj("state/account_truth_policy.json", {})
    policy = account_truth_policy if isinstance(account_truth_policy, dict) else {}
    internal_mode = (
        policy.get("mode") == "COLIN_CONFIRMED_INTERNAL_LEDGER"
        and policy.get("qmt_required") is False
        and policy.get("qmt_sync_enabled") is False
    )
    qmt_ok = internal_mode or not qmt or qmt_status in {
        "OK", "DISABLED_BY_ACCOUNT_TRUTH_POLICY"
    }
    evening_publication = _cached_evening_publication_health()
    return {
        "status": "ok" if quote_ok and qmt_ok else "degraded",
        "instance_pid": os.getpid(),
        "quotes": quotes,
        "qmt_bridge": qmt,
        "evening_publication": evening_publication,
    }


_EVENING_PUBLICATION_CACHE_LOCK = threading.Lock()
_EVENING_PUBLICATION_CACHE = {}


def _latest_evening_market_date(repo_root):
    closure_dir = repo_root / "state/research_closure"
    dated = sorted(
        (
            path.stem for path in closure_dir.glob("????-??-??.json")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem)
        ),
        reverse=True,
    ) if closure_dir.is_dir() else []
    return dated[0] if dated else None


def _publication_path_signature(repo_root, path):
    try:
        resolved = path.resolve()
        relative = resolved.relative_to(repo_root).as_posix()
    except (OSError, ValueError):
        return ("OUTSIDE_REPOSITORY", str(path), None, None)
    try:
        stat = resolved.stat()
        return (relative, stat.st_size, stat.st_mtime_ns)
    except OSError:
        return (relative, None, None)


def _evening_publication_input_token(market_date=None, root=None, audit_path=None):
    """Return a cheap change token for every input covered by publication receipts.

    Full SHA-256 verification can take tens of seconds for a large nightly
    manifest.  Stat signatures are only an invalidation signal; they never
    establish PASS.  A changed token therefore forces CHECKING until the full
    verifier has completed for that exact input set.
    """

    repo_root = (pathlib.Path(root) if root is not None else ROOT).resolve()
    date_text = str(
        market_date if market_date is not None
        else (_latest_evening_market_date(repo_root) or "")
    ).strip()
    research_path = (
        repo_root / "state/research_publications" /
        f"{date_text}_evening_research.json"
    )
    final_path = (
        repo_root / "state/research_publications" /
        f"{date_text}_evening_final.json"
    )
    paths = {research_path.resolve(), final_path.resolve()}
    final_payload = None
    for receipt_path in (research_path, final_path):
        try:
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            continue
        if receipt_path == final_path:
            final_payload = payload
        for item in payload.get("dependency_manifest", []):
            if not isinstance(item, dict) or not item.get("ref"):
                continue
            candidate = (repo_root / str(item["ref"])).resolve()
            try:
                candidate.relative_to(repo_root)
            except ValueError:
                continue
            paths.add(candidate)

    if isinstance(final_payload, dict):
        research_ref = final_payload.get("research_receipt_ref")
        if research_ref:
            paths.add((repo_root / str(research_ref)).resolve())
        order_bindings = final_payload.get("order_bindings")
        if isinstance(order_bindings, list) and order_bindings:
            audit = (
                pathlib.Path(audit_path).resolve() if audit_path is not None
                else repo_root / "ledger/risk_gate_audit.csv"
            )
            paths.add(audit.resolve())
            for item in order_bindings:
                if isinstance(item, dict) and item.get("order_ref"):
                    paths.add((repo_root / str(item["order_ref"])).resolve())

    signatures = tuple(sorted(
        _publication_path_signature(repo_root, path) for path in paths
    ))
    return date_text, signatures


def _publication_checking_payload(date_text):
    return {
        "status": "CHECKING",
        "market_date": date_text or None,
        "research_substance": "CHECKING",
        "final_publication": "CHECKING",
        "complete_evening_decision": False,
        "detail": "发布凭据正在后台执行完整哈希校验",
    }


def _refresh_evening_publication_health(cache_key, root, audit_path):
    """Verify only one input generation at a time for a cache key."""

    while True:
        with _EVENING_PUBLICATION_CACHE_LOCK:
            entry = _EVENING_PUBLICATION_CACHE.get(cache_key)
            if entry is None:
                return
            token = entry["token"]
            market_date = entry["market_date"]
        try:
            result = _evening_publication_health(
                market_date=market_date,
                root=root,
                audit_path=audit_path,
            )
        except Exception as exc:
            result = {
                "status": "BLOCKED",
                "market_date": market_date or None,
                "research_substance": "MISSING_OR_INVALID",
                "final_publication": "MISSING_OR_INVALID",
                "complete_evening_decision": False,
                "detail": "发布凭据后台校验异常: {}".format(exc),
            }
        with _EVENING_PUBLICATION_CACHE_LOCK:
            entry = _EVENING_PUBLICATION_CACHE.get(cache_key)
            if entry is None:
                return
            if entry.get("token") != token:
                # Inputs changed while hashing. Discard this result and verify
                # the latest generation in the same worker; never overlap two
                # full-manifest scans for one publication cache key.
                continue
            entry["result"] = result
            entry["checking"] = False
            entry["worker_running"] = False
            entry["checked_at_bj"] = _bj_now().isoformat(timespec="seconds")
            return


def _cached_evening_publication_health(market_date=None, root=None, audit_path=None):
    """Serve health immediately while full publication verification runs once."""

    repo_root = (pathlib.Path(root) if root is not None else ROOT).resolve()
    audit = (
        pathlib.Path(audit_path).resolve() if audit_path is not None
        else repo_root / "ledger/risk_gate_audit.csv"
    )
    token = _evening_publication_input_token(
        market_date=market_date,
        root=repo_root,
        audit_path=audit,
    )
    date_text = token[0]
    cache_key = (str(repo_root), str(audit), str(market_date or "LATEST"))
    launch = False
    with _EVENING_PUBLICATION_CACHE_LOCK:
        entry = _EVENING_PUBLICATION_CACHE.get(cache_key)
        if entry is not None and entry.get("token") == token:
            if entry.get("result") is not None:
                return dict(entry["result"])
            return _publication_checking_payload(date_text)
        worker_running = bool(entry and entry.get("worker_running"))
        if entry is None:
            entry = {}
            _EVENING_PUBLICATION_CACHE[cache_key] = entry
        entry.update({
            "token": token,
            "market_date": date_text or None,
            "result": None,
            "checking": True,
            "worker_running": True,
            "checked_at_bj": None,
        })
        launch = not worker_running

    if launch:
        thread = threading.Thread(
            target=_refresh_evening_publication_health,
            args=(cache_key, repo_root, audit),
            name="dashboard-evening-publication-health",
            daemon=True,
        )
        thread.start()
    return _publication_checking_payload(date_text)


def _evening_publication_health(market_date=None, root=None, audit_path=None):
    """Expose verified nightly publication state without trusting PASS text."""

    repo_root = (pathlib.Path(root) if root is not None else ROOT).resolve()
    if market_date is None:
        market_date = _latest_evening_market_date(repo_root)
    date_text = str(market_date or "").strip()
    if not date_text:
        return {
            "status": "BLOCKED",
            "market_date": None,
            "research_substance": "MISSING",
            "final_publication": "MISSING",
            "complete_evening_decision": False,
            "detail": "没有可识别的research closure日期",
        }

    research_path = repo_root / "state/research_publications" / f"{date_text}_evening_research.json"
    final_path = repo_root / "state/research_publications" / f"{date_text}_evening_final.json"
    audit = pathlib.Path(audit_path).resolve() if audit_path is not None else repo_root / "ledger/risk_gate_audit.csv"
    try:
        from validate_evening_release import verify_final_publication_receipt

        if not research_path.is_file():
            raise ValueError("研究实质凭据缺失")
        if not final_path.is_file():
            raise ValueError("最终发布凭据缺失")
        final_receipt = json.loads(final_path.read_text(encoding="utf-8"))
        canonical_research_ref = research_path.relative_to(repo_root).as_posix()
        if final_receipt.get("research_receipt_ref") != canonical_research_ref:
            raise ValueError("最终发布凭据未引用canonical研究凭据")
        final = verify_final_publication_receipt(
            final_path,
            audit_path=audit,
            root=repo_root,
        )
        research_status = "PASS"
        if final.get("market_date") != date_text:
            raise ValueError("最终发布凭据与当前研究日期不一致")
        return {
            "status": "PASS",
            "market_date": date_text,
            "run_key": final.get("run_key"),
            "research_substance": research_status,
            "final_publication": "PASS",
            "complete_evening_decision": True,
            "research_receipt_ref": canonical_research_ref,
            "final_receipt_ref": final_path.relative_to(repo_root).as_posix(),
            "order_count": final.get("order_count"),
            "claim_boundary": "仅表示结构化门禁与票面审批凭据一致，不证明投资判断正确。",
        }
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        return {
            "status": "BLOCKED",
            "market_date": date_text,
            "research_substance": locals().get("research_status", "MISSING_OR_INVALID"),
            "final_publication": "MISSING_OR_INVALID",
            "complete_evening_decision": False,
            "detail": str(exc),
        }


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        request_path = self.path.split("?", 1)[0]
        if request_path == "/favicon.ico":
            self.send_response(204); self.end_headers(); return
        if request_path == "/healthz":
            payload = json.dumps(
                _dashboard_health_payload(),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        try:
            html = render().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
        except (ConnectionError, BrokenPipeError, OSError):
            # Client disconnected mid-response (e.g., Windows WinError 10053 socket abort).
            # Socket is dead -- any further write would re-raise. Just swallow and let
            # the server stay alive to handle the next request.
            pass
        except Exception as ex:
            import traceback
            err = ("dashboard render error: " + repr(ex) + "\n" + traceback.format_exc())
            try:
                self.send_response(500); self.end_headers()
                self.wfile.write(err.encode("utf-8"))
            except (ConnectionError, BrokenPipeError, OSError):
                # Socket already dead during error response -- cannot send 500. Suppress
                # to keep server alive (this was the original WinError 10053 crash root cause).
                pass

    def log_message(self, *a):
        pass


class ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Threading server that never permits a second process to share PORT."""

    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_EXCLUSIVEADDRUSE,
                1,
            )
        super().server_bind()


class DualStackHTTPServer(ExclusiveThreadingHTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()


def serve_dashboard():
    try:
        server = DualStackHTTPServer(("::", PORT), H)
    except OSError:
        server = ExclusiveThreadingHTTPServer(("127.0.0.1", PORT), H)
    start_quote_refresher(_initial_quote_symbols(), wait_initial_seconds=8)
    return server


if __name__ == "__main__":
    print("KAT-Ashare CIO desk board -> http://localhost:{}".format(PORT))
    print("(Tencent/mootdx/Tushare background quotes + filesystem truth; Ctrl-C to stop)")
    serve_dashboard().serve_forever()
