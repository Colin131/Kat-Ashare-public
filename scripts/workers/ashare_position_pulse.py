# -*- coding: utf-8 -*-
"""ashare_position_pulse.py — mechanical price/risk check on A-share positions.

Reports facts only. It does not decide and does not trade.
"""
import csv
import datetime as dt
import json
import math
import os
import pathlib
import sys

try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from position_aging import write_review_state
from data.ashare_router import MootdxClient, TencentClient, TushareClient, ts_code
from trading_day_gate import STATUS_OPEN, guard_worker

BENCHMARKS = ["000300.SH"]
BJ_TZ = dt.timezone(dt.timedelta(hours=8))
MAX_LIVE_QUOTE_AGE = dt.timedelta(minutes=15)


def now_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def now_iso_min() -> str:
    return dt.datetime.now().strftime("%Y-%m-%dT%H:%M")


def today() -> str:
    return dt.date.today().isoformat()


def bj_now() -> dt.datetime:
    return dt.datetime.now(BJ_TZ)


def log_line(msg: str) -> None:
    log_path = ROOT / "state" / "worker_logs" / f"ashare_position_pulse_{today()}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(f"[{now_str()}] {msg}\n")


def append_inbox(section: str, line: str) -> None:
    inbox = ROOT / "state" / "INBOX.md"
    text = inbox.read_text(encoding="utf-8")
    section = section.strip()
    if section.startswith("URGENT"):
        section = "URGENT"
    elif section.startswith("FYI"):
        section = "FYI"
    elif section.startswith("待决策"):
        section = "待决策"
    header = f"## {section}"
    if header not in text:
        with open(inbox, "a", encoding="utf-8") as f:
            f.write(f"\n{header}\n- {line}\n")
    else:
        start = text.index(header)
        next_header = text.find("\n## ", start + len(header))
        insert_at = len(text) if next_header == -1 else next_header
        snippet = text[start:insert_at]
        new_text = text[:start] + snippet.rstrip() + f"\n- {line}\n" + text[insert_at:]
        inbox.write_text(new_text, encoding="utf-8")
    if line not in inbox.read_text(encoding="utf-8"):
        log_line(f"VERIFY-FAIL: INBOX missing line {line!r}")


def append_mark(symbol: str, price: float, source: str) -> None:
    marks_path = ROOT / "ledger" / "marks.csv"
    marks_path.parent.mkdir(parents=True, exist_ok=True)
    need_header = not marks_path.exists() or marks_path.stat().st_size == 0
    with open(marks_path, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if need_header:
            w.writerow(["ts", "symbol", "price", "ccy", "source"])
        w.writerow([now_iso_min(), symbol, f"{price:.4f}", "CNY", source])


def _row_value(row: dict, *names: str):
    for name in names:
        value = row.get(name)
        if value is not None and str(value).strip() not in {"", "nan", "NaT"}:
            return value
    return None


def _finite_float(value) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_vendor_as_of(date_value, time_value) -> dt.datetime | None:
    for value in (time_value, date_value):
        if isinstance(value, dt.datetime):
            parsed = value
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=BJ_TZ)
            return parsed.astimezone(BJ_TZ)
        if hasattr(value, "to_pydatetime"):
            parsed = value.to_pydatetime()
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=BJ_TZ)
            return parsed.astimezone(BJ_TZ)

    date_text = str(date_value or "").strip()
    time_text = str(time_value or "").strip()
    candidates = [time_text, date_text]
    date_digits = "".join(ch for ch in date_text if ch.isdigit())[:8]
    time_digits = "".join(ch for ch in time_text if ch.isdigit())
    if len(date_digits) == 8 and len(time_digits) >= 4:
        candidates.insert(0, date_digits + time_digits[:6].ljust(6, "0"))

    for text in candidates:
        if not text:
            continue
        normalized = text.replace("Z", "+00:00")
        try:
            parsed = dt.datetime.fromisoformat(normalized)
        except ValueError:
            parsed = None
        if parsed is None:
            digits = "".join(ch for ch in text if ch.isdigit())
            for fmt, size in (("%Y%m%d%H%M%S", 14), ("%Y%m%d%H%M", 12)):
                if len(digits) < size:
                    continue
                try:
                    parsed = dt.datetime.strptime(digits[:size], fmt)
                    break
                except ValueError:
                    pass
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=BJ_TZ)
            return parsed.astimezone(BJ_TZ)
    return None


