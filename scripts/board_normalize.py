"""board.json verdict + timestamp normalizer for KAT-Ashare.

Adds to every decision_log + agent_findings entry:
- verdict_normalized: one of ISSUED|ARMED|RISK_QUESTION|PASS|RETIRE|LIVE|EXPLORING|MIXED
- verdict_detail: 1-line summary extracted from raw verdict
- created_at_full: ISO 8601 yyyy-mm-dd hh:mm:ss
- created_at_precision: "datetime" (precise) | "date_only" (historical fallback midnight)

raw `verdict` / `status` fields untouched (audit trail).
Idempotent: re-runs replace only when normalized fields exist; date fields preserved.

Usage:
    python scripts/board_normalize.py                 # migrate state/board.json in place
    python scripts/board_normalize.py --dry-run       # print changes without writing
    python scripts/board_normalize.py --verify        # check all entries have normalized fields
"""
from __future__ import annotations
import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOARD_PATH = ROOT / "state" / "board.json"

VERDICTS = ("ISSUED", "ARMED", "RISK_QUESTION", "PASS", "RETIRE", "LIVE", "EXPLORING", "MIXED")


def _has(text: str, *needles: str) -> bool:
    return any(n in text for n in needles)


def normalize_verdict(raw: str, subject: str = "", agent: str = "") -> tuple[str, str]:
    """Return (verdict_normalized, verdict_detail).

    Order matters; check most specific first.
    """
    if not raw and not subject:
        return ("EXPLORING", "no verdict raw")

    raw = raw or ""
    raw_upper = raw.upper()
    full = f"{raw} {subject}"
    full_upper = full.upper()

    detail = _extract_detail(raw)

    # 1. RETIRE — search direction retired
    if _has(raw, "RETIRE") or _has(raw, "退役"):
        return ("RETIRE", detail or "search direction retired")

    # 2. MIXED — single finding covers multiple tickers w/ different dispositions
    mixed_markers = [
        "3 个候选", "3关1探", "KBR" + ".*" + "LGND", "MBGL/LGND",
        "NVRI/CAPR", "XRP 头号·EIGEN", "★",
    ]
    # check ticker-pair mixed
    if (("KBR" in full and "LGND" in full and ("KILL" in full_upper or "armed" in full.lower()))
            or "NVRI/CAPR" in full or "MBGL/LGND" in full
            or "XRP 头号" in full or "3 个候选" in raw or "3关1探" in raw):
        return ("MIXED", detail or "multi-ticker finding w/ split dispositions")

    # 3. LIVE — infrastructure / deliverable status
    # Match: standalone LIVE, "LIVE · ...", or LIVE + infra/risk_gate/scripts context
    if (raw_upper == "LIVE"
            or raw_upper.startswith("LIVE ")
            or raw_upper.startswith("LIVE·")
            or raw_upper.startswith("LIVE ·")
            or (_has(raw_upper, "LIVE") and ("infra" in agent.lower() or "risk_gate" in full.lower() or "scripts/" in subject))):
        return ("LIVE", detail or "infrastructure live")

    # 4. ISSUED — already executed
    if (_has(raw_upper, "ISSUED") or _has(raw, "已成交", "已发单")
            or _has(raw_upper, "ISSUE-READY")
            or "issue-ready" in raw.lower()):
        return ("ISSUED", detail or "issued / filled")

    # 5. ARMED — conditional pending catalyst
    armed_markers = ["ARMED", "条件单", "条件做多", "CONDITIONAL armed", "CONDITIONAL ARMED",
                     "→ 转", "→改", "→转 7", "→ 7/", "→ post-",
                     "NEEDS-MORE-EVIDENCE→", "ARMED REFINED",
                     "PLAYBOOK COMPLETE", "execution-ready", "待命"]
    if any(m in raw for m in armed_markers) or "CONDITIONAL" in raw_upper:
        # subtle:若 CONDITIONAL HOLD pending Colin,这是 EXPLORING(待 Colin input)
        if "HOLD" in raw_upper and ("pending" in raw.lower() or "Colin" in raw):
            return ("EXPLORING", detail or "conditional hold pending input")
        return ("ARMED", detail or "armed conditional")

    # 6. RISK_QUESTION — high-intensity risk pricing questions, not a inquiry-team veto
    block_markers = ["BLOCK", "否决", "关闭", "KILL", "BLOCKED"]
    if any(m in raw_upper for m in ["BLOCK", "KILL", "BLOCKED"]) or _has(raw, "否决", "关闭"):
        return ("RISK_QUESTION", detail or "risk-pricing question")

    # 7. PASS — deep-dive passed but not betting
    if (_has(raw_upper, "PASS") or _has(raw, "监控")
            or _has(raw_upper, "DEPRIORITIZE", "DORMANT")
            or _has(raw, "不可执行", "休眠", "放弃")):
        return ("PASS", detail or "passed / monitor only")

    # 8. EXPLORING — research in flight / reconnaissance / 模糊
    exploring_markers = ["空档期", "逆风", "深挖", "reconnaissance",
                         "验证 edge", "真硬机制", "真变体观点", "HOLD",
                         "硬机制稀缺", "outright long", "卫星化学", "EICA",
                         "odd-lot tender", "edge 匹配", "完成(写入流程)", "已完成"]
    if any(m in full for m in exploring_markers):
        return ("EXPLORING", detail or "exploring / reconnaissance")

    # Fallback - subject-based hints
    subj_lower = subject.lower()
    if "block" in subj_lower or "kill" in subj_lower:
        return ("RISK_QUESTION", detail or "risk-pricing question (subject-inferred)")
    if "armed" in subj_lower or "条件单" in subject:
        return ("ARMED", detail or "armed (subject-inferred)")

    return ("EXPLORING", detail or raw[:60])


