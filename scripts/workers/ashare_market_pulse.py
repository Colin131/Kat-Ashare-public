# -*- coding: utf-8 -*-
"""ashare_market_pulse.py — lightweight intraday/post-close A-share market pulse.

Writes a dated market-pulse note and a concise FYI line. It does not decide.
"""
import csv
import datetime as dt
import io
import json
import os
import pathlib
import sys
import urllib.parse
import urllib.request

from trading_day_gate import STATUS_OPEN, guard_worker

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
UA = {"User-Agent": "Mozilla/5.0 KAT-Ashare market pulse"}
SYMBOLS = {
    "SSE": {"yahoo": "000001.SS", "tencent": "sh000001", "mark_symbol": "000001.SH"},
    "SZSE": {"yahoo": "399001.SZ", "tencent": "sz399001", "mark_symbol": "399001.SZ"},
    "ChiNext": {"yahoo": "399006.SZ", "tencent": "sz399006", "mark_symbol": "399006.SZ"},
    "CSI300": {"yahoo": "000300.SS", "tencent": "sh000300", "mark_symbol": "000300.SH"},
    "STAR50": {"yahoo": "000688.SS", "tencent": "sh000688", "mark_symbol": "000688.SH"},
}


def now_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def now_iso_min() -> str:
    return dt.datetime.now().strftime("%Y-%m-%dT%H:%M")


def today() -> str:
    return dt.date.today().isoformat()


def configure_stdout() -> None:
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    except Exception:
        pass


def log_line(msg: str) -> None:
    log_path = ROOT / "state" / "worker_logs" / f"ashare_market_pulse_{today()}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(f"[{now_str()}] {msg}\n")


def _pct(close: float, prev: float) -> float:
    return (close - prev) / prev * 100 if prev else 0.0


