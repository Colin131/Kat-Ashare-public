#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Run the fixed 100-company fact-index benchmark without any model."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import pathlib
import sys
import time
from collections import Counter


ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = ROOT / "state" / "company_dossier_benchmarks" / "benchmark_100_manifest.json"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_module():
    path = ROOT / "scripts" / "company_fact_index.py"
    spec = importlib.util.spec_from_file_location("company_fact_index_benchmark", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _hashes(path: pathlib.Path) -> dict[str, str]:
    if not path.exists():
        return {}
    return {
        item.relative_to(path).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
        for item in sorted(path.rglob("*")) if item.is_file()
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="固定100家公司无模型事实索引 benchmark")
    parser.add_argument("--manifest", type=pathlib.Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--as-of", default="2026-08-11")
    parser.add_argument("--run-id", default="benchmark_100_fact_index_20260811")
    parser.add_argument("--cache-policy", choices=("refresh", "incremental", "prefer", "only"), default="refresh")
    parser.add_argument("--report-period-count", type=int, default=4)
    parser.add_argument("--event-lookback-days", type=int, default=120)
    return parser


def main() -> int:
    args = _parser().parse_args()
    module = _load_module()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    companies = manifest.get("companies")
    if not isinstance(companies, list) or len(companies) != 100:
        raise RuntimeError("benchmark manifest 必须恰好包含100家公司")
    symbols = [str(row.get("ts_code") or "").upper() for row in companies]
    if len(set(symbols)) != 100 or any(not module.TS_CODE_RE.fullmatch(value) for value in symbols):
        raise RuntimeError("benchmark manifest 必须包含100个唯一有效 TS_CODE")

    base = ROOT / "state" / "company_fact_index_benchmarks"
    output_root = base / args.run_id
    cache_dir = base / "cache_v1"
    before = _hashes(base)
    started_wall = dt.datetime.now().astimezone()
    started = time.perf_counter()
    run = module.refresh_index(
        root=ROOT,
        as_of=dt.date.fromisoformat(args.as_of),
        output_root=output_root,
        cache_dir=cache_dir,
        symbols=symbols,
        cache_policy=args.cache_policy,
        report_period_count=args.report_period_count,
        event_lookback_days=args.event_lookback_days,
    )
    elapsed = round(time.perf_counter() - started, 3)
    index_path = output_root / "index.jsonl"
    rows = module._parse_jsonl(index_path.read_text(encoding="utf-8")) if index_path.exists() else []
    if run.get("status") not in {"SUCCESS", "PARTIAL_SUCCESS"} or len(rows) != 100:
        raise RuntimeError(f"benchmark 未产出100行成功索引：status={run.get('status')} rows={len(rows)}")

    after_without_metrics = _hashes(base)
    created = sorted(set(after_without_metrics) - set(before))
    updated = sorted(key for key in set(before) & set(after_without_metrics) if before[key] != after_without_metrics[key])
    unchanged = sum(before[key] == after_without_metrics[key] for key in set(before) & set(after_without_metrics))
    groups = Counter(row.get("benchmark_group") for row in companies)
    metrics = dict(run)
    metrics.update(
        {
            "run_id": args.run_id,
            "benchmark_manifest": args.manifest.relative_to(ROOT).as_posix(),
            "manifest_sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
            "manifest_groups": dict(groups),
            "started_at_bj": started_wall.isoformat(timespec="seconds"),
            "finished_at_bj": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "benchmark_elapsed_seconds": elapsed,
            "repeated_symbols": len(symbols) - len(set(symbols)),
            "output_validation_errors": module.validate_index(output_root),
            "file_changes": {
                "created_count": len(created),
                "updated_count": len(updated),
                "unchanged_existing_count": unchanged,
                "created": created,
                "updated": updated,
            },
        }
    )
    metrics_path = output_root / "metrics.json"
    module._atomic_write(metrics_path, module._json_text(metrics), json.loads)
    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
