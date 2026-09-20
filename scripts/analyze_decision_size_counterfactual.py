"""Evaluate active CIO buy-ticket hit rate and a mechanical 2x-size counterfactual."""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path

from dashboard import _portfolio_curve_data


ROOT = Path(__file__).resolve().parents[1]


def parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=None)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def round_money(value: float) -> float:
    return round(value + 0.0, 2)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--qmt-snapshot", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    fills = read_csv(ROOT / "ledger" / "fills.csv")
    has_aug6_short_fill = any(
        row.get("symbol") == "511360.SH"
        and row.get("side", "").upper() == "BUY"
        and row.get("ts", "").startswith("2026-08-06")
        for row in fills
    )
    positions_state = load_json(ROOT / "state" / "positions.json")
    account_state = load_json(ROOT / "state" / "account.json")
    qmt = load_json(ROOT / args.qmt_snapshot)

    names = {
        row["symbol"]: row.get("name") or row["symbol"]
        for row in positions_state.get("positions", [])
    }
    names.update({"002602.SZ": "世纪华通", "000792.SZ": "盐湖股份"})

    events: list[dict] = []
    for row in fills:
        events.append(
            {
                "dt": parse_dt(row["ts"]),
                "symbol": row["symbol"],
                "side": row["side"].upper(),
                "shares": float(row["shares"]),
                "price": float(row["price"]),
                "order_ref": row.get("order_ref") or "",
            }
        )

    if not has_aug6_short_fill:
        events.append(
            {
                "dt": parse_dt("2026-08-06T13:08:00+08:00"),
                "symbol": "511360.SH",
                "side": "BUY",
                "shares": 500.0,
                "price": 113.764,
                "order_ref": "journal/orders/2026-08-06_511360_cash_management_add.json",
            }
        )
    events.sort(key=lambda item: item["dt"])

    qmt_marks = {
        row["stock_code"]: float(row["market_value"]) / float(row["volume"])
        for row in qmt.get("positions", [])
        if float(row.get("volume") or 0) > 0
    }

    tickets: dict[str, dict] = {}
    ticket_lots: dict[str, deque] = defaultdict(deque)
    for event in events:
        if event["side"] != "BUY":
            continue
        key = event["order_ref"]
        ticket = tickets.setdefault(
            key,
            {
                "order_ref": key,
                "symbol": event["symbol"],
                "name": names.get(event["symbol"], event["symbol"]),
                "first_fill_at": event["dt"].isoformat(),
                "shares": 0.0,
                "entry_notional_cny": 0.0,
                "realized_proceeds_cny": 0.0,
                "remaining_shares": 0.0,
                "dividend_cny": 0.0,
                "classification": (
                    "cash_management" if event["symbol"] == "511360.SH" else "directional"
                ),
            },
        )
        ticket["shares"] += event["shares"]
        ticket["entry_notional_cny"] += event["shares"] * event["price"]
        ticket["remaining_shares"] += event["shares"]
        ticket_lots[event["symbol"]].append([key, event["shares"]])

    for event in events:
        if event["side"] != "SELL" or event["symbol"] not in ticket_lots:
            continue
        qty_to_allocate = event["shares"]
        lots = ticket_lots[event["symbol"]]
        while qty_to_allocate > 1e-9 and lots:
            key, available = lots[0]
            allocated = min(available, qty_to_allocate)
            tickets[key]["realized_proceeds_cny"] += allocated * event["price"]
            tickets[key]["remaining_shares"] -= allocated
            available -= allocated
            qty_to_allocate -= allocated
            if available <= 1e-9:
                lots.popleft()
            else:
                lots[0][1] = available

    dividends = {
        "600150.SH": (parse_dt("2026-07-20T15:00:00+08:00"), 146.0),
        "000776.SZ": (parse_dt("2026-08-07T09:30:00+08:00"), 300.0),
    }
    for symbol, (_, amount) in dividends.items():
        symbol_tickets = [row for row in tickets.values() if row["symbol"] == symbol]
        total_shares = sum(row["shares"] for row in symbol_tickets)
        for row in symbol_tickets:
            row["dividend_cny"] += amount * row["shares"] / total_shares

    ticket_rows = []
    for ticket in sorted(tickets.values(), key=lambda item: item["first_fill_at"]):
        mark = qmt_marks.get(ticket["symbol"])
        if ticket["remaining_shares"] > 1e-9 and mark is None:
            raise RuntimeError(f"missing current mark for {ticket['symbol']}")
        current_value = ticket["remaining_shares"] * (mark or 0.0)
        pnl = (
            ticket["realized_proceeds_cny"]
            + current_value
            + ticket["dividend_cny"]
            - ticket["entry_notional_cny"]
        )
        ticket_rows.append(
            {
                **ticket,
                "shares": int(ticket["shares"]),
                "remaining_shares": int(round(ticket["remaining_shares"])),
                "entry_notional_cny": round_money(ticket["entry_notional_cny"]),
                "realized_proceeds_cny": round_money(ticket["realized_proceeds_cny"]),
                "current_mark": round(mark, 4) if mark is not None else None,
                "current_value_cny": round_money(current_value),
                "dividend_cny": round_money(ticket["dividend_cny"]),
                "gross_pnl_cny": round_money(pnl),
                "gross_return_pct": round(100 * pnl / ticket["entry_notional_cny"], 4),
                "outcome": "WIN" if pnl > 0 else ("LOSS" if pnl < 0 else "FLAT"),
            }
        )

    def summarize(rows: list[dict]) -> dict:
        wins = sum(row["gross_pnl_cny"] > 0 for row in rows)
        losses = sum(row["gross_pnl_cny"] < 0 for row in rows)
        flats = len(rows) - wins - losses
        notional = sum(row["entry_notional_cny"] for row in rows)
        pnl = sum(row["gross_pnl_cny"] for row in rows)
        return {
            "tickets": len(rows),
            "wins": wins,
            "losses": losses,
            "flats": flats,
            "hit_rate_pct": round(100 * wins / len(rows), 4) if rows else None,
            "entry_notional_cny": round_money(notional),
            "gross_pnl_cny": round_money(pnl),
            "gross_return_on_ticket_notional_pct": round(100 * pnl / notional, 4),
        }

    directional_rows = [row for row in ticket_rows if row["classification"] == "directional"]
    all_summary = summarize(ticket_rows)
    directional_summary = summarize(directional_rows)

    symbol_rows = defaultdict(lambda: {"notional": 0.0, "pnl": 0.0})
    for row in ticket_rows:
        aggregate = symbol_rows[row["symbol"]]
        aggregate["name"] = row["name"]
        aggregate["classification"] = row["classification"]
        aggregate["notional"] += row["entry_notional_cny"]
        aggregate["pnl"] += row["gross_pnl_cny"]
    symbol_summary_rows = []
    for symbol, row in sorted(symbol_rows.items()):
        symbol_summary_rows.append(
            {
                "symbol": symbol,
                "name": row["name"],
                "classification": row["classification"],
                "entry_notional_cny": round_money(row["notional"]),
                "gross_pnl_cny": round_money(row["pnl"]),
                "gross_return_pct": round(100 * row["pnl"] / row["notional"], 4),
                "outcome": "WIN" if row["pnl"] > 0 else ("LOSS" if row["pnl"] < 0 else "FLAT"),
            }
        )
    symbol_directional = [
        row for row in symbol_summary_rows if row["classification"] == "directional"
    ]
    symbol_all = summarize(
        [
            {
                "gross_pnl_cny": row["gross_pnl_cny"],
                "entry_notional_cny": row["entry_notional_cny"],
            }
            for row in symbol_summary_rows
        ]
    )
    symbol_directional_summary = summarize(
        [
            {
                "gross_pnl_cny": row["gross_pnl_cny"],
                "entry_notional_cny": row["entry_notional_cny"],
            }
            for row in symbol_directional
        ]
    )

    current_equity = float(qmt["asset"]["total_asset"])
    outstanding_dividend = 300.0
    current_economic_equity = current_equity + outstanding_dividend
    principal = float(account_state["principal_cny"])
    doubled_equity = current_economic_equity + all_summary["gross_pnl_cny"]
    doubled_directional_only_equity = (
        current_economic_equity + directional_summary["gross_pnl_cny"]
    )

    qmt_mark_by_symbol = qmt_marks
    mark_to_stop_risk = 0.0
    for position in positions_state.get("positions", []):
        mark = qmt_mark_by_symbol.get(position["symbol"])
        stop = position.get("stop")
        if mark is None or stop is None:
            continue
        mark_to_stop_risk += max(0.0, mark - float(stop)) * float(position["shares"])

    cash_flow_events = []
    active_symbol_codes = {row["symbol"] for row in tickets.values()}
    for event in events:
        if event["side"] == "BUY":
            cash_flow_events.append((event["dt"], -event["shares"] * event["price"], event["symbol"]))
        elif event["side"] == "SELL" and event["symbol"] in active_symbol_codes:
            cash_flow_events.append((event["dt"], event["shares"] * event["price"], event["symbol"]))
    for symbol, (dt, amount) in dividends.items():
        cash_flow_events.append((dt, amount, symbol))

    def funding_required(include_cash_management: bool) -> float:
        cumulative = 0.0
        minimum = 0.0
        for _, cash_flow, symbol in sorted(cash_flow_events, key=lambda item: item[0]):
            if not include_cash_management and symbol == "511360.SH":
                continue
            cumulative += cash_flow
            minimum = min(minimum, cumulative)
        return -minimum

    current_dt = parse_dt(qmt["queried_at_bj"])
    marks = []
    for row in read_csv(ROOT / "ledger" / "marks.csv"):
        symbol = row.get("symbol") or ""
        if symbol not in active_symbol_codes:
            continue
        try:
            mark_dt = parse_dt(row["ts"])
            if mark_dt <= current_dt:
                marks.append(
                    {
                        "dt": mark_dt,
                        "symbol": symbol,
                        "price": float(row["price"]),
                    }
                )
        except (KeyError, TypeError, ValueError):
            continue
    for symbol, price in qmt_marks.items():
        if symbol in active_symbol_codes:
            marks.append({"dt": current_dt, "symbol": symbol, "price": price})

    def incremental_sleeve_path(include_cash_management: bool) -> dict:
        allowed = {
            row["symbol"]
            for row in tickets.values()
            if include_cash_management or row["classification"] != "cash_management"
        }
        timeline = []
        for event in events:
            if event["symbol"] not in allowed:
                continue
            if event["side"] == "BUY" or (
                event["side"] == "SELL" and event["symbol"] in active_symbol_codes
            ):
                timeline.append((event["dt"], 1, event["side"], event))
        for symbol, (dt, amount) in dividends.items():
            if symbol in allowed:
                timeline.append((dt, 2, "DIVIDEND", {"symbol": symbol, "amount": amount}))
        for mark in marks:
            if mark["symbol"] in allowed:
                timeline.append((mark["dt"], 3, "MARK", mark))
        timeline.sort(key=lambda item: (item[0], item[1]))

        holdings = defaultdict(float)
        prices = {}
        cash = 0.0
        peak = 0.0
        peak_dt = timeline[0][0] if timeline else current_dt
        max_drawdown = 0.0
        max_drawdown_at = None
        max_drawdown_from = None
        last_equity = 0.0
        for dt, _, kind, item in timeline:
            symbol = item["symbol"]
            if kind == "BUY":
                cash -= item["shares"] * item["price"]
                holdings[symbol] += item["shares"]
                prices[symbol] = item["price"]
            elif kind == "SELL":
                cash += item["shares"] * item["price"]
                holdings[symbol] -= item["shares"]
                prices[symbol] = item["price"]
            elif kind == "DIVIDEND":
                cash += item["amount"]
            elif kind == "MARK":
                prices[symbol] = item["price"]
            equity = cash + sum(
                shares * prices.get(held_symbol, 0.0)
                for held_symbol, shares in holdings.items()
            )
            last_equity = equity
            if equity > peak:
                peak = equity
                peak_dt = dt
            drawdown = peak - equity
            if drawdown > max_drawdown:
                max_drawdown = drawdown
                max_drawdown_at = dt
                max_drawdown_from = peak_dt
        return {
            "ending_gross_pnl_cny": round_money(last_equity),
            "max_drawdown_cny": round_money(max_drawdown),
            "max_drawdown_pct_principal": round(100 * max_drawdown / principal, 4),
            "max_drawdown_from": max_drawdown_from.isoformat() if max_drawdown_from else None,
            "max_drawdown_at": max_drawdown_at.isoformat() if max_drawdown_at else None,
            "note": "This is the incremental duplicate sleeve path, not the total portfolio MDD.",
        }

    all_path = incremental_sleeve_path(True)
    directional_path = incremental_sleeve_path(False)

    synthetic_fill_row = {
        "ts": "2026-08-06T13:08:00+08:00",
        "symbol": "511360.SH",
        "side": "BUY",
        "shares": "500",
        "price": "113.764",
        "ccy": "CNY",
        "venue": "qmt",
        "order_ref": "journal/orders/2026-08-06_511360_cash_management_add.json",
        "notes": "synthetic row from reconciled broker fill",
    }
    actual_curve_fills = [dict(row) for row in fills]
    if not has_aug6_short_fill:
        actual_curve_fills.append(synthetic_fill_row)
    duplicate_curve_fills = [dict(row) for row in actual_curve_fills]
    for row in actual_curve_fills:
        if row["side"].upper() == "BUY" or (
            row["side"].upper() == "SELL" and row["symbol"] in active_symbol_codes
        ):
            duplicate_curve_fills.append(dict(row))
    live_quotes = {
        symbol: {"price": price, "as_of": qmt["queried_at_bj"]}
        for symbol, price in qmt_marks.items()
    }
    transfer_rows = read_csv(ROOT / "ledger" / "position_transfers.csv")
    mark_rows = read_csv(ROOT / "ledger" / "marks.csv")
    actual_curve = _portfolio_curve_data(
        account_state,
        actual_curve_fills,
        mark_rows,
        live_quotes,
        transfer_rows,
        current_economic_equity,
    )
    doubled_curve = _portfolio_curve_data(
        account_state,
        duplicate_curve_fills,
        mark_rows,
        live_quotes,
        transfer_rows,
        doubled_equity,
    )

    def curve_max_drawdown(curve: dict) -> dict:
        peak_nav = None
        peak_dt = None
        worst = 0.0
        worst_dt = None
        worst_from = None
        for point in curve.get("points", []):
            nav = 1.0 + float(point["ret_pct"]) / 100.0
            if peak_nav is None or nav > peak_nav:
                peak_nav = nav
                peak_dt = point["dt"]
            drawdown = nav / peak_nav - 1.0
            if drawdown < worst:
                worst = drawdown
                worst_dt = point["dt"]
                worst_from = peak_dt
        return {
            "max_drawdown_pct": round(100 * worst, 4),
            "max_drawdown_from": worst_from.isoformat() if worst_from else None,
            "max_drawdown_at": worst_dt.isoformat() if worst_dt else None,
            "points": len(curve.get("points", [])),
            "note": "Approximate unit-NAV path from the dashboard reconstruction; fees and intraday dividend timing are not fully modeled.",
        }

    actual_curve_risk = curve_max_drawdown(actual_curve)
    doubled_curve_risk = curve_max_drawdown(doubled_curve)

    result = {
        "schema": "kat_ashare.decision_size_counterfactual.v1",
        "as_of": qmt["queried_at_bj"],
        "basis": "gross economic PnL before fees, FIFO exits, known gross dividends included",
        "scope_exclusions": [
            "management-transfer holdings without a CIO buy ticket",
            "inherited-position exits",
            "rejected, expired, or unfilled orders",
            "financing cost, market impact, and extra slippage for the 2x scenario",
        ],
        "ticket_summary": {
            "directional": directional_summary,
            "all_including_cash_management": all_summary,
        },
        "symbol_summary": {
            "directional": symbol_directional_summary,
            "all_including_cash_management": symbol_all,
        },
        "current_account": {
            "broker_equity_cny": round_money(current_equity),
            "outstanding_gross_dividend_cny": outstanding_dividend,
            "economic_equity_cny": round_money(current_economic_equity),
            "principal_cny": principal,
            "economic_profit_cny": round_money(current_economic_equity - principal),
            "economic_return_on_principal_pct": round(
                100 * (current_economic_equity - principal) / principal, 4
            ),
            "mark_to_stop_risk_cny": round_money(mark_to_stop_risk),
            "mark_to_stop_risk_pct_equity": round(100 * mark_to_stop_risk / current_economic_equity, 4),
        },
        "mechanical_2x_counterfactual": {
            "all_ticket_incremental_gross_pnl_cny": all_summary["gross_pnl_cny"],
            "economic_equity_cny": round_money(doubled_equity),
            "economic_profit_cny": round_money(doubled_equity - principal),
            "economic_return_on_principal_pct": round(100 * (doubled_equity - principal) / principal, 4),
            "directional_only_incremental_gross_pnl_cny": directional_summary["gross_pnl_cny"],
            "directional_only_economic_equity_cny": round_money(doubled_directional_only_equity),
            "doubled_mark_to_stop_risk_cny": round_money(2 * mark_to_stop_risk),
            "doubled_mark_to_stop_risk_pct_equity": round(100 * 2 * mark_to_stop_risk / doubled_equity, 4),
            "peak_additional_funding_required_all_cny": round_money(funding_required(True)),
            "peak_additional_funding_required_directional_cny": round_money(funding_required(False)),
            "incremental_duplicate_path_all": all_path,
            "incremental_duplicate_path_directional": directional_path,
            "portfolio_curve_actual": actual_curve_risk,
            "portfolio_curve_2x": doubled_curve_risk,
        },
        "tickets": ticket_rows,
        "symbols": symbol_summary_rows,
    }

    output = ROOT / args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["ticket_summary"], ensure_ascii=False))
    print(json.dumps(result["mechanical_2x_counterfactual"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
