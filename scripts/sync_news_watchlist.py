"""state/news_watchlist.json maintenance helper for KAT-Ashare.

Dynamic-derived A-share watchlist:
- LIVE shadow positions auto-included via state/positions.json
- Open / open_conditional predictions auto-included via state/calibration.json
- Unexpired approved manual orders auto-included via journal/orders/*.json
- THIS file = explicit pre-decision research watchlist with expiry

Workers build the active watchlist as a union of those sources at fire time.
CIO edits this state file, not worker specs, when a name should be monitored.

Schema:
{
  "as_of": "2026-06-27 16:30:00",
  "schema_version": 1,
  "purpose": "...",
  "watchlist": [
    {
      "symbol": "600519.SH",
      "reason": "...",
      "added_at": "2026-06-27",
      "added_by": "CIO Phase A",
      "expires_at": "2026-09-30",
      "priority": "URGENT|watch|FYI",
      "decision_ref": "..."
    },
    ...
  ]
}

Usage:
    python scripts/sync_news_watchlist.py add --symbol 600519.SH --reason "..." --expires 2026-09-30 [--priority watch] [--ref "research/notes/..."]
    python scripts/sync_news_watchlist.py remove --symbol 600519.SH [--reason "abandoned per CIO ..."]
    python scripts/sync_news_watchlist.py show [--include-derived]
    python scripts/sync_news_watchlist.py cleanup  # remove expired entries
    python scripts/sync_news_watchlist.py derive  # show full active watchlist (4 SoT union)
"""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
WATCHLIST_PATH = ROOT / "state" / "news_watchlist.json"
POSITIONS_PATH = ROOT / "state" / "positions.json"
CALIBRATION_PATH = ROOT / "state" / "calibration.json"
ORDERS_DIR = ROOT / "journal" / "orders"

DEFAULT_AS_OF = "2026-07-04 18:37:00"

ACTIVE_PREDICTION_STATUSES = frozenset({"open", "open_conditional"})
CLOSED_PREDICTION_STATUSES = frozenset(
    {
        "closed",
        "resolved",
        "skipped",
        "blocked",
        "expired",
        "cancelled",
        "canceled",
    }
)


def _empty() -> dict:
    return {
        "as_of": DEFAULT_AS_OF,
        "schema_version": 1,
        "purpose": "KAT-Ashare pre-decision watchlist; LIVE positions + open predictions auto-included.",
        "watchlist": [],
    }


def _load() -> dict:
    if not WATCHLIST_PATH.exists():
        return _empty()
    return json.loads(WATCHLIST_PATH.read_text(encoding="utf-8"))


def _save(data: dict, now_iso: str) -> None:
    data["as_of"] = now_iso
    WATCHLIST_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _find_entry(data: dict, sym: str) -> dict | None:
    sym_upper = sym.upper()
    for entry in data["watchlist"]:
        if entry["symbol"].upper() == sym_upper:
            return entry
    return None


def _prediction_active_status(prediction: dict) -> str | None:
    """Return an active status while preventing stale open fields from reopening history."""
    top_level = str(prediction.get("status") or "").strip().lower()
    resolution = prediction.get("resolution")
    nested = (
        str(resolution.get("status") or "").strip().lower()
        if isinstance(resolution, dict)
        else ""
    )
    statuses = (top_level, nested)

    if any(
        status in CLOSED_PREDICTION_STATUSES or status.startswith("closed_")
        for status in statuses
        if status
    ):
        return None
    active_statuses = ACTIVE_PREDICTION_STATUSES.intersection(statuses)
    if "open_conditional" in active_statuses:
        return "open_conditional"
    if "open" in active_statuses:
        return "open"
    return None