def _extract_detail(raw: str) -> str:
    """Pull human-readable 1-line detail from raw verdict.

    Strategy: prefer parenthesized text if present, else last clause after delimiter.
    """
    if not raw:
        return ""
    # Try parenthesized
    m = re.search(r"[（(]([^（()）]+)[）)]", raw)
    if m:
        return m.group(1).strip()
    # Try after delimiter ·|→
    for sep in ("·", "→", "->"):
        if sep in raw:
            parts = [p.strip() for p in raw.split(sep) if p.strip()]
            # if first part is a known short verdict, return rest
            if parts and parts[0].upper() in ("BLOCK", "PASS", "ARMED", "ISSUED",
                                              "RETIRE", "LIVE", "KILL", "DEPRIORITIZE"):
                return " · ".join(parts[1:]).strip() if len(parts) > 1 else ""
            return raw  # keep full
    return raw.strip()


def normalize_date(raw_date: str, fallback_now: str | None = None) -> tuple[str, str]:
    """Return (created_at_full ISO 8601, precision).

    raw_date may be "2026-06-25", "06-25", "2026-06-25 18:30", or empty.
    For pure dates -> fallback to 00:00:00 + precision=date_only.
    For empty -> use fallback_now (or current ts if fallback_now is None).
    """
    if not raw_date:
        if fallback_now:
            return (fallback_now, "datetime")
        return ("2026-07-04 00:00:00", "date_only")

    raw_date = raw_date.strip()

    # Already full ISO
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?)$", raw_date)
    if m:
        date_part = m.group(1)
        time_part = m.group(2)
        if len(time_part) == 5:
            time_part = time_part + ":00"
        return (f"{date_part} {time_part}", "datetime")

    # YYYY-MM-DD
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", raw_date)
    if m:
        return (f"{raw_date} 00:00:00", "date_only")

    # MM-DD (year-less, assume 2026)
    m = re.match(r"^(\d{2})-(\d{2})$", raw_date)
    if m:
        return (f"2026-{raw_date} 00:00:00", "date_only")

    return (raw_date, "date_only")


