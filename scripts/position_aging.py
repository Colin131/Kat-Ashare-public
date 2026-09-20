# -*- coding: utf-8 -*-
"""Mechanical aging review for live positions.

This module creates review evidence only. It never decides or trades.
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import pathlib
import re
from typing import Any


ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = ROOT / "state" / "stale_position_reviews.json"
UNDERWRITING_CADENCE_DAYS = 30
WARNING_DAYS = 7

DATE_RE = re.compile(r"(20\d{2})[-/]?(\d{2})[-/]?(\d{2})")
HORIZON_RE = re.compile(
    r"(?P<lo>\d+(?:\.\d+)?)\s*(?:-|~|—|至|到)\s*"
    r"(?P<hi>\d+(?:\.\d+)?)\s*(?P<unit>months?|个月|月|weeks?|周|days?|天)",
    re.IGNORECASE,
)
SINGLE_HORIZON_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>months?|个月|月|weeks?|周|days?|天)",
    re.IGNORECASE,
)

UNDERWRITE_FIELDS = (
    "last_underwritten_at_bj",
    "latest_management_decision_ref",
    "fresh_underwrite_ref",
    "fresh_underwriting_ref",
    "current_hold_prob_as_of",
    "stop_repriced_at_bj",
    "thesis_ref",
    "opened_at_bj",
    "opened_at",
)


def _extract_date(value: Any) -> dt.date | None:
    if value is None:
        return None
    match = DATE_RE.search(str(value))
    if not match:
        return None
    try:
        return dt.date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def _add_months(day: dt.date, months: float) -> dt.date:
    whole = int(months)
    fraction = months - whole
    month_index = day.month - 1 + whole
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    result = dt.date(year, month, min(day.day, calendar.monthrange(year, month)[1]))
    if fraction:
        result += dt.timedelta(days=round(fraction * 30.4375))
    return result


def _add_duration(day: dt.date, amount: float, unit: str) -> dt.date:
    unit = unit.lower()
    if unit in {"month", "months", "个月", "月"}:
        return _add_months(day, amount)
    if unit in {"week", "weeks", "周"}:
        return day + dt.timedelta(days=round(amount * 7))
    return day + dt.timedelta(days=round(amount))


def _parse_horizon(text: Any) -> tuple[float, float, str] | None:
    raw = str(text or "")
    match = HORIZON_RE.search(raw)
    if match:
        lo = float(match.group("lo"))
        hi = float(match.group("hi"))
        unit = match.group("unit")
        return min(lo, hi), max(lo, hi), unit
    match = SINGLE_HORIZON_RE.search(raw)
    if match:
        value = float(match.group("value"))
        return value, value, match.group("unit")
    return None


def _latest_underwrite_date(position: dict[str, Any]) -> tuple[dt.date | None, str | None]:
    dated = []
    for field in UNDERWRITE_FIELDS:
        value = position.get(field)
        parsed = _extract_date(value)
        if parsed:
            dated.append((parsed, field))
    return max(dated, default=(None, None), key=lambda item: item[0] or dt.date.min)


def _catalyst_due_date(position: dict[str, Any]) -> dt.date | None:
    for field in ("catalyst_due_date", "next_catalyst_date", "mandatory_review_date"):
        parsed = _extract_date(position.get(field))
        if parsed:
            return parsed
    return None


def _fmt_delta(days: int | None) -> str:
    if days is None:
        return "未登记"
    if days > 0:
        return f"{days}天后"
    if days == 0:
        return "今天"
    return f"逾期{abs(days)}天"


def evaluate_position(position: dict[str, Any], as_of: dt.date) -> dict[str, Any]:
    symbol = str(position.get("symbol") or "?").upper()
    name = str(position.get("name") or symbol)
    opened = _extract_date(position.get("opened_at_bj") or position.get("opened_at"))
    horizon = _parse_horizon(position.get("horizon"))
    last_underwritten, underwrite_source = _latest_underwrite_date(position)
    catalyst_due = _catalyst_due_date(position)

    row: dict[str, Any] = {
        "symbol": symbol,
        "name": name,
        "opened_date": opened.isoformat() if opened else None,
        "age_days": (as_of - opened).days if opened else None,
        "horizon_text": position.get("horizon"),
        "review_window_start_date": None,
        "horizon_midpoint_date": None,
        "hard_horizon_date": None,
        "last_underwritten_date": (
            last_underwritten.isoformat() if last_underwritten else None
        ),
        "last_underwritten_source": underwrite_source,
        "days_since_underwrite": (
            (as_of - last_underwritten).days if last_underwritten else None
        ),
        "cadence_due_date": None,
        "catalyst_due_date": catalyst_due.isoformat() if catalyst_due else None,
        "catalyst_status": "NOT_REGISTERED",
        "next_review_date": None,
        "days_to_next_review": None,
        "days_to_midpoint": None,
        "days_to_hard_horizon": None,
        "status": "METADATA_GAP",
        "status_label": "资料缺口",
        "reason": "无法解析建仓日期或持有期",
        "required_action": "补齐结构化建仓日期与持有期",
    }

    if catalyst_due:
        row["catalyst_status"] = "OVERDUE" if as_of > catalyst_due else "PENDING"

    if not opened or not horizon:
        return row

    lo, hi, unit = horizon
    review_start = _add_duration(opened, lo, unit)
    hard_horizon = _add_duration(opened, hi, unit)
    total_days = max(0, (hard_horizon - opened).days)
    midpoint = opened + dt.timedelta(days=round(total_days / 2))
    cadence_due = (
        last_underwritten + dt.timedelta(days=UNDERWRITING_CADENCE_DAYS)
        if last_underwritten
        else opened + dt.timedelta(days=UNDERWRITING_CADENCE_DAYS)
    )
    review_start_unresolved = (
        last_underwritten is None or last_underwritten < review_start
    )
    midpoint_unresolved = (
        last_underwritten is None or last_underwritten < midpoint
    )
    next_review_candidates = [cadence_due]
    if review_start_unresolved:
        next_review_candidates.append(review_start)
    if midpoint_unresolved:
        next_review_candidates.append(midpoint)
    if catalyst_due:
        next_review_candidates.append(catalyst_due)
    next_review = min(next_review_candidates)

    row.update(
        {
            "review_window_start_date": review_start.isoformat(),
            "horizon_midpoint_date": midpoint.isoformat(),
            "hard_horizon_date": hard_horizon.isoformat(),
            "cadence_due_date": cadence_due.isoformat(),
            "next_review_date": next_review.isoformat(),
            "days_to_next_review": (next_review - as_of).days,
            "days_to_midpoint": (midpoint - as_of).days,
            "days_to_hard_horizon": (hard_horizon - as_of).days,
        }
    )

    if as_of >= hard_horizon:
        row.update(
            status="HORIZON_EXPIRED",
            status_label="持有期到期",
            reason=f"已到持有期上限 {hard_horizon.isoformat()}",
            required_action="CIO必须重承保并签发续持或退出决策票",
        )
    elif catalyst_due and as_of > catalyst_due:
        row.update(
            status="CATALYST_OVERDUE",
            status_label="催化剂逾期",
            reason=f"催化剂复核日 {catalyst_due.isoformat()} 已过",
            required_action="核验催化剂结果并重写概率、目标与止损",
        )
    elif as_of >= next_review:
        reasons = []
        if review_start_unresolved and as_of >= review_start:
            reasons.append("进入持有期复核窗口")
        if midpoint_unresolved and as_of >= midpoint:
            reasons.append("越过持有期中点")
        if as_of >= cadence_due:
            reasons.append(f"距离最近重承保已满{UNDERWRITING_CADENCE_DAYS}天")
        row.update(
            status="REVIEW_DUE",
            status_label="应复核",
            reason="；".join(reasons) or "已到下一复核日",
            required_action="CIO重新评估预期收益、机会成本和退出条件",
        )
    elif (next_review - as_of).days <= WARNING_DAYS:
        row.update(
            status="REVIEW_SOON",
            status_label="即将复核",
            reason=f"距下一复核日还有{(next_review - as_of).days}天",
            required_action="准备最新财务、价格与催化剂证据",
        )
    else:
        row.update(
            status="FRESH",
            status_label="正常",
            reason=f"下一复核 {_fmt_delta((next_review - as_of).days)}",
            required_action="继续按现有止盈、止损与事实失效条件监控",
        )
    return row


def build_review_state(
    positions_data: dict[str, Any],
    as_of: dt.date,
    previous: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    rows = [
        evaluate_position(position, as_of)
        for position in positions_data.get("positions", [])
        if float(position.get("shares") or 0) != 0
    ]
    rows.sort(
        key=lambda row: (
            row.get("days_to_next_review") is None,
            row.get("days_to_next_review")
            if row.get("days_to_next_review") is not None
            else 10**9,
            row["symbol"],
        )
    )
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1

    previous_by_symbol = {
        row.get("symbol"): row.get("status")
        for row in (previous or {}).get("positions", [])
        if isinstance(row, dict)
    }
    alert_statuses = {
        "REVIEW_DUE",
        "HORIZON_EXPIRED",
        "CATALYST_OVERDUE",
        "METADATA_GAP",
    }
    transitions = [
        row
        for row in rows
        if row["status"] in alert_statuses
        and previous_by_symbol.get(row["symbol"]) != row["status"]
    ]

    state = {
        "schema_version": 1,
        "as_of": as_of.isoformat(),
        "generated_at_bj": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S BJ"),
        "policy": {
            "underwriting_cadence_days": UNDERWRITING_CADENCE_DAYS,
            "warning_days": WARNING_DAYS,
            "hard_horizon_requires_new_ticket": True,
            "automatic_sell": False,
        },
        "summary": {
            "positions": len(rows),
            "review_due": sum(
                counts.get(status, 0)
                for status in ("REVIEW_DUE", "HORIZON_EXPIRED", "CATALYST_OVERDUE")
            ),
            "review_soon": counts.get("REVIEW_SOON", 0),
            "metadata_gaps": counts.get("METADATA_GAP", 0),
            "status_counts": counts,
        },
        "positions": rows,
    }
    return state, transitions


def write_review_state(
    positions_path: pathlib.Path = ROOT / "state" / "positions.json",
    output_path: pathlib.Path = DEFAULT_OUTPUT,
    as_of: dt.date | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    positions_data = json.loads(positions_path.read_text(encoding="utf-8"))
    previous = {}
    if output_path.exists():
        try:
            previous = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous = {}
    state, transitions = build_review_state(
        positions_data,
        as_of or dt.date.today(),
        previous,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = output_path.with_suffix(output_path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(output_path)
    return state, transitions


def main() -> int:
    parser = argparse.ArgumentParser(description="生成持仓老化与强制复核状态")
    parser.add_argument("--as-of", help="评估日期 YYYY-MM-DD，默认今天")
    parser.add_argument("--positions", type=pathlib.Path)
    parser.add_argument("--output", type=pathlib.Path)
    args = parser.parse_args()

    as_of = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
    state, transitions = write_review_state(
        positions_path=args.positions or ROOT / "state" / "positions.json",
        output_path=args.output or DEFAULT_OUTPUT,
        as_of=as_of,
    )
    summary = state["summary"]
    print(
        "持仓老化检查完成："
        f"{summary['positions']}仓，"
        f"{summary['review_due']}仓应复核，"
        f"{summary['review_soon']}仓即将复核，"
        f"{summary['metadata_gaps']}仓资料缺口，"
        f"{len(transitions)}个新状态转换"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
