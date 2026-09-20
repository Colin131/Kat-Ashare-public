"""Build an auditable, exhaustive triage of the daily Scout union.

The script is deliberately mechanical: it never changes the union and never
produces an investment decision.  The CIO supplies the substantive symbols;
every other union row is assigned to one mutually exclusive screened bucket.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


BJ = ZoneInfo("Asia/Shanghai")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--union", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--substantive", required=True, nargs="+")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    union = json.loads(args.union.read_text(encoding="utf-8"))
    candidates = union["candidates"]
    substantive = set(args.substantive)
    union_symbols = {row["ts_code"] for row in candidates}
    missing = sorted(substantive - union_symbols)
    if missing:
        raise SystemExit(f"substantive symbols absent from union: {missing}")

    rows: list[dict[str, object]] = []
    for row in candidates:
        symbol = row["ts_code"]
        if symbol in substantive:
            bucket = "upgraded_to_substantive"
            reason = "进入单标新鲜DD；最终结论以独立DD及必要质询为准。"
        elif int(row.get("specialist_source_count") or 0) > 0:
            bucket = "specialist_screened_out"
            reason = "行业增量已覆盖，但相对证据强度、价格赔率或资本竞争次于本轮单标DD集合。"
        elif bool(row.get("baseline_candidate")):
            bucket = "baseline_no_specialist_screened_out"
            reason = "Scout 0命中已保留，但缺少行业增量确认且相对优先级未进入本轮单标DD。"
        else:
            bucket = "dossier_fact_only_screened_out"
            reason = "仅公司履历/事实增量命中，未形成足以升级单标DD的当日价格锚定催化。"

        rows.append(
            {
                "ts_code": symbol,
                "name": row.get("name"),
                "sources": row.get("sources", []),
                "source_count": row.get("source_count"),
                "specialist_source_count": row.get("specialist_source_count"),
                "baseline_candidate": row.get("baseline_candidate"),
                "triage_bucket": bucket,
                "reason": reason,
            }
        )

    counts = Counter(row["triage_bucket"] for row in rows)
    if sum(counts.values()) != len(candidates):
        raise SystemExit("triage distribution does not reconcile to union count")
    if counts["upgraded_to_substantive"] != len(substantive):
        raise SystemExit("substantive count does not reconcile")

    output = {
        "schema_version": 1,
        "generated_at_bj": datetime.now(BJ).isoformat(timespec="seconds"),
        "trade_date": union.get("trade_date"),
        "union_artifact": args.union.as_posix(),
        "union_as_of_bj": union.get("as_of_bj"),
        "union_candidate_count": len(candidates),
        "triaged_candidate_count": len(rows),
        "substantive_symbols": sorted(substantive),
        "triage_distribution": dict(sorted(counts.items())),
        "rows": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    reread = json.loads(args.output.read_text(encoding="utf-8"))
    assert reread["triaged_candidate_count"] == len(candidates)
    assert "????" not in args.output.read_text(encoding="utf-8")
    print(json.dumps(reread["triage_distribution"], ensure_ascii=False))


if __name__ == "__main__":
    main()