def migrate_entry(entry: dict, default_date: str = "2026-07-04") -> dict:
    """Add verdict_normalized + verdict_detail + created_at_full + created_at_precision."""
    raw_verdict = entry.get("verdict", "")
    status = entry.get("status", "")
    subject = entry.get("subject", "") or entry.get("title", "")
    agent = entry.get("agent", "")

    # status field on newer entries (finding 35+) is the primary disposition
    primary = raw_verdict or status

    verdict_normalized, verdict_detail = normalize_verdict(primary, subject=subject, agent=agent)

    raw_date = entry.get("date", default_date)
    created_full, precision = normalize_date(raw_date)

    new_entry = dict(entry)
    new_entry["verdict_normalized"] = verdict_normalized
    new_entry["verdict_detail"] = verdict_detail
    new_entry["created_at_full"] = created_full
    new_entry["created_at_precision"] = precision
    if status and not raw_verdict:
        new_entry["raw_disposition"] = status
    elif raw_verdict:
        new_entry["raw_disposition"] = raw_verdict
    return new_entry


def migrate_board(board: dict) -> dict:
    """Migrate decision_log + agent_findings in place."""
    new_board = dict(board)

    if "decision_log" in new_board:
        new_board["decision_log"] = [migrate_entry(e) for e in new_board["decision_log"]]

    if "agent_findings" in new_board:
        new_board["agent_findings"] = [migrate_entry(e) for e in new_board["agent_findings"]]

    # also research_pipeline (uses status not verdict)
    if "research_pipeline" in new_board:
        new_board["research_pipeline"] = [migrate_entry(e) for e in new_board["research_pipeline"]]

    # armed array (used for 时间线 § + ARMED queue listing)
    if "armed" in new_board:
        new_board["armed"] = [migrate_entry(e) for e in new_board["armed"]]

    # bump as_of
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new_board["as_of"] = f"{now} BJ"
    new_board["normalized_at"] = now
    new_board["normalized_taxonomy_version"] = 1

    return new_board


def verify(board: dict) -> tuple[int, int, list[str]]:
    """Return (ok_count, missing_count, missing_ids)."""
    ok = 0
    missing = 0
    missing_ids = []
    for section in ("decision_log", "agent_findings", "research_pipeline", "armed"):
        if section not in board:
            continue
        for i, e in enumerate(board[section]):
            if not all(k in e for k in ("verdict_normalized", "verdict_detail",
                                        "created_at_full", "created_at_precision")):
                missing += 1
                eid = e.get("id", e.get("title", e.get("subject", f"{section}[{i}]")))
                missing_ids.append(f"{section} / {eid}")
            else:
                if e["verdict_normalized"] not in VERDICTS:
                    missing += 1
                    missing_ids.append(f"{section} / {e.get('id','?')} invalid_verdict={e['verdict_normalized']}")
                else:
                    ok += 1
    return (ok, missing, missing_ids)


def summary(board: dict) -> None:
    """Print verdict_normalized distribution."""
    from collections import Counter
    for section in ("decision_log", "agent_findings", "research_pipeline", "armed"):
        if section not in board:
            continue
        ctr = Counter(e.get("verdict_normalized", "(missing)") for e in board[section])
        print(f"  {section}: {dict(ctr)}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()

    board = json.loads(BOARD_PATH.read_text(encoding="utf-8"))

    if args.verify:
        ok, missing, missing_ids = verify(board)
        print(f"VERIFY: ok={ok} missing={missing}")
        for mid in missing_ids[:20]:
            print(f"  missing: {mid}")
        summary(board)
        return 0 if missing == 0 else 1

    new_board = migrate_board(board)

    if args.dry_run:
        print("DRY-RUN. Distribution:")
        summary(new_board)
        return 0

    BOARD_PATH.write_text(json.dumps(new_board, indent=2, ensure_ascii=False), encoding="utf-8")
    ok, missing, _ = verify(new_board)
    print(f"WROTE {BOARD_PATH} ({BOARD_PATH.stat().st_size} bytes)")
    print(f"VERIFY: ok={ok} missing={missing}")
    print("Distribution:")
    summary(new_board)
    return 0


if __name__ == "__main__":
    sys.exit(main())