def _freshness_error(as_of: dt.datetime | None, now: dt.datetime) -> str | None:
    if as_of is None:
        return "missing_vendor_timestamp"
    if as_of.date() != now.date():
        return f"quote_date_mismatch:{as_of.date().isoformat()}"
    if as_of - now > dt.timedelta(minutes=5):
        return "quote_time_in_future"

    minute = now.hour * 60 + now.minute
    quote_minute = as_of.hour * 60 + as_of.minute
    live_session = (570 <= minute <= 690) or (780 <= minute <= 900)
    if live_session and now - as_of > MAX_LIVE_QUOTE_AGE:
        return f"stale_live_quote:{int((now - as_of).total_seconds())}s"
    if 690 < minute < 780 and quote_minute < 680:
        return "stale_lunch_quote"
    if minute > 900 and quote_minute < 890:
        return "stale_close_quote"
    return None


def _normalize_quote_frame(frame, provider: str, requested: set[str], now: dt.datetime) -> tuple[dict, dict]:
    quotes = {}
    rejected = {}
    if frame is None or getattr(frame, "empty", True):
        return quotes, {"*": "empty_frame"}
    for raw in frame.to_dict(orient="records"):
        row = {str(key).upper(): value for key, value in raw.items()}
        symbol = str(_row_value(row, "TS_CODE") or "").strip().upper()
        if not symbol:
            code = str(_row_value(row, "CODE") or "").strip()
            try:
                symbol = ts_code(code)
            except ValueError:
                continue
        if symbol not in requested:
            continue
        price = _finite_float(_row_value(row, "PRICE", "LAST", "CLOSE"))
        if price is None or price <= 0:
            rejected[symbol] = "invalid_price"
            continue
        as_of = _parse_vendor_as_of(
            _row_value(row, "DATE", "TRADE_DATE"),
            _row_value(row, "TIME", "SERVERTIME", "DATETIME"),
        )
        freshness_error = _freshness_error(as_of, now)
        if freshness_error:
            rejected[symbol] = freshness_error
            continue
        source = str(_row_value(row, "SOURCE") or f"{provider}_online")
        quotes[symbol] = {
            "price": price,
            "source": source,
            "as_of_bj": as_of.isoformat(timespec="seconds"),
            "provider": provider,
        }
    return quotes, rejected


def _default_quote_providers():
    tencent = TencentClient()
    mootdx = MootdxClient()
    tushare = TushareClient()

    def fetch_mootdx(symbols: list[str]):
        if not mootdx.available:
            raise RuntimeError("mootdx package is not installed")
        return mootdx.quotes(symbols)

    def fetch_tushare(symbols: list[str]):
        if not tushare.available:
            raise RuntimeError("TUSHARE_TOKEN is not available")
        return tushare.realtime_quote(symbols, src="sina")

    return (
        ("tencent", tencent.quotes),
        ("mootdx", fetch_mootdx),
        ("tushare", fetch_tushare),
    )


def fetch_quotes(symbols: list[str], providers=None, now: dt.datetime | None = None) -> tuple[dict, dict]:
    now = (now or bj_now()).astimezone(BJ_TZ)
    requested = sorted({ts_code(symbol) for symbol in symbols})
    remaining = set(requested)
    quotes = {}
    source_counts = {}
    provider_errors = {}
    provider_rejections = {}

    for provider, fetcher in (providers or _default_quote_providers()):
        if not remaining:
            break
        try:
            frame = fetcher(sorted(remaining))
            accepted, rejected = _normalize_quote_frame(frame, provider, set(remaining), now)
        except Exception as ex:
            provider_errors[provider] = f"{type(ex).__name__}: {ex}"[:500]
            continue
        if rejected:
            provider_rejections[provider] = rejected
        quotes.update(accepted)
        remaining -= set(accepted)
        source_counts[provider] = len(accepted)

    return quotes, {
        "requested_symbols": requested,
        "missing_symbols": sorted(remaining),
        "source_counts": source_counts,
        "provider_errors": provider_errors,
        "provider_rejections": provider_rejections,
        "fetched_at_bj": now.isoformat(timespec="seconds"),
    }