def _to_float(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out


def _to_positive_float(value) -> float | None:
    out = _to_float(value)
    return out if out is not None and out > 0 else None


def parse_tencent_line(line: str, yahoo_symbol: str) -> dict | None:
    if '="' not in line:
        return None
    payload = line.split('="', 1)[1].rstrip('";\r\n')
    parts = payload.split("~")
    if len(parts) < 33:
        return None
    close = _to_positive_float(parts[3])
    prev = _to_positive_float(parts[4])
    change_pct = _to_float(parts[32])
    if close is None or prev is None:
        return None
    return {
        "symbol": yahoo_symbol,
        "close": close,
        "change_pct": change_pct if change_pct is not None else _pct(close, prev),
        "prev_close": prev,
        "source": "tencent_realtime",
        "quote_time": parts[30] if len(parts) > 30 else "",
    }


def quote_date(row: dict) -> dt.date | None:
    text = str(row.get("quote_time") or "").strip()
    digits = "".join(char for char in text if char.isdigit())
    if len(digits) >= 8:
        try:
            return dt.datetime.strptime(digits[:8], "%Y%m%d").date()
        except ValueError:
            return None
    return None


def retain_same_date_quotes(
    rows: dict[str, dict], trade_date: dt.date
) -> tuple[dict[str, dict], dict[str, str]]:
    accepted = {}
    rejected = {}
    for name, row in rows.items():
        actual_date = quote_date(row)
        if actual_date != trade_date:
            rejected[name] = (
                f"quote_date_mismatch:{actual_date.isoformat()}"
                if actual_date
                else "missing_quote_date"
            )
            continue
        accepted[name] = row
    return accepted, rejected


def direct_url_opener():
    """Return an opener that ignores inherited process proxies for one source."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch_tencent(
    indexes: dict[str, dict[str, str]], opener=None
) -> dict[str, dict]:
    by_code = {meta["tencent"]: (name, meta["yahoo"]) for name, meta in indexes.items()}
    url = "https://qt.gtimg.cn/q=" + ",".join(by_code)
    req = urllib.request.Request(url, headers=UA)
    source_opener = opener or direct_url_opener()
    with source_opener.open(req, timeout=8) as resp:
        text = resp.read().decode("gbk", errors="replace")
    rows = {}
    for line in text.split(";"):
        line = line.strip()
        if not line or not line.startswith("v_"):
            continue
        code = line.split("=", 1)[0].removeprefix("v_")
        item = by_code.get(code)
        if not item:
            continue
        name, yahoo_symbol = item
        parsed = parse_tencent_line(line, yahoo_symbol)
        if parsed is not None:
            rows[name] = parsed
    return rows


def parse_yahoo_payload(data: dict, symbol: str) -> dict:
    result = data["chart"]["result"][0]
    meta = result["meta"]
    regular_price = _to_positive_float(meta.get("regularMarketPrice"))
    closes = [
        _to_positive_float(v)
        for v in result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
    ]
    closes = [v for v in closes if v is not None]
    if not closes:
        raise ValueError("Yahoo payload has no valid close series")
    close = regular_price or closes[-1]
    if len(closes) >= 2:
        prev = closes[-2] if abs(closes[-1] - close) < 1e-8 else closes[-1]
    else:
        prev = _to_positive_float(meta.get("previousClose"))
    if prev is None:
        raise ValueError("Yahoo payload has no usable previous close")
    timestamp = meta.get("regularMarketTime")
    if timestamp is None:
        timestamps = result.get("timestamp") or []
        timestamp = timestamps[-1] if timestamps else None
    quote_time = ""
    if timestamp is not None:
        try:
            quote_time = dt.datetime.fromtimestamp(
                float(timestamp), tz=dt.timezone.utc
            ).astimezone(dt.timezone(dt.timedelta(hours=8))).strftime("%Y%m%d%H%M%S")
        except (TypeError, ValueError, OSError, OverflowError):
            quote_time = ""
    return {
        "symbol": symbol,
        "close": close,
        "change_pct": _pct(close, prev),
        "prev_close": prev,
        "source": "yahoo_close_series",
        "quote_time": quote_time,
    }


def fetch_yahoo(symbol: str) -> dict:
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + urllib.parse.quote(symbol)
        + "?interval=1d&range=5d"
    )
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return parse_yahoo_payload(data, symbol)


def fetch(name: str, meta: dict[str, str], tencent_rows: dict[str, dict] | None = None) -> dict:
    if tencent_rows and name in tencent_rows:
        return tencent_rows[name]
    return fetch_yahoo(meta["yahoo"])


def append_mark(symbol: str, price: float, source: str) -> None:
    marks_path = ROOT / "ledger" / "marks.csv"
    marks_path.parent.mkdir(parents=True, exist_ok=True)
    need_header = not marks_path.exists() or marks_path.stat().st_size == 0
    with open(marks_path, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if need_header:
            w.writerow(["ts", "symbol", "price", "ccy", "source"])
        w.writerow([now_iso_min(), symbol, f"{price:.4f}", "CNY", source])


def append_index_marks(rows: list[dict]) -> int:
    written = 0
    for row in rows:
        mark_symbol = row.get("mark_symbol")
        price = _to_positive_float(row.get("close"))
        if not mark_symbol or price is None:
            continue
        append_mark(mark_symbol, price, row.get("source", "ashare_market_pulse"))
        written += 1
    return written


def append_inbox(line: str) -> None:
    inbox = ROOT / "state" / "INBOX.md"
    text = inbox.read_text(encoding="utf-8")
    header = "## FYI (worker 觉得可能要看,不紧急 — 弱信号/环境变化)"
    if header not in text:
        inbox.write_text(text.rstrip() + f"\n\n{header}\n- {line}\n", encoding="utf-8")
        return
    start = text.index(header)
    next_header = text.find("\n## ", start + len(header))
    insert_at = len(text) if next_header == -1 else next_header
    snippet = text[start:insert_at]
    inbox.write_text(text[:start] + snippet.rstrip() + f"\n- {line}\n" + text[insert_at:], encoding="utf-8")


def write_health(payload: dict) -> None:
    path = ROOT / "state" / "worker_health" / "ashare_market_pulse.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)
    verified = json.loads(path.read_text(encoding="utf-8"))
    if verified.get("worker") != "ashare-market-pulse":
        raise RuntimeError("health read-back verification failed")


def main() -> int:
    configure_stdout()
    gate = guard_worker("ashare-market-pulse", root=ROOT)
    if gate["status"] != STATUS_OPEN:
        write_health({
            "schema_version": 1,
            "worker": "ashare-market-pulse",
            "as_of_bj": gate["checked_at_bj"],
            "trade_date": gate["trade_date"],
            "status": gate["status"],
            "calendar_gate": gate,
            "requested_indices": 0,
            "rows_received": 0,
            "marks_written": 0,
            "side_effects_suppressed": ["quotes", "market_pulse", "marks", "INBOX"],
        })
        log_line(
            f"SAFE_NOOP: status={gate['status']} source={gate['calendar_source']} "
            "marks=0 inbox=0"
        )
        print(f"ashare_market_pulse safe noop: {gate['status']}")
        return 0
    log_line("=== ashare_market_pulse start ===")
    rows = []
    errors = []
    trade_date = dt.date.fromisoformat(gate["trade_date"])
    try:
        raw_tencent_rows = fetch_tencent(SYMBOLS)
        tencent_rows, rejected_tencent = retain_same_date_quotes(
            raw_tencent_rows, trade_date
        )
        for name, reason in rejected_tencent.items():
            errors.append(f"{name}:{reason}")
            log_line(f"{name} Tencent quote rejected: {reason}")
        log_line(
            f"tencent fetch ok: accepted={len(tencent_rows)} "
            f"rejected={len(rejected_tencent)}"
        )
    except Exception as ex:
        tencent_rows = {}
        log_line(f"tencent fetch failed: {ex!r}")

    for name, meta in SYMBOLS.items():
        try:
            row = fetch(name, meta, tencent_rows)
            actual_quote_date = quote_date(row)
            if actual_quote_date != trade_date:
                reason = (
                    f"quote_date_mismatch:{actual_quote_date.isoformat()}"
                    if actual_quote_date
                    else "missing_quote_date"
                )
                raise ValueError(reason)
            row["name"] = name
            row["mark_symbol"] = meta.get("mark_symbol", "")
            rows.append(row)
            log_line(f"{name} {row['close']:.2f} {row['change_pct']:+.2f}% source={row.get('source', 'unknown')}")
        except Exception as ex:
            errors.append(f"{name}:{type(ex).__name__}")
            log_line(f"{name} fetch failed: {ex!r}")

    pulse_dir = ROOT / "state" / "market_pulse"
    pulse_dir.mkdir(parents=True, exist_ok=True)
    out = pulse_dir / f"{today()}.md"
    lines = [
        f"# A 股市场脉冲 {today()}",
        "",
        f"ASOF: {now_str()} BJ",
        "",
        "| 指数 | Close | Chg | Source | Quote Time |",
        "|---|---:|---:|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['name']} ({r['symbol']}) | {r['close']:.2f} | "
            f"{r['change_pct']:+.2f}% | {r.get('source', 'unknown')} | "
            f"{r.get('quote_time', '') or '-'} |"
        )
    if errors:
        lines += ["", "Errors: " + "; ".join(errors)]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    marks_written = append_index_marks(rows)
    log_line(f"index marks appended: {marks_written}")
    missing_indices = [name for name in SYMBOLS if name not in {row["name"] for row in rows}]
    source_counts = {}
    for row in rows:
        source = str(row.get("source", "unknown"))
        source_counts[source] = source_counts.get(source, 0) + 1
    health_status = "OK"
    if missing_indices:
        health_status = "ERROR" if not rows else "DEGRADED"
    elif errors:
        health_status = "OK_RECOVERED"
    quote_times = {
        row["name"]: str(row.get("quote_time", ""))
        for row in rows
        if row.get("quote_time")
    }
    write_health({
        "schema_version": 1,
        "worker": "ashare-market-pulse",
        "as_of_bj": f"{now_str()} BJ",
        "trade_date": today(),
        "status": health_status,
        "requested_indices": len(SYMBOLS),
        "rows_received": len(rows),
        "missing_indices": missing_indices,
        "source_counts": source_counts,
        "quote_times": quote_times,
        "errors": errors,
        "marks_written": marks_written,
        "pulse_path": str(out.relative_to(ROOT)).replace("\\", "/"),
    })
    log_line(
        f"HEALTH: status={health_status} rows={len(rows)}/{len(SYMBOLS)} "
        f"missing={','.join(missing_indices) or '-'}"
    )
    if not rows and errors:
        append_inbox(f"[{now_str()}] ashare_market_pulse: 指数取数失败 {', '.join(errors)} [LINK: state/worker_logs/ashare_market_pulse_{today()}.log]")
    print(f"ashare_market_pulse done: rows={len(rows)} errors={len(errors)} marks={marks_written}")
    if not rows:
        return 2
    return 0 if not missing_indices else 1


if __name__ == "__main__":
    raise SystemExit(main())