def _derive_active(today_iso: str | None = None) -> dict:
    """Build active watchlist as union of canonical coverage sources.
    Returns dict {symbol -> reason summary}.
    """
    today = today_iso or DEFAULT_AS_OF[:10]
    active = {}

    # Source 1: positions.json LIVE
    if POSITIONS_PATH.exists():
        pos_data = json.loads(POSITIONS_PATH.read_text(encoding="utf-8"))
        for pos in pos_data.get("positions", []):
            sym = pos.get("symbol", "")
            if sym:
                active[sym] = {
                    "source": "positions.json LIVE shadow",
                    "summary": f"{pos.get('side', '?')} {pos.get('size_pct', '?')}% size",
                }

    # Source 2: calibration.json open predictions
    if CALIBRATION_PATH.exists():
        cal_data = json.loads(CALIBRATION_PATH.read_text(encoding="utf-8"))
        for pred in cal_data.get("predictions", []):
            sym = pred.get("symbol", "")
            status = _prediction_active_status(pred)
            if sym and status:
                if sym not in active:
                    active[sym] = {
                        "source": "calibration.json " + status,
                        "summary": pred.get("decision_type", "?"),
                    }

    # Source 3: approved manual orders that have not expired.
    if ORDERS_DIR.exists():
        for order_path in sorted(ORDERS_DIR.glob("*.json")):
            try:
                order = json.loads(order_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            status = str(order.get("status", ""))
            if not status.startswith("APPROVED_FOR_MANUAL_"):
                continue
            metadata = order.get("metadata", {})
            expires = str(metadata.get("expires") or metadata.get("execution_date") or "")
            expiry_date = expires[:10] if len(expires) >= 10 else ""
            if not expiry_date or expiry_date < today:
                continue
            sym = str(order.get("symbol", "")).upper()
            if not sym:
                continue
            detail = {
                "source": f"journal/orders/{order_path.name} approved manual order",
                "summary": (
                    f"{order.get('side', '?')} {order.get('shares', '?')} "
                    f"expires={expires}"
                ),
            }
            if sym not in active:
                active[sym] = detail
            else:
                active[sym]["source"] += " + approved manual order"

    # Source 4: news_watchlist.json explicit (with expiry check)
    if WATCHLIST_PATH.exists():
        wl_data = _load()
        for entry in wl_data.get("watchlist", []):
            sym = entry.get("symbol", "")
            expires = entry.get("expires_at", "9999-12-31")
            if sym and expires >= today:
                if sym not in active:
                    active[sym] = {
                        "source": f"news_watchlist.json explicit ({entry.get('priority', 'watch')})",
                        "summary": entry.get("reason", "")[:80],
                    }
                else:
                    active[sym]["source"] += f" + explicit ({entry.get('priority', 'watch')})"
            elif sym and expires < today:
                # Expired; will be cleaned up by cleanup command
                pass

    return active


def cmd_add(args) -> int:
    data = _load()
    if _find_entry(data, args.symbol):
        print(f"ERROR: {args.symbol} already in watchlist; use 'remove' first if you want to update", file=sys.stderr)
        return 2
    entry = {
        "symbol": args.symbol.upper(),
        "reason": args.reason,
        "added_at": args.now[:10],
        "added_by": args.added_by or "CIO",
        "expires_at": args.expires,
        "priority": args.priority,
    }
    if args.ref:
        entry["decision_ref"] = args.ref
    data["watchlist"].append(entry)
    _save(data, args.now)
    print(f"ADDED {entry['symbol']} | priority={entry['priority']} | expires={entry['expires_at']}")
    return 0


def cmd_remove(args) -> int:
    data = _load()
    entry = _find_entry(data, args.symbol)
    if entry is None:
        print(f"ERROR: {args.symbol} not in watchlist", file=sys.stderr)
        return 2
    data["watchlist"] = [e for e in data["watchlist"] if e["symbol"].upper() != args.symbol.upper()]
    _save(data, args.now)
    reason = f" ({args.reason})" if args.reason else ""
    print(f"REMOVED {args.symbol.upper()}{reason}")
    return 0


def cmd_show(args) -> int:
    data = _load()
    today = args.now[:10]
    print(f"as_of={data['as_of']}  schema_v{data['schema_version']}  n_explicit={len(data['watchlist'])}")
    print()
    print("=== Explicit watchlist (this file) ===")
    by_priority = {"URGENT": [], "watch": [], "FYI": []}
    expired = []
    for e in data["watchlist"]:
        prio = e.get("priority", "watch")
        if e.get("expires_at", "9999-12-31") < today:
            expired.append(e)
        else:
            by_priority.setdefault(prio, []).append(e)
    for prio in ("URGENT", "watch", "FYI"):
        items = by_priority.get(prio, [])
        if not items:
            continue
        print(f"\n[{prio}] ({len(items)})")
        for e in items:
            print(f"  {e['symbol']:<8} expires={e['expires_at']}  {e['reason'][:90]}")
    if expired:
        print(f"\n[EXPIRED — run cleanup] ({len(expired)})")
        for e in expired:
            print(f"  {e['symbol']:<8} expired={e['expires_at']}  {e['reason'][:80]}")

    if args.include_derived:
        print()
        active = _derive_active(today)
        print(f"=== Active dynamic watchlist (4-source union, n={len(active)}) ===")
        for sym in sorted(active.keys()):
            info = active[sym]
            print(f"  {sym:<8} {info['source']}")
            print(f"           {info['summary'][:80]}")
    return 0


def cmd_derive(args) -> int:
    today = args.now[:10]
    active = _derive_active(today)
    out = {"as_of": args.now, "active_symbols": sorted(active.keys()), "detail": active}
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


def cmd_cleanup(args) -> int:
    data = _load()
    today = args.now[:10]
    before = len(data["watchlist"])
    expired = [e for e in data["watchlist"] if e.get("expires_at", "9999-12-31") < today]
    data["watchlist"] = [e for e in data["watchlist"] if e.get("expires_at", "9999-12-31") >= today]
    after = len(data["watchlist"])
    _save(data, args.now)
    print(f"CLEANUP: removed {before - after} expired entries (kept {after})")
    for e in expired:
        print(f"  DROPPED {e['symbol']} (expired {e['expires_at']}): {e['reason'][:80]}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", default=DEFAULT_AS_OF, help="ISO 8601 timestamp")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s_add = sub.add_parser("add", help="add a new watchlist entry")
    s_add.add_argument("--symbol", required=True)
    s_add.add_argument("--reason", required=True)
    s_add.add_argument("--expires", required=True, help="YYYY-MM-DD")
    s_add.add_argument("--priority", default="watch", choices=["URGENT", "watch", "FYI"])
    s_add.add_argument("--added-by", dest="added_by", default="CIO")
    s_add.add_argument("--ref", dest="ref", help="decision_ref filepath")
    s_add.set_defaults(func=cmd_add)

    s_rm = sub.add_parser("remove", help="remove a watchlist entry")
    s_rm.add_argument("--symbol", required=True)
    s_rm.add_argument("--reason", help="reason for removal (audit trail)")
    s_rm.set_defaults(func=cmd_remove)

    s_show = sub.add_parser("show", help="print explicit watchlist (+ derived if --include-derived)")
    s_show.add_argument("--include-derived", action="store_true", help="also show dynamic-derived active watchlist")
    s_show.set_defaults(func=cmd_show)

    s_der = sub.add_parser("derive", help="print active dynamic watchlist (3-source union, JSON)")
    s_der.set_defaults(func=cmd_derive)

    s_cln = sub.add_parser("cleanup", help="remove expired entries")
    s_cln.set_defaults(func=cmd_cleanup)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