def fetch_price(symbol: str) -> tuple[float | None, str]:
    quotes, route = fetch_quotes([symbol])
    normalized = ts_code(symbol)
    quote = quotes.get(normalized)
    if quote:
        return quote["price"], quote["source"]
    return None, "route_exhausted:" + ",".join(route["missing_symbols"])


def check_position(p: dict, quotes: dict) -> tuple[str, str]:
    symbol = str(p.get("symbol", "?")).upper()
    side = str(p.get("side", "LONG")).upper()
    stop = p.get("stop")
    target = p.get("target")
    entry = p.get("entry_price") or p.get("ref_price") or 0

    quote = quotes.get(symbol)
    if not quote:
        return "ERR", f"{symbol}: 腾讯/mootdx/Tushare均无可接受的新鲜报价"
    price = float(quote["price"])
    source = str(quote["source"])

    append_mark(symbol, price, source)
    try:
        pnl_pct = (price - float(entry)) / float(entry) * 100 if float(entry) else 0.0
    except Exception:
        pnl_pct = 0.0
    note = f"{symbol} {side} {price:.2f} CNY (entry {entry}, {pnl_pct:+.2f}%) src={source}"

    if side == "LONG":
        try:
            if stop is not None and price <= float(stop):
                return "URGENT_STOP", f"{symbol} 触及或跌破 stop: {price:.2f} <= {float(stop):.2f} → CIO 处理"
        except Exception:
            pass
        try:
            if target is not None and price >= float(str(target).split("-")[0]):
                return "URGENT_TARGET", f"{symbol} 达到目标价: {price:.2f} >= {float(str(target).split('-')[0]):.2f} → CIO 处理"
        except Exception:
            pass
    return "OK", note


def append_benchmark_marks(quotes: dict) -> tuple[int, list[str]]:
    written = 0
    errors = []
    for symbol in BENCHMARKS:
        quote = quotes.get(symbol)
        if not quote:
            errors.append(symbol)
            log_line(f"BENCHMARK_ERR: {symbol} 腾讯/mootdx/Tushare均无可接受的新鲜报价")
            continue
        price = float(quote["price"])
        source = str(quote["source"])
        append_mark(symbol, price, source)
        log_line(f"BENCHMARK_OK: {symbol} {price:.2f} CNY src={source}")
        written += 1
    return written, errors


def write_health(payload: dict) -> None:
    path = ROOT / "state" / "worker_health" / "ashare_position_pulse.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)
    verified = json.loads(path.read_text(encoding="utf-8"))
    if verified.get("worker") != "ashare-position-pulse":
        raise RuntimeError("health read-back verification failed")


