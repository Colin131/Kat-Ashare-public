#!/usr/bin/env python
"""desk.py - continuity tool for KAT-Ashare.

The filesystem is the source of truth. Do not act from conversational memory.

Subcommands:
  boot              print the session re-grounding brief
  state             dump current account + positions
  validate-lifecycle validate decision events and position lifecycle (read-only)
  recall <query>    case-insensitive regex search across docs/state/logs
  log <tag> "<txt>" append a timestamped line to journal/INDEX.md
"""
from __future__ import annotations

import datetime
import io
import json
import pathlib
import re
import subprocess
import sys

try:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
except Exception:
    pass

ROOT = pathlib.Path(__file__).resolve().parent.parent


def rd(rel: str, default: str = "") -> str:
    p = ROOT / rel
    return p.read_text(encoding="utf-8") if p.exists() else default


def rj(rel: str, default=None):
    p = ROOT / rel
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else (default or {})


def bj_now() -> datetime.datetime:
    try:
        from zoneinfo import ZoneInfo

        return datetime.datetime.now(ZoneInfo("Asia/Hong_Kong"))
    except Exception:
        return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)


def dashboard_sync_status() -> None:
    reconcile_cmd = [
        sys.executable,
        str(ROOT / "scripts" / "sync_cio_tasks.py"),
        "reconcile-positions",
    ]
    try:
        reconcile = subprocess.run(
            reconcile_cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        if reconcile.returncode != 0:
            detail = (reconcile.stderr or reconcile.stdout or "unknown error").strip()
            print(f"  FAIL: CIO task reconciliation failed: {detail[:500]}")
    except subprocess.TimeoutExpired:
        print("  FAIL: CIO task reconciliation timed out after 20s")
    except Exception as ex:
        print(f"  FAIL: CIO task reconciliation could not run: {type(ex).__name__}: {ex}")

    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "dashboard_sync_check.py"),
        "--write-health",
        "--quiet",
    ]
    try:
        cp = subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        print("  FAIL: dashboard sync check timed out after 20s")
        print("  -> Treat dashboard as untrusted until `python scripts/dashboard_sync_check.py --write-health` passes.")
        return
    except Exception as ex:
        print(f"  FAIL: dashboard sync check could not run: {type(ex).__name__}: {ex}")
        return

    out = (cp.stdout or "").strip()
    err = (cp.stderr or "").strip()
    if cp.returncode == 0:
        print(f"  PASS: {out or 'DASHBOARD_SYNC_OK'}")
        print("  health: state/dashboard_health.json")
    else:
        print(f"  FAIL: {out or 'DASHBOARD_SYNC_FAIL'}")
        if err:
            print("  stderr:", err[:500])
        print("  -> Treat dashboard as untrusted until the checker passes.")


