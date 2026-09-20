#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Validate the per-announcement audit contract for the late disclosure worker."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
from typing import Any, Sequence


BJ = dt.timezone(dt.timedelta(hours=8))
TS_CODE_RE = re.compile(r"^\d{6}\.(?:SH|SZ|BJ)$")
RUN_SLOT = "LATE_DISCLOSURE_INCREMENT"
COMPLETE_STATUS = "COMPLETE"
DEGRADED_STATUSES = {"DEGRADED", "CALENDAR_UNVERIFIED_NOOP"}
NOOP_STATUSES = {"NON_TRADING_DAY_NOOP", "CALENDAR_UNVERIFIED_NOOP"}


class DisclosureArtifactError(RuntimeError):
    pass


def _text(value: Any) -> str:
    return str(value or "").strip()


def _load(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DisclosureArtifactError(f"无法读取晚公告JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise DisclosureArtifactError("晚公告JSON顶层必须是对象")
    return value


def _bj_timestamp(value: Any, field: str) -> dt.datetime:
    text = _text(value)
    if not text:
        raise DisclosureArtifactError(f"缺少 {field}")
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DisclosureArtifactError(f"{field} 不是合法ISO-8601时间: {text}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != BJ.utcoffset(None):
        raise DisclosureArtifactError(f"{field} 必须显式使用北京时间+08:00")
    return parsed


def _nonnegative_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DisclosureArtifactError(f"{field} 必须是非负整数")
    return value


def _validate_next_fetch(value: Any) -> None:
    if not isinstance(value, dict):
        raise DisclosureArtifactError("next_fetch 必须是对象")
    _bj_timestamp(value.get("at_bj"), "next_fetch.at_bj")
    if not _text(value.get("action")):
        raise DisclosureArtifactError("缺少 next_fetch.action")


def validate_artifact(path: pathlib.Path) -> dict[str, Any]:
    path = path.resolve()
    value = _load(path)
    if value.get("run_slot") != RUN_SLOT:
        raise DisclosureArtifactError(f"run_slot 必须是 {RUN_SLOT}")

    status = _text(value.get("status"))
    if status not in {COMPLETE_STATUS, *DEGRADED_STATUSES, *NOOP_STATUSES}:
        raise DisclosureArtifactError(f"不支持 status={status!r}")

    start = _bj_timestamp(value.get("start_cutoff_bj"), "start_cutoff_bj")
    end = _bj_timestamp(value.get("end_cutoff_bj"), "end_cutoff_bj")
    if start > end:
        raise DisclosureArtifactError("start_cutoff_bj 晚于 end_cutoff_bj")
    if (start.hour, start.minute, start.second) != (18, 30, 0):
        raise DisclosureArtifactError("start_cutoff_bj 必须固定为18:30:00 BJ")

    announcements = value.get("announcements")
    if not isinstance(announcements, list):
        raise DisclosureArtifactError("缺少完整逐条 announcements 数组")
    announcement_count = _nonnegative_int(
        value.get("announcement_count"), "announcement_count"
    )
    security_count = _nonnegative_int(value.get("security_count"), "security_count")
    _nonnegative_int(value.get("upgraded_candidates"), "upgraded_candidates")

    if status in NOOP_STATUSES:
        if announcements or announcement_count or security_count:
            raise DisclosureArtifactError("安全空跑状态必须写空 announcements 和零计数")
    else:
        boundary = value.get("coverage_boundary")
        if not isinstance(boundary, dict):
            raise DisclosureArtifactError("缺少结构化 coverage_boundary")
        if boundary.get("market_scope") != "FULL_A_SHARE_SH_SZ_BJ":
            raise DisclosureArtifactError(
                "coverage_boundary.market_scope 必须是 FULL_A_SHARE_SH_SZ_BJ"
            )
        markets = boundary.get("markets")
        if not isinstance(markets, list) or set(markets) != {"SH", "SZ", "BJ"}:
            raise DisclosureArtifactError(
                "coverage_boundary.markets 必须完整覆盖 SH、SZ、BJ"
            )
        boundary_start = _bj_timestamp(
            boundary.get("start_cutoff_bj"), "coverage_boundary.start_cutoff_bj"
        )
        boundary_end = _bj_timestamp(
            boundary.get("end_cutoff_bj"), "coverage_boundary.end_cutoff_bj"
        )
        if boundary_start != start or boundary_end != end:
            raise DisclosureArtifactError("coverage_boundary 与顶层截点不一致")
        if not _text(boundary.get("inclusion_rule")):
            raise DisclosureArtifactError("缺少 coverage_boundary.inclusion_rule")
        source_boundaries = boundary.get("source_boundaries")
        if not (
            isinstance(source_boundaries, list)
            and source_boundaries
            and all(isinstance(item, dict) and item for item in source_boundaries)
        ):
            raise DisclosureArtifactError(
                "coverage_boundary.source_boundaries 必须是非空对象数组"
            )
        boundary_markets: set[str] = set()
        for index, item in enumerate(source_boundaries, start=1):
            if not _text(item.get("source")):
                raise DisclosureArtifactError(
                    f"coverage_boundary.source_boundaries[{index}] 缺少 source"
                )
            item_markets = item.get("markets")
            if not (
                isinstance(item_markets, list)
                and item_markets
                and set(item_markets) <= {"SH", "SZ", "BJ"}
            ):
                raise DisclosureArtifactError(
                    f"coverage_boundary.source_boundaries[{index}] 缺少合法 markets"
                )
            if not _text(item.get("status")):
                raise DisclosureArtifactError(
                    f"coverage_boundary.source_boundaries[{index}] 缺少 status"
                )
            if not _text(item.get("boundary_evidence")):
                raise DisclosureArtifactError(
                    f"coverage_boundary.source_boundaries[{index}] 缺少 boundary_evidence"
                )
            if status == COMPLETE_STATUS and item.get("complete") is not True:
                raise DisclosureArtifactError(
                    f"coverage_boundary.source_boundaries[{index}] 未证明 complete=true"
                )
            boundary_markets.update(item_markets)
        if boundary_markets != {"SH", "SZ", "BJ"}:
            raise DisclosureArtifactError(
                "coverage_boundary.source_boundaries 未逐源覆盖 SH、SZ、BJ"
            )

    identities: set[tuple[str, str, str, str]] = set()
    security_codes: set[str] = set()
    for index, row in enumerate(announcements, start=1):
        if not isinstance(row, dict):
            raise DisclosureArtifactError(f"announcements[{index}] 必须是对象")
        code = _text(row.get("ts_code")).upper()
        if not TS_CODE_RE.fullmatch(code):
            raise DisclosureArtifactError(
                f"announcements[{index}].ts_code 不是合法TS_CODE"
            )
        name = _text(row.get("name"))
        title = _text(row.get("title"))
        url = _text(row.get("url"))
        if not name:
            raise DisclosureArtifactError(f"announcements[{index}] 缺少 name")
        if not title:
            raise DisclosureArtifactError(f"announcements[{index}] 缺少 title")
        if not url.startswith(("https://", "http://")):
            raise DisclosureArtifactError(f"announcements[{index}] 缺少有效 url")
        published = _bj_timestamp(
            row.get("published_at_bj"), f"announcements[{index}].published_at_bj"
        )
        if not start <= published <= end:
            raise DisclosureArtifactError(
                f"announcements[{index}] 发布时间超出覆盖边界"
            )
        identity = (code, title, published.isoformat(), url)
        if identity in identities:
            raise DisclosureArtifactError(f"announcements[{index}] 是精确重复记录")
        identities.add(identity)
        security_codes.add(code)

    if announcement_count != len(announcements):
        raise DisclosureArtifactError(
            f"announcement_count={announcement_count} 与逐条数={len(announcements)}不一致"
        )
    if security_count != len(security_codes):
        raise DisclosureArtifactError(
            f"security_count={security_count} 与去重证券数={len(security_codes)}不一致"
        )

    if status in DEGRADED_STATUSES:
        missing_fields = value.get("missing_fields")
        if not (
            isinstance(missing_fields, list)
            and missing_fields
            and all(_text(item) for item in missing_fields)
        ):
            raise DisclosureArtifactError("降级状态必须提供非空 missing_fields")
        if not _text(value.get("owner")):
            raise DisclosureArtifactError("降级状态必须提供 owner")
        _validate_next_fetch(value.get("next_fetch"))

    return {
        "ok": True,
        "artifact": str(path),
        "status": status,
        "announcement_count": announcement_count,
        "security_count": security_count,
        "coverage_start_bj": start.isoformat(),
        "coverage_end_bj": end.isoformat(),
        "per_announcement_audit": True,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = validate_artifact(args.artifact)
    except DisclosureArtifactError as exc:
        result = {"ok": False, "artifact": str(args.artifact), "error": str(exc)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