def main() -> int:
    gate = guard_worker("ashare-position-pulse", root=ROOT)
    if gate["status"] != STATUS_OPEN:
        write_health({
            "schema_version": 1,
            "worker": "ashare-position-pulse",
            "as_of_bj": gate["checked_at_bj"],
            "trade_date": gate["trade_date"],
            "status": gate["status"],
            "calendar_gate": gate,
            "positions_checked": 0,
            "marks_written": 0,
            "urgent_triggers": 0,
            "quote_errors": 0,
            "side_effects_suppressed": ["quotes", "marks", "aging", "INBOX"],
        })
        log_line(
            f"SAFE_NOOP: status={gate['status']} source={gate['calendar_source']} "
            "marks=0 inbox=0"
        )
        print(f"ashare_position_pulse safe noop: {gate['status']}")
        return 0
    log_line("=== ashare_position_pulse start ===")
    try:
        pos_data = json.loads((ROOT / "state" / "positions.json").read_text(encoding="utf-8"))
    except Exception as ex:
        log_line(f"FATAL: cannot read positions.json: {ex}")
        print("ashare_position_pulse error: positions.json unreadable")
        return 2

    positions = pos_data.get("positions", [])
    try:
        aging_state, aging_transitions = write_review_state(
            positions_path=ROOT / "state" / "positions.json",
            output_path=ROOT / "state" / "stale_position_reviews.json",
            as_of=dt.date.today(),
        )
        aging_summary = aging_state.get("summary", {})
        log_line(
            "AGING_OK: "
            f"review_due={aging_summary.get('review_due', 0)} "
            f"review_soon={aging_summary.get('review_soon', 0)} "
            f"metadata_gaps={aging_summary.get('metadata_gaps', 0)}"
        )
        if aging_transitions:
            transition_text = "；".join(
                f"{row['name']}({row['symbol']}) {row['status_label']}：{row['reason']}"
                for row in aging_transitions
            )
            append_inbox(
                "FYI",
                f"[{now_str()}] ashare_position_pulse 持仓老化触发："
                f"{transition_text}。仅要求CIO复核，不自动交易。"
                f" [LINK: state/stale_position_reviews.json]",
            )
    except Exception as ex:
        log_line(f"AGING_ERR: {type(ex).__name__}: {ex}")

    symbols = BENCHMARKS + [str(p.get("symbol", "")).upper() for p in positions if p.get("symbol")]
    quotes, route = fetch_quotes(symbols)
    log_line(
        "ROUTE: "
        f"requested={len(route['requested_symbols'])} quoted={len(quotes)} "
        f"sources={json.dumps(route['source_counts'], ensure_ascii=False, sort_keys=True)} "
        f"missing={json.dumps(route['missing_symbols'], ensure_ascii=False)} "
        f"provider_errors={json.dumps(route['provider_errors'], ensure_ascii=False, sort_keys=True)}"
    )

    benchmark_written, benchmark_errors = append_benchmark_marks(quotes)
    if not positions:
        write_health({
            "schema_version": 1,
            "worker": "ashare-position-pulse",
            "as_of_bj": route["fetched_at_bj"],
            "status": "OK" if not route["missing_symbols"] else "DEGRADED",
            "route": route,
            "positions_checked": 0,
            "marks_written": benchmark_written,
            "urgent_triggers": 0,
            "quote_errors": 0,
        })
        log_line(f"open positions: 0; benchmark_marks={benchmark_written}; no INBOX write")
        print(f"ashare_position_pulse done: 0 positions, benchmark_marks={benchmark_written}, benchmark_errors={len(benchmark_errors)}")
        return 0

    urgent = 0
    errors = 0
    error_messages = []
    for p in positions:
        status, msg = check_position(p, quotes)
        log_line(f"{status}: {msg}")
        if status in {"URGENT_STOP", "URGENT_TARGET"}:
            append_inbox(
                "URGENT (CIO 必须立即看 — 风控/触发/失效)",
                f"[{now_str()}] ashare_position_pulse: {msg} [LINK: state/worker_logs/ashare_position_pulse_{today()}.log]",
            )
            urgent += 1
        elif status == "ERR":
            errors += 1
            error_messages.append(msg)

    if error_messages:
        append_inbox(
            "FYI (worker 觉得可能要看,不紧急 — 弱信号/环境变化)",
            f"[{now_str()}] ashare_position_pulse 聚合取价缺口："
            f"{'；'.join(error_messages)}。缺失报价不写marks、不触发stop/target、不自动交易。"
            f" [LINK: state/worker_logs/ashare_position_pulse_{today()}.log]",
        )

    health_status = "OK"
    if route["missing_symbols"]:
        health_status = "ERROR" if not quotes else "DEGRADED"
    elif route["provider_errors"] or route["provider_rejections"]:
        health_status = "OK_RECOVERED"
    write_health({
        "schema_version": 1,
        "worker": "ashare-position-pulse",
        "as_of_bj": route["fetched_at_bj"],
        "status": health_status,
        "route": route,
        "positions_checked": len(positions),
        "marks_written": benchmark_written + len(positions) - errors,
        "urgent_triggers": urgent,
        "quote_errors": errors,
    })
    log_line(
        f"HEALTH: status={health_status} positions_checked={len(positions)} "
        f"quote_errors={errors} urgent={urgent}"
    )
    print(
        f"ashare_position_pulse done: {len(positions)} positions, {urgent} URGENT, "
        f"{errors} errors, benchmark_marks={benchmark_written}, benchmark_errors={len(benchmark_errors)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
