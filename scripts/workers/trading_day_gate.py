#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fail-closed A-share trading-day gate shared by scheduled workers.

Weekend closure is deterministic.  Weekday status must be proven by the
Tushare SSE trade calendar; a missing token, network error, empty response, or
ambiguous response is a safe no-op rather than permission to run.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
import tempfile
from typing import Any, Sequence


ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.data.tushare_runtime import create_pro_client  # noqa: E402


BJ = dt.timezone(dt.timedelta(hours=8))
STATUS_OPEN = "TRADING_DAY_OPEN"
STATUS_CLOSED = "NON_TRADING_DAY_NOOP"
STATUS_UNVERIFIED = "CALENDAR_UNVERIFIED_NOOP"
EXIT_OPEN = 0
EXIT_CLOSED = 10
EXIT_UNVERIFIED = 11
_WORKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")


def _parse_at_bj(value: str | None) -> dt.datetime:
    if not value:
        return dt.datetime.now(BJ)
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BJ)
    return parsed.astimezone(BJ)


def _records(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if hasattr(value, "to_dict"):
        rows = value.to_dict(orient="records")
    elif isinstance(value, list):
        rows = value
    else:
        raise RuntimeError(f"unsupported trade_cal result: {type(value).__name__}")
    return [dict(row) for row in rows if isinstance(row, dict)]


def _calendar_call(client: Any, date_text: str) -> Any:
    if hasattr(client, "trade_cal"):
        return client.trade_cal(
            exchange="SSE",
            start_date=date_text,
            end_date=date_text,
            fields="exchange,cal_date,is_open,pretrade_date",
        )
    if hasattr(client, "query"):
        return client.query(
            "trade_cal",
            exchange="SSE",
            start_date=date_text,
            end_date=date_text,
            fields="exchange,cal_date,is_open,pretrade_date",
        )
    raise RuntimeError("calendar client exposes neither trade_cal nor query")


def evaluate_trade_day(
    *,
    at_bj: dt.datetime | None = None,
    client: Any | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    checked_at = (at_bj or dt.datetime.now(BJ)).astimezone(BJ)
    trade_date = checked_at.date()
    common = {
        "schema_version": 1,
        "checked_at_bj": checked_at.isoformat(timespec="seconds"),
        "trade_date": trade_date.isoformat(),
    }
    if trade_date.weekday() >= 5:
        return {
            **common,
            "status": STATUS_CLOSED,
            "is_open": False,
            "decision": "SAFE_NOOP",
            "calendar_source": "A_SHARE_WEEKEND_RULE",
            "calendar_evidence": {"weekday": trade_date.strftime("%A")},
            "error": None,
        }

    date_text = trade_date.strftime("%Y%m%d")
    try:
        pro = client or create_pro_client(token or os.environ.get("TUSHARE_TOKEN", ""))
        rows = _records(_calendar_call(pro, date_text))
        matching = [row for row in rows if str(row.get("cal_date") or "") == date_text]
        if len(matching) != 1:
            raise RuntimeError(f"trade_cal expected one {date_text} row, received {len(matching)}")
        raw_is_open = matching[0].get("is_open")
        normalized = str(raw_is_open).strip().lower()
        if normalized in {"1", "1.0", "true"}:
            is_open = True
        elif normalized in {"0", "0.0", "false"}:
            is_open = False
        else:
            raise RuntimeError(f"trade_cal returned invalid is_open={raw_is_open!r}")
        return {
            **common,
            "status": STATUS_OPEN if is_open else STATUS_CLOSED,
            "is_open": is_open,
            "decision": "RUN" if is_open else "SAFE_NOOP",
            "calendar_source": "Tushare.trade_cal",
            "calendar_evidence": {
                "exchange": str(matching[0].get("exchange") or "SSE"),
                "cal_date": date_text,
                "is_open": int(is_open),
                "pretrade_date": matching[0].get("pretrade_date"),
            },
            "error": None,
        }
    except Exception as exc:
        return {
            **common,
            "status": STATUS_UNVERIFIED,
            "is_open": None,
            "decision": "SAFE_NOOP",
            "calendar_source": "Tushare.trade_cal",
            "calendar_evidence": None,
            "error": {"type": type(exc).__name__, "message": str(exc)[:500]},
            "missing_fields": ["verified_is_open"],
            "owner": "trading-day-gate",
            "next_fetch": {
                "at_bj": checked_at.isoformat(timespec="seconds"),
                "action": "retry Tushare.trade_cal before the next scheduled worker run",
            },
        }


def _atomic_write_json(path: pathlib.Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary = pathlib.Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        json.loads(temporary.read_text(encoding="utf-8"))
        os.replace(temporary, path)
        verified = json.loads(path.read_text(encoding="utf-8"))
        if verified.get("status") != value.get("status"):
            raise RuntimeError("calendar gate read-back verification failed")
    finally:
        if temporary.exists():
            temporary.unlink()


def guard_worker(
    worker: str,
    *,
    root: pathlib.Path = ROOT,
    at_bj: dt.datetime | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    if not _WORKER_RE.fullmatch(worker):
        raise ValueError("worker name contains unsupported characters")
    result = evaluate_trade_day(at_bj=at_bj, client=client)
    result["worker"] = worker
    result["policy"] = "WEEKEND_RULE_ELSE_TUSHARE_SSE_FAIL_CLOSED"
    path = root / "state" / "worker_health" / "trading_calendar_gate" / f"{worker}.json"
    _atomic_write_json(path, result)
    return result


def _exit_code(status: str) -> int:
    if status == STATUS_OPEN:
        return EXIT_OPEN
    if status == STATUS_CLOSED:
        return EXIT_CLOSED
    return EXIT_UNVERIFIED


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", required=True)
    parser.add_argument("--root", type=pathlib.Path, default=ROOT)
    parser.add_argument("--at-bj")
    args = parser.parse_args(argv)
    try:
        result = guard_worker(
            args.worker,
            root=args.root.resolve(),
            at_bj=_parse_at_bj(args.at_bj),
        )
    except Exception as exc:
        result = {
            "schema_version": 1,
            "worker": args.worker,
            "status": STATUS_UNVERIFIED,
            "decision": "SAFE_NOOP",
            "error": {"type": type(exc).__name__, "message": str(exc)[:500]},
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return EXIT_UNVERIFIED
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return _exit_code(result["status"])


if __name__ == "__main__":
    raise SystemExit(main())
