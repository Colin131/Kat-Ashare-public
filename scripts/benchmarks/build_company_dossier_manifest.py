#!/usr/bin/env python
from __future__ import annotations

import json
import pathlib
from collections import defaultdict, deque


ROOT = pathlib.Path(__file__).resolve().parents[2]
INDEX = ROOT / "research" / "company_dossiers" / "index.jsonl"
OUTPUT = (
    ROOT
    / "state"
    / "company_dossier_benchmarks"
    / "benchmark_100_manifest.json"
)


def load_index() -> list[dict]:
    return [
        json.loads(line)
        for line in INDEX.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def manifest_row(row: dict, group: str) -> dict:
    identity = row.get("identity") or {}
    return {
        "ts_code": row["ts_code"],
        "name": identity.get("name"),
        "sw1_name": identity.get("sw1_name"),
        "benchmark_group": group,
        "prior_coverage_status": row.get("coverage_status"),
        "research_file_count": row.get("research_file_count", 0),
        "latest_research_ref": row.get("latest_research_ref"),
        "existing_dossier_path": row.get("dossier_path"),
    }


def select_stratified(rows: list[dict], count: int) -> list[dict]:
    groups: dict[str, deque] = defaultdict(deque)
    for row in sorted(rows, key=lambda item: item["ts_code"]):
        industry = str((row.get("identity") or {}).get("sw1_name") or "UNKNOWN")
        groups[industry].append(row)

    result: list[dict] = []
    industries = sorted(groups)
    while len(result) < count:
        progressed = False
        for industry in industries:
            if groups[industry]:
                result.append(groups[industry].popleft())
                progressed = True
                if len(result) == count:
                    break
        if not progressed:
            break
    if len(result) != count:
        raise RuntimeError(f"unable to select {count} stratified companies")
    return result


def main() -> None:
    rows = load_index()
    active = sorted(
        [
            row
            for row in rows
            if row.get("coverage_status") in {"POSITION", "WATCHLIST"}
        ],
        key=lambda item: (item.get("coverage_status") != "POSITION", item["ts_code"]),
    )
    if len(active) != 17:
        raise RuntimeError(f"expected 17 active companies, found {len(active)}")

    active_symbols = {row["ts_code"] for row in active}
    researched = sorted(
        [
            row
            for row in rows
            if row.get("coverage_status") == "RESEARCHED"
            and row["ts_code"] not in active_symbols
        ],
        key=lambda item: (-int(item.get("research_file_count") or 0), item["ts_code"]),
    )[:43]

    selected_symbols = active_symbols | {row["ts_code"] for row in researched}
    low_history_pool = sorted(
        [
            row
            for row in rows
            if row.get("coverage_status") == "RESEARCHED"
            and row["ts_code"] not in selected_symbols
        ],
        key=lambda item: (int(item.get("research_file_count") or 0), item["ts_code"]),
    )
    low_history = select_stratified(low_history_pool, 40)

    companies = (
        [manifest_row(row, "ACTIVE") for row in active]
        + [manifest_row(row, "HISTORICAL_RESEARCH") for row in researched]
        + [manifest_row(row, "LOW_HISTORY_STRATIFIED") for row in low_history]
    )
    if len(companies) != 100 or len({row["ts_code"] for row in companies}) != 100:
        raise RuntimeError("benchmark manifest must contain 100 unique companies")

    payload = {
        "schema_version": 1,
        "benchmark_id": "benchmark_100_terra_high_20260811",
        "created_at_bj": "2026-08-11 13:35:16 +08:00",
        "selection_policy": {
            "active": 17,
            "historical_research_high_frequency": 43,
            "low_history_industry_stratified": 40,
        },
        "companies": companies,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    temp = OUTPUT.with_suffix(".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    json.loads(temp.read_text(encoding="utf-8"))
    temp.replace(OUTPUT)
    print(json.dumps(payload["selection_policy"], ensure_ascii=False))


if __name__ == "__main__":
    main()