def company_dossier_status(now: datetime.datetime) -> None:
    dossier_root = ROOT / "research" / "company_dossiers"
    index_path = dossier_root / "index.jsonl"
    current_dir = dossier_root / "current"
    validation_path = dossier_root / "parallel_validation.jsonl"
    latest_recall_path = dossier_root / "latest_recall.json"
    universe_path = ROOT / "state" / "universe" / "ashare_universe.csv"

    print("\n## 公司履历召回")
    print("  维护入口：履历到期/重开与机械事实触发（不默认构成投资机会）")
    print("  机会规则：只有Scout 0或行业Scout独立选中的证券才进入CIO漏斗")
    if not index_path.exists():
        print("  缺失：research/company_dossiers/index.jsonl")
        print("  动作：研究分流前运行 `python scripts/company_dossier.py build-index`。")
        return

    try:
        index_rows = [
            json.loads(line)
            for line in index_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        current_files = list(current_dir.glob("*.json")) if current_dir.exists() else []
        due_rows = []
        for path in current_files:
            card = json.loads(path.read_text(encoding="utf-8"))
            schedule = card.get("review_schedule") or {}
            next_review = str(schedule.get("next_review_date") or "")[:10]
            if next_review and next_review <= now.date().isoformat():
                due_rows.append((str(card.get("ts_code") or path.stem), next_review))

        validation_rows = []
        if validation_path.exists():
            validation_rows = [
                json.loads(line)
                for line in validation_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]

        latest_recall = None
        if latest_recall_path.exists():
            latest_recall = json.loads(latest_recall_path.read_text(encoding="utf-8"))

        source_paths = [
            universe_path,
            ROOT / "state" / "positions.json",
            ROOT / "state" / "news_watchlist.json",
        ]
        notes_dir = ROOT / "research" / "notes"
        if notes_dir.exists():
            source_paths.extend(notes_dir.glob("*.md"))
        source_mtimes = [path.stat().st_mtime for path in source_paths if path.exists()]
        freshness = "当前"
        if source_mtimes and index_path.stat().st_mtime < max(source_mtimes):
            freshness = "过期"

        uncovered = sum(row.get("coverage_status") == "UNCOVERED" for row in index_rows)
        print(
            f"  全市场索引={len(index_rows)}；current卡={len(current_files)}；"
            f"无履历但保留={uncovered}；新鲜度={freshness}"
        )
        print(
            f"  到期重开={len(due_rows)}；并行验证交易日="
            f"{min(len(validation_rows), 10)}/10"
        )
        if latest_recall:
            print(
                f"  最新维护集={latest_recall.get('trade_date')}；"
                f"scout={len(latest_recall.get('broad_market') or [])}；"
                f"履历到期/重开={len(latest_recall.get('dossier_reopen') or [])}；"
                f"相对Scout0新增={len(latest_recall.get('dossier_only') or [])}；"
                "默认机会增量=0；"
                f"独立漏检基准={'有' if latest_recall.get('expected_reference_provided') else '无'}"
            )
        else:
            print("  最新并集：尚未生成；不得以此替代或缩窄现有 scout 队列。")
        for symbol, review_date in sorted(due_rows)[:10]:
            print(f"  到期：{symbol} 复核日={review_date}（只触发维护复核）")
        if freshness == "过期":
            print("  动作：研究分流前重建索引；不得压制现有 scout 队列。")
    except (OSError, UnicodeError, json.JSONDecodeError) as ex:
        print(f"  无效：无法读取履历状态：{type(ex).__name__}: {ex}")
        print("  动作：运行 `python scripts/company_dossier.py validate`；现有 scout 队列保持不变。")


def multi_scout_status() -> None:
    path = ROOT / "state" / "scout_union" / "latest.json"
    print("\n## 六 SCOUT 召回")
    print("  机会规则：Scout 0基线不可删减；五个行业Scout可增加召回；履历事实层仅维护")
    if not path.exists():
        print("  尚未生成：state/scout_union/latest.json；当前仍以原Scout基线工作。")
        return
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        metrics = value.get("metrics") or {}
        fresh = int(metrics.get("fresh_specialist_count") or 0)
        print(
            f"  as_of={value.get('as_of_bj')}；slot={value.get('run_slot')}；"
            f"行业Scout={fresh}/5；degraded={value.get('degraded')}"
        )
        print(
            f"  baseline={metrics.get('baseline_candidate_count', 0)}；"
            f"增量={metrics.get('incremental_candidate_count_vs_baseline', 0)}；"
            f"最终候选={metrics.get('union_candidate_count', 0)}；"
            f"基线保留={value.get('baseline_preserved')}"
        )
        for item in value.get("specialists") or []:
            print(
                f"  {item.get('scout_id')}={item.get('status')}"
                f"({item.get('candidate_count', 0)})"
            )
    except (OSError, UnicodeError, json.JSONDecodeError) as ex:
        print(f"  无效：{type(ex).__name__}: {ex}；退回原Scout基线。")


def etf_scout_status() -> None:
    path = ROOT / "state" / "etf_scout" / "latest.json"
    print("\n## ETF SCOUT 输入")
    print("  规则：机械全量池不是机会；ETF Scout最多向CIO呈递10只证券")
    if not path.exists():
        print("  尚未生成：state/etf_scout/latest.json；CIO不得直接读取全量ETF作为候选。")
        return
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        candidates = value.get("candidates") or []
        print(
            f"  trade_date={value.get('trade_date')}；slot={value.get('run_slot')}；"
            f"status={value.get('status')}；呈递={len(candidates)}/10"
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as ex:
        print(f"  无效：ETF Scout产物不可读：{type(ex).__name__}: {ex}")


def research_phase_status() -> None:
    """Print the persisted research phase without mutating workflow state."""

    print("\n## RESEARCH PHASE GATE")
    pointer = ROOT / ".codex" / "research_phase_active.json"
    if not pointer.exists():
        print("  BLOCKED：尚无活动研究阶段；不得派正式 analyst / inquiry-team。")
        print("  动作：python scripts/research_phase.py begin ...")
        return
    try:
        from research_phase import load_active_state

        _, state = load_active_state(ROOT)
        print(
            "  run_key={}; market_date={}; revision={}; phase={}".format(
                state.get("run_key"),
                state.get("market_date"),
                state.get("input_revision"),
                state.get("current_phase"),
            )
        )
        pointer_value = json.loads(pointer.read_text(encoding="utf-8"))
        print(f"  state={pointer_value.get('state_ref')}")
        if state.get("reset_required"):
            print("  恢复契约：旧筛选、旧DD及旧消息仅作历史，不自动迁移为本轮许可。")
        if state.get("current_phase") != "FINAL_RELEASE_READY":
            print("  发布阻断：当前阶段尚未完成；compact后只恢复这里显示的未完阶段。")
    except Exception as ex:
        print(f"  BLOCKED：研究阶段状态校验失败：{type(ex).__name__}: {ex}")


def decision_lifecycle_status() -> None:
    """Show the read-only research-replay gate without making boot unavailable."""
    print("\n## DECISION EVENT LIFECYCLE")
    try:
        from validate_decision_lifecycle import validate_repository

        report = validate_repository(ROOT)
    except Exception as ex:
        print(f"  FAIL: lifecycle validator could not run: {type(ex).__name__}: {ex}")
        print("  -> Research replay is blocked; normal boot remains available for diagnosis.")
        return
    status = report.get("status", "FAIL")
    print(
        f"  {status}: events={report.get('event_count', 0)}；"
        f"quantity_conflicts={report.get('quantity_conflict_count', 0)}；"
        f"known_unidentifiable={report.get('known_unidentifiable_count', 0)}；"
        f"canonical_positions={report.get('canonical_nonzero_positions', 0)}"
    )
    for warning in report.get("warnings", []):
        if warning.get("code") == "KNOWN_UNIDENTIFIABLE":
            print(
                f"  KNOWN_UNIDENTIFIABLE: {warning.get('symbol')} "
                "position closed; exact fill price/fees remain unavailable."
            )
    for error in report.get("errors", [])[:5]:
        symbol = error.get("symbol", "-")
        print(
            f"  ERROR {error.get('code')}: symbol={symbol}; "
            f"missing_edge={error.get('missing_lifecycle_edge', '-')}; "
            f"repair={error.get('repair_action', error.get('message', ''))}"
        )
    if report.get("research_replay_allowed"):
        print("  Research replay gate: ALLOWED (warnings remain explicit).")
    else:
        print("  Research replay gate: BLOCKED; run `python scripts/desk.py validate-lifecycle`.")


def boot() -> None:
    bar = "=" * 74
    print(bar)
    print("KAT-Ashare - SESSION BOOT BRIEF")
    print("filesystem is truth; no cross-repo state; no action from chat memory")
    print(bar)

    now = bj_now()
    bj_date = now.strftime("%Y-%m-%d")
    market_state = ROOT / "state" / "market_state" / f"{bj_date}.md"
    print("\n## DAILY OPEN (A-share, BJ date)")
    if market_state.exists():
        text = market_state.read_text(encoding="utf-8")
        regime = next((l for l in text.splitlines() if l.strip().upper().startswith("REGIME:")), "REGIME: not found")
        asof = next((l for l in text.splitlines() if l.strip().upper().startswith("ASOF:")), "")
        print(f"  DONE for BJ {bj_date}: state/market_state/{bj_date}.md")
        if asof:
            print(f"  {asof.strip()}")
        print(f"  {regime.strip()}")
    else:
        print(f"  NOT DONE for BJ {bj_date}: missing state/market_state/{bj_date}.md")
        print("  Action: run A-share Daily Open before single-name work.")

    dq = ROOT / "state" / "discovery_queue.md"
    print("\n## SCOUT QUEUE")
    if dq.exists():
        qtxt = dq.read_text(encoding="utf-8")
        for key in ("QUEUE_ASOF:", "TOP:"):
            line = next((l for l in qtxt.splitlines() if l.strip().upper().startswith(key)), "")
            if line:
                print("  " + line.strip())
    else:
        print("  none yet")

    company_dossier_status(now)
    multi_scout_status()
    etf_scout_status()
    research_phase_status()

    ch = rd("CHARTER.md")
    acc = rj("state/account.json")
    ver = next((l for l in ch.splitlines() if l.startswith("**v")), "(CHARTER.md missing)")
    gross_cap = acc.get("phase1_gross_cap")
    gross_cap_label = "removed" if gross_cap is None else f"{float(gross_cap):.0%}"
    print("\n## RULES")
    print("  CHARTER", ver)
    print(
        "  Capital: equity={:,} CNY, hard floor={:,} CNY, account gross cap={}".format(
            int(acc.get("equity_cny", 0) or 0),
            int(acc.get("hard_floor_cny", 0) or 0),
            gross_cap_label,
        )
    )
    print("  CIO decides. Workers and agents provide evidence only. risk_gate is mandatory before any order.")
    print("  Execution isolation: KAT-Ashare must not read or modify legacy-desk state, scheduler tasks, or dashboard.")

    print("\n## DURABLE MEMORY")
    mem = [l for l in rd("memory/MEMORY.md", "(memory missing)").splitlines() if l.strip()]
    for line in mem[:16]:
        print("  " + line)

    print("\n## ACCOUNT")
    truth_policy = rj("state/account_truth_policy.json")
    if truth_policy.get("mode") == "COLIN_CONFIRMED_INTERNAL_LEDGER":
        ledger_meta = acc.get("internal_ledger") or {}
        print(
            "  truth=Colin确认+内部账本 qmt_required={} qmt_sync_enabled={} "
            "baseline={} ordinary_orders={}".format(
                truth_policy.get("qmt_required"),
                truth_policy.get("qmt_sync_enabled"),
                truth_policy.get("baseline_ref"),
                (ledger_meta.get("ordinary_orders") or {}).get("status", "UNKNOWN")
                if isinstance(ledger_meta.get("ordinary_orders"), dict)
                else "UNKNOWN",
            )
        )
    print(
        "  as_of={} phase={} available={} deployed={} equity={} HWM={} floor={} brake={}".format(
            acc.get("as_of"),
            acc.get("phase"),
            acc.get("available_capital"),
            acc.get("deployed"),
            acc.get("equity_cny"),
            acc.get("hwm_cny"),
            acc.get("hard_floor_cny"),
            acc.get("dd_brake"),
        )
    )
    print(f"  note: {acc.get('note', '')}")

    pos = rj("state/positions.json")
    positions = pos.get("positions", [])
    print(f"\n## OPEN A-SHARE SHADOW POSITIONS ({len(positions)})")
    if not positions:
        print(f"  none. {pos.get('note', '')}")
    for p in positions:
        print("  " + json.dumps(p, ensure_ascii=False))

    decision_lifecycle_status()

    print("\n## DESK STATE SNAPSHOT")
    for line in rd("state/STATE.md", "(none)").splitlines()[:30]:
        print("  " + line)

    print("\n## RECENT LOG INDEX")
    idx = [l for l in rd("journal/INDEX.md", "").splitlines() if l.strip().startswith("- ")]
    for line in idx[-12:]:
        print("  " + line)

    print("\n## ACTIVE WORKER SURFACE")
    print("  Python: ashare-position-pulse, ashare-market-pulse, ashare-scout-merge")
    print("  Codex: disclosure, catalyst, news, Scout 0 baseline + 5 sector Scouts")
    print("  Scheduler task path: \\KAT-Ashare\\ or non-admin prefix KAT_Ashare_codex_")
    print("  Dashboard default: http://127.0.0.1:8766/")

    print("\n## DASHBOARD SYNC")
    dashboard_sync_status()

    print("\n## INBOX")
    inbox_lines = rd("state/INBOX.md", "(INBOX missing)").splitlines()
    if inbox_lines:
        for line in inbox_lines[:30]:
            print("  " + line)
    else:
        print("  (empty)")


def state() -> None:
    print(json.dumps(rj("state/account.json"), indent=2, ensure_ascii=False))
    print(json.dumps(rj("state/positions.json"), indent=2, ensure_ascii=False))


def recall(query: str) -> None:
    pat = re.compile(query, re.I)
    exts = {".md", ".json", ".csv", ".py", ".txt", ".toml", ".ps1"}
    print(f"recall '{query}':")
    hits = 0
    for p in sorted(ROOT.rglob("*")):
        if p.suffix.lower() not in exts or not p.is_file():
            continue
        if "__pycache__" in p.parts:
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
        except Exception:
            continue
        for i, line in enumerate(lines, 1):
            if pat.search(line):
                print(f"  {p.relative_to(ROOT)}:{i}: {line.strip()[:150]}")
                hits += 1
                if hits >= 80:
                    print("  ...(truncated at 80)")
                    return
    if hits == 0:
        print("  (no matches)")


def log(tag: str, text: str) -> None:
    idx = ROOT / "journal" / "INDEX.md"
    idx.parent.mkdir(parents=True, exist_ok=True)
    ts = bj_now().strftime("%Y-%m-%d %H:%M")
    line = f"- {ts} [{tag}] {text}\n"
    with open(idx, "a", encoding="utf-8") as f:
        f.write(line)
    print("logged:", line.strip())


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] == "boot":
        boot()
    elif args[0] == "state":
        state()
    elif args[0] == "validate-lifecycle":
        from validate_decision_lifecycle import main as validate_lifecycle_main

        raise SystemExit(validate_lifecycle_main([]))
    elif args[0] == "recall" and len(args) > 1:
        recall(" ".join(args[1:]))
    elif args[0] == "log" and len(args) > 2:
        log(args[1], " ".join(args[2:]))
    else:
        print(__doc__)
