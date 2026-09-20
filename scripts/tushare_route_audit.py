#!/usr/bin/env python3
"""Audit Tushare DIRECT and non-Tushare proxy evidence from Clash Verge."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
from typing import Any

try:
    from scripts.configure_clash_tushare_direct import (
        DIRECT_RULES,
        audit_clash_rules,
        default_clash_root,
    )
    from scripts.data.tushare_runtime import proxy_diagnostics
except ModuleNotFoundError:
    from configure_clash_tushare_direct import (  # type: ignore
        DIRECT_RULES,
        audit_clash_rules,
        default_clash_root,
    )
    from data.tushare_runtime import proxy_diagnostics  # type: ignore


LOG_PATTERN = re.compile(
    r'^\[(?P<stamp>[^]]+)] .*?--> (?P<host>[^: ]+):\d+ '
    r'match (?P<matched>.+?) using (?P<route>.+)$'
)
TUSHARE_HOSTS = tuple(rule.split(",", 2)[1] for rule in DIRECT_RULES)


def _read_route_evidence(
    log_path: Path,
    *,
    since: datetime | None,
    non_tushare_host: str,
) -> dict[str, Any]:
    observations: list[dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = LOG_PATTERN.match(line)
        if not match:
            continue
        try:
            stamp = datetime.fromisoformat(match.group("stamp"))
        except ValueError:
            continue
        if since and stamp < since:
            continue
        host = match.group("host").lower()
        route = match.group("route").rstrip('"')
        if host not in TUSHARE_HOSTS and host != non_tushare_host.lower():
            continue
        observations.append(
            {
                "timestamp": stamp.isoformat(),
                "host": host,
                "matched_rule": match.group("matched"),
                "route_class": (
                    "DIRECT"
                    if route == "DIRECT" or route.endswith("[DIRECT]")
                    else "PROXY"
                ),
            }
        )
    latest: dict[str, dict[str, Any]] = {}
    for observation in observations:
        latest[observation["host"]] = observation
    tushare = [latest[host] for host in TUSHARE_HOSTS if host in latest]
    exact_direct = any(
        item["route_class"] == "DIRECT"
        and item["matched_rule"] == f"Domain({item['host']})"
        for item in tushare
    )
    non_tushare = latest.get(non_tushare_host.lower())
    non_tushare_proxied = bool(
        non_tushare and non_tushare["route_class"] == "PROXY"
    )
    return {
        "log": str(log_path.resolve()),
        "since": since.isoformat() if since else None,
        "latest_tushare": tushare,
        "latest_non_tushare": non_tushare,
        "exact_tushare_direct_observed": exact_direct,
        "non_tushare_proxy_observed": non_tushare_proxied,
    }


def run_audit(
    root: Path,
    *,
    log_path: Path | None,
    since: datetime | None,
    non_tushare_host: str,
    require_runtime_evidence: bool,
) -> dict[str, Any]:
    config = audit_clash_rules(root)
    runtime = None
    if log_path:
        runtime = _read_route_evidence(
            log_path,
            since=since,
            non_tushare_host=non_tushare_host,
        )
    config_ok = config["status"] == "OK"
    runtime_ok = bool(
        runtime
        and runtime["exact_tushare_direct_observed"]
        and runtime["non_tushare_proxy_observed"]
    )
    if require_runtime_evidence:
        status = "OK" if config_ok and runtime_ok else "FAILED_CLOSED"
    else:
        status = "OK" if config_ok else "FAILED_CLOSED"
    return {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "status": status,
        "process_transport": proxy_diagnostics(),
        "clash_config": config,
        "runtime_evidence": runtime,
        "runtime_evidence_required": require_runtime_evidence,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clash-root", type=Path, default=None)
    parser.add_argument("--log", type=Path, default=None)
    parser.add_argument("--since", help="local ISO timestamp")
    parser.add_argument("--non-tushare-host", default="www.google.com")
    parser.add_argument("--require-runtime-evidence", action="store_true")
    args = parser.parse_args()
    root = (args.clash_root or default_clash_root()).resolve()
    log_path = args.log
    if log_path is None and args.require_runtime_evidence:
        log_path = root / "logs" / "service" / "service_latest.log"
    since = datetime.fromisoformat(args.since) if args.since else None
    try:
        payload = run_audit(
            root,
            log_path=log_path,
            since=since,
            non_tushare_host=args.non_tushare_host,
            require_runtime_evidence=args.require_runtime_evidence,
        )
    except Exception as exc:
        payload = {
            "schema_version": 1,
            "status": "FAILED_CLOSED",
            "error_type": type(exc).__name__,
            "message": str(exc)[:1000],
        }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["status"] == "OK" else 2


if __name__ == "__main__":
    raise SystemExit(main())
