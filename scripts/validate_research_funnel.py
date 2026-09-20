#!/usr/bin/env python3
"""Validate candidate-to-research selection evidence without judging investments."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any


FUNNEL_SCHEMA_VERSION = "research-funnel-v1"
FUNNEL_SUBSTANCE_SCHEMA_VERSION = "research-funnel-v2"
FUNNEL_LIGHT_SCHEMA_VERSION = "research-funnel-v3"
DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION = "dynamic-dd-qualification-v1"
FUNNEL_GATE_START_DATE = date(2026, 9, 9)
FUNNEL_SUBSTANCE_GATE_START_DATE = date(2026, 9, 10)
BJ = timezone(timedelta(hours=8))

MODES = {"NORMAL", "RECOVERY"}
BATCH_MODES = MODES
SIGNALS = {
    "STRONG_CANDIDATE",
    "EMPLOYEE_RECOMMENDED",
    "DD_ALREADY_DISPATCHED",
}
SCREEN_STATUSES = {"ADVANCE", "DEFER", "EXCLUDE"}
PRIORITY_STATUSES = {"SELECT", "DEFER", "EXCLUDE"}
RESEARCH_ROUTES = {
    "NEW_DD",
    "REUSE_MODEL",
    "RECOVERY_PREEXISTING_DD",
    "NO_DD",
}
DISPOSITION_STATUSES = {"UPGRADE", "WATCH", "DEFER", "EXCLUDE", "DECIDED"}

V2_ECONOMIC_STATUSES = {"ADVANCE", "EVIDENCE_EXIT", "RESEARCH_PENDING"}
V2_DEEPENING_STATUSES = {
    "ADVANCE",
    "EVIDENCE_EXIT",
    "NOT_APPLICABLE_PRIOR_EXIT",
    "RESEARCH_PENDING",
}
V2_RANGE_STATUSES = V2_DEEPENING_STATUSES
V2_SELECTION_STATUSES = {
    "NEW_DD",
    "REUSE_MODEL",
    "RECOVERY_PREEXISTING_DD",
    "EVIDENCE_EXIT",
    "NOT_APPLICABLE_PRIOR_EXIT",
    "RESEARCH_PENDING",
}
V2_FORMAL_STATUSES = {
    "COMPLETE",
    "NOT_APPLICABLE_EVIDENCE_EXIT",
    "RESEARCH_PENDING",
}
V2_CAPITAL_STATUSES = {
    "SELECTED",
    "NOT_SELECTED",
    "EVIDENCE_EXIT",
    "RESEARCH_PENDING",
}
V2_ASSET_TYPES = {
    "STOCK",
    "ETF",
    "CONVERTIBLE_BOND",
    "AH_PAIR",
    "FUND",
    "OTHER",
}
V2_REQUIRED_METHOD_DIMENSIONS = {
    "ETF": {"underlying_index", "product_tracking", "premium_discount"},
    "CONVERTIBLE_BOND": {"bond_floor", "conversion_value", "embedded_option"},
    "AH_PAIR": {"absolute_value", "fx", "cross_listing_rights"},
}

LIGHT_SOURCE_PATHS = {
    "SCOUT_UNION": "state/scout_union/latest.json",
    "ETF_SCOUT": "state/etf_scout/latest.json",
}
LIGHT_STAGE_NAMES = (
    "economic_screen",
    "evidence_deepening",
    "formal_selection",
)
LIGHT_RESEARCH_ROUTES = {"NEW_DD", "REUSE_MODEL"}
SOURCE_NEUTRAL_REVIEW_START_DATE = date(2026, 9, 20)
SOURCE_NEUTRAL_REVIEW_SCHEMA = "source-neutral-economic-review-v1"
SOURCE_AUDIT_BUCKETS = (
    "SCOUT0_ONLY",
    "SECTOR_ONLY",
    "SCOUT0_AND_SECTOR",
    "ETF_SCOUT",
)
SOURCE_REVIEW_STAGES = ("economic_screen", "evidence_deepening")
_SOURCE_DISCRIMINATOR = re.compile(
    r"sector[_\s-]*specialist|scout\s*0|scout0|"
    r"行业scout|行业员工|基线来源|来源缺失|无行业证据",
    re.I,
)
_NON_ECONOMIC_METRIC = re.compile(
    r"score|rank|quota|capacity|source|specialist|员工|名额|排名|来源|分数",
    re.I,
)
DYNAMIC_FORMAL_RESEARCH_ROUTES = {
    "NEW_FRESH_DD",
    "VALID_MODEL_REPRICE",
    "CURRENT_FRESH_DD",
    "NO_FORMAL_RESEARCH",
}
DYNAMIC_EXISTING_MODEL_STATUSES = {
    "NONE",
    "VALID_REPRICE_REQUIRED",
    "CURRENT_FRESH",
}

_CAPACITY_EXIT = re.compile(
    r"(?:top\s*[_-]?\s*(?:n|\d+)|fixed\s+(?:count|quota)|(?:staff|employee|analyst|agent)\s+capacity|"
    r"parallel\s+slots?|token\s+budget|time\s+budget|bandwidth|"
    r"固定(?:数量|名额|配额)|(?:DD|dd)配额|员工容量|研究容量|人手不足|并发(?:容量|位)|"
    r"员工槽位|研究工期|算力不足|时长不足|时间不够|来不及|五只配额|只做[一二三四五六七八九十\d]+只)",
    re.I,
)

_TEMPLATE_REASONS = {
    "n/a",
    "na",
    "none",
    "tbd",
    "todo",
    "same as above",
    "not selected",
    "未升级",
    "不升级",
    "未入选",
    "继续观察",
    "待观察",
    "暂缓",
    "已处理",
    "按规则处理",
    "研究不足",
    "同上",
    "无",
}
_GENERIC_SOURCES = {"source", "scout", "worker", "employee", "候选池", "员工", "来源"}

_CONTEXT_SOURCE_PATHS = {
    "MARKET_STATE": re.compile(r"^state/market_state/\d{4}-\d{2}-\d{2}\.md$", re.I),
    "LATE_DISCLOSURE_SCAN": re.compile(
        r"^state/worker_logs/ashare_disclosure_scan_\d{4}-\d{2}-\d{2}_late\.json$",
        re.I,
    ),
    "HOLDINGS_DAILY_REVIEW": re.compile(
        r"^state/holdings_daily_review/\d{4}-\d{2}-\d{2}/manifest\.json$",
        re.I,
    ),
}
_RECORD_SOURCE_FIELDS = {
    "records_pointer",
    "key_pointer",
    "symbol_pointer",
    "filter_pointer",
    "filter_equals",
    "signal",
    "batch_id",
    "available_at_bj",
}


def fail(message: str) -> None:
    raise ValueError(message)


def require(mapping: dict[str, Any], key: str, context: str) -> Any:
    if key not in mapping:
        fail(f"{context} missing required field: {key}")
    return mapping[key]


def _non_empty_string(mapping: dict[str, Any], key: str, context: str) -> str:
    value = require(mapping, key, context)
    if not isinstance(value, str) or not value.strip():
        fail(f"{context}.{key} must be a non-empty string")
    return value.strip()


def _string_array(value: Any, context: str, *, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or (not allow_empty and not value):
        qualifier = "an array" if allow_empty else "a non-empty array"
        fail(f"{context} must be {qualifier}")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        fail(f"{context} must contain only non-empty strings")
    return [item.strip() for item in value]


def _bj_datetime(value: Any, context: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        fail(f"{context} must be a timezone-aware ISO datetime")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        fail(f"{context} must be a valid ISO datetime")
    if parsed.tzinfo is None:
        fail(f"{context} must include timezone")
    if parsed.utcoffset() != timedelta(hours=8):
        fail(f"{context} must use Beijing UTC+08:00 offset")
    return parsed


def _reason(mapping: dict[str, Any], key: str, context: str) -> str:
    value = _non_empty_string(mapping, key, context)
    normalized = re.sub(r"[\s\W_]+", "", value.casefold())
    template_normalized = {
        re.sub(r"[\s\W_]+", "", item.casefold()) for item in _TEMPLATE_REASONS
    }
    if len(normalized) < 12 or normalized in template_normalized:
        fail(f"{context}.{key} must contain a specific non-template reason")
    return value


def _repo_artifact(root: Path, value: Any, context: str, *, json_only: bool = False) -> Path:
    if not isinstance(value, str) or not value.strip():
        fail(f"{context} artifact path is empty")
    root = root.resolve()
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    path = path.resolve()
    try:
        path.relative_to(root)
    except ValueError:
        fail(f"{context} artifact must stay inside repository root: {value}")
    if not path.is_file():
        fail(f"{context} artifact does not exist: {value}")
    if json_only and path.suffix.casefold() != ".json":
        fail(f"{context} must reference a JSON artifact")
    return path


def _repo_ref(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _recognized_context_type(root: Path, path: Path) -> str | None:
    artifact_ref = _repo_ref(root, path)
    for context_type, pattern in _CONTEXT_SOURCE_PATHS.items():
        if pattern.fullmatch(artifact_ref):
            return context_type
    return None


def _validate_context_sources(
    data: dict[str, Any],
    root: Path,
    candidate_artifacts: set[Path],
) -> list[dict[str, str]]:
    """Validate non-candidate context without parsing it as candidate records.

    Context is intentionally constrained to known read-only evidence surfaces.
    The phase controller binds these artifacts by SHA-256; this validator only
    enforces the declaration boundary and keeps them out of pool conservation.
    """

    sources = data.get("context_sources", [])
    if not isinstance(sources, list):
        fail("root.context_sources must be an array")
    validated: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    seen_artifacts: set[Path] = set()
    for index, source in enumerate(sources):
        context = f"context_source[{index}]"
        if not isinstance(source, dict):
            fail(f"{context} must be an object")
        source_id = _non_empty_string(source, "source_id", context)
        if source_id in seen_ids:
            fail(f"duplicate context source_id: {source_id}")
        seen_ids.add(source_id)
        artifact = _repo_artifact(root, require(source, "artifact", context), context)
        if artifact in seen_artifacts:
            fail(f"duplicate context artifact: {_repo_ref(root, artifact)}")
        seen_artifacts.add(artifact)
        if artifact in candidate_artifacts:
            fail(f"{context} artifact is also declared as a candidate record source")
        declared_type = _non_empty_string(source, "context_type", context)
        recognized_type = _recognized_context_type(root, artifact)
        if recognized_type is None:
            fail(
                f"{context} artifact is outside the approved non-candidate context surfaces"
            )
        if declared_type != recognized_type:
            fail(
                f"{context}.context_type does not match artifact path: "
                f"expected={recognized_type!r} actual={declared_type!r}"
            )
        if require(source, "candidate_records", context) is not False:
            fail(f"{context}.candidate_records must be false")
        forbidden = sorted(_RECORD_SOURCE_FIELDS.intersection(source))
        if forbidden:
            fail(
                f"{context} cannot declare candidate-record fields: {forbidden!r}"
            )
        _reason(source, "purpose", context)
        validated.append(
            {
                "source_id": source_id,
                "artifact": _repo_ref(root, artifact),
                "context_type": declared_type,
            }
        )
    return validated


def _decode_pointer_token(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _json_pointer(document: Any, pointer: Any, context: str) -> Any:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        fail(f"{context} must be a non-empty JSON pointer")
    current = document
    for raw_token in pointer[1:].split("/"):
        token = _decode_pointer_token(raw_token)
        if isinstance(current, list):
            if not token.isdigit() or int(token) >= len(current):
                fail(f"{context} does not resolve: {pointer}")
            current = current[int(token)]
        elif isinstance(current, dict):
            if token not in current:
                fail(f"{context} does not resolve: {pointer}")
            current = current[token]
        else:
            fail(f"{context} traverses a scalar: {pointer}")
    return current


def _record_pointers(records_pointer: str, records: Any, context: str) -> list[tuple[str, Any]]:
    if isinstance(records, list):
        return [(f"{records_pointer}/{index}", item) for index, item in enumerate(records)]
    if isinstance(records, dict):
        pairs = []
        for key, item in records.items():
            escaped = str(key).replace("~", "~0").replace("/", "~1")
            pairs.append((f"{records_pointer}/{escaped}", item))
        return pairs
    fail(f"{context} records_pointer must resolve to an array or object")


def _load_record_source(
    source: Any,
    root: Path,
    context: str,
    *,
    require_batch: bool,
    json_cache: _ValidationJsonCache | None = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    if not isinstance(source, dict):
        fail(f"{context} must be an object")
    source_id = _non_empty_string(source, "source_id", context)
    artifact_ref = require(source, "artifact", context)
    if json_cache is None:
        artifact = _repo_artifact(root, artifact_ref, context, json_only=True)
        document = _load_json_file(artifact, context)
    else:
        if not isinstance(artifact_ref, str) or not artifact_ref.strip():
            fail(f"{context} artifact path is empty")
        artifact, document = json_cache.load_artifact(
            root,
            artifact_ref.strip(),
            context,
        )
    recognized_context = _recognized_context_type(root, artifact)
    if recognized_context is not None:
        fail(
            f"{context} references {recognized_context} non-candidate context; "
            "declare it in root.context_sources"
        )
    records_pointer = _non_empty_string(source, "records_pointer", context)
    records = _json_pointer(document, records_pointer, f"{context}.records_pointer")
    key_pointer = _non_empty_string(source, "key_pointer", context)
    symbol_pointer = _non_empty_string(source, "symbol_pointer", context)
    filter_pointer = source.get("filter_pointer")
    has_filter_equals = "filter_equals" in source
    if require_batch and (filter_pointer is not None or has_filter_equals):
        fail(f"{context} input source cannot filter the candidate universe")
    if (filter_pointer is None) != (not has_filter_equals):
        fail(f"{context} filter_pointer and filter_equals must be provided together")
    if filter_pointer is not None and (
        not isinstance(filter_pointer, str) or not filter_pointer.startswith("/")
    ):
        fail(f"{context}.filter_pointer must be a non-empty JSON pointer")
    filter_equals = source.get("filter_equals")
    available_at = None
    if require_batch:
        available_at = _bj_datetime(
            require(source, "available_at_bj", context),
            f"{context}.available_at_bj",
        )
    batch_id = None
    if require_batch:
        batch_id = _non_empty_string(source, "batch_id", context)

    parsed: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    for pointer, record in _record_pointers(records_pointer, records, context):
        item_context = f"{context} record {pointer}"
        if filter_pointer is not None:
            filter_value = _json_pointer(
                record, filter_pointer, f"{item_context}.filter_pointer"
            )
            if type(filter_value) is not type(filter_equals) or filter_value != filter_equals:
                continue
        key = _json_pointer(record, key_pointer, f"{item_context}.key_pointer")
        symbol = _json_pointer(record, symbol_pointer, f"{item_context}.symbol_pointer")
        if not isinstance(key, str) or not key.strip():
            fail(f"{item_context} key must be a non-empty string")
        if not isinstance(symbol, str) or not symbol.strip():
            fail(f"{item_context} symbol must be a non-empty string")
        key = key.strip()
        if key in seen_keys:
            fail(f"{context} has duplicate source candidate key: {key}")
        seen_keys.add(key)
        parsed.append(
            {
                "input_key": f"{source_id}::{key}",
                "source_id": source_id,
                "source_candidate_key": key,
                "symbol": symbol.strip(),
                "source_record_pointer": pointer,
            }
        )
    return {
        "source_id": source_id,
        "artifact": str(source["artifact"]),
        "available_at": available_at,
        "batch_id": batch_id,
    }, parsed


def _selection_evidence_time(
    route: dict[str, Any],
    root: Path,
    symbol: str,
    context: str,
    *,
    json_cache: _ValidationJsonCache | None = None,
) -> tuple[datetime, Path]:
    selection_ref = require(route, "selection_ref", context)
    selection_path = _repo_artifact(
        root, selection_ref, f"{context} selection"
    )
    if selection_path.suffix.casefold() == ".json":
        if json_cache is None:
            document = _load_json_file(selection_path, f"{context} selection")
        else:
            if not isinstance(selection_ref, str) or not selection_ref.strip():
                fail(f"{context} selection artifact path is empty")
            selection_path, document = json_cache.load_artifact(
                root,
                selection_ref.strip(),
                f"{context} selection",
            )
        pointer = _non_empty_string(route, "selection_record_pointer", context)
        record = _json_pointer(
            document, pointer, f"{context}.selection_record_pointer"
        )
        if not isinstance(record, dict):
            fail(f"{context}.selection_record_pointer must resolve to an object")
        record_symbol = _non_empty_string(record, "symbol", f"{context} selection record")
        if record_symbol != symbol:
            fail(f"{context} selection record symbol does not match {symbol}")
        selected_at = _bj_datetime(
            require(record, "selected_at_bj", f"{context} selection record"),
            f"{context} selection record.selected_at_bj",
        )
        return selected_at, selection_path

    if route.get("selection_record_pointer") is not None:
        fail(f"{context}.selection_record_pointer is only valid for JSON selection evidence")
    try:
        text = selection_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        fail(f"{context} selection artifact is not UTF-8 text: {exc}")
    selected_line = any(
        symbol in line
        and not re.search(
            r"暂不\s*(?:新(?:独立)?\s*DD|进入[^，。；\r\n]*DD)"
            r"|不升级|未升级|不进入[^，。；\r\n]*DD|未进入[^，。；\r\n]*DD",
            line,
            re.IGNORECASE,
        )
        and re.search(
            r"进入.*DD|NEW_DD|\bSELECT(?:ED)?\b|(?:升级\s*)?新(?:独立\s*)?DD",
            line,
            re.IGNORECASE,
        )
        for line in text.splitlines()
    )
    if not selected_line:
        fail(
            f"{context} selection artifact lacks a selected-DD line for symbol {symbol}"
        )
    machine_match = re.search(
        r"(?im)^\s*SELECTION_AT_BJ\s*:\s*(\S+)\s*$", text
    )
    if machine_match:
        return (
            _bj_datetime(machine_match.group(1), f"{context} selection timestamp"),
            selection_path,
        )
    human_match = re.search(
        r"选择(?:时点|时间)\s*[:：]\s*(\d{4}-\d{2}-\d{2})[ T]"
        r"(\d{2}:\d{2}(?::\d{2})?)\s*(?:BJ|北京时间)",
        text,
    )
    if not human_match:
        fail(
            f"{context} selection text must contain SELECTION_AT_BJ or a parseable 选择时点/选择时间"
        )
    return (
        _bj_datetime(
            f"{human_match.group(1)}T{human_match.group(2)}+08:00",
            f"{context} selection timestamp",
        ),
        selection_path,
    )


def _validate_recovery(
    data: dict[str, Any], mode: str, root: Path
) -> tuple[datetime | None, datetime | None]:
    recovery = data.get("recovery")
    if mode == "NORMAL":
        if recovery not in (None, {}):
            fail("root.recovery is only allowed in RECOVERY mode")
        return None, None
    if not isinstance(recovery, dict):
        fail("RECOVERY mode requires root.recovery")
    incident = _bj_datetime(
        require(recovery, "incident_detected_at_bj", "recovery"),
        "recovery.incident_detected_at_bj",
    )
    started = _bj_datetime(
        require(recovery, "recovery_started_at_bj", "recovery"),
        "recovery.recovery_started_at_bj",
    )
    if started < incident:
        fail("recovery_started_at_bj cannot precede incident_detected_at_bj")
    _repo_artifact(
        root,
        require(recovery, "superseded_claim_ref", "recovery"),
        "recovery.superseded_claim_ref",
    )
    _reason(recovery, "truth_statement", "recovery")
    return incident, started


class _ValidationJsonCache:
    """Per-validation JSON snapshots with fail-closed change detection.

    A cache instance is created by each public validation entry point and is
    never stored at module scope.  JSON artifacts are parsed once, then every
    cached file and repository-relative reference is rechecked before a PASS
    result can be returned.
    """

    def __init__(self) -> None:
        self._documents: dict[Path, tuple[Any, str, tuple[int, ...], str]] = {}
        self._references: dict[tuple[Path, str], Path] = {}
        self._resolved_roots: dict[Path, Path] = {}
        self._resolved_paths: dict[Path, Path] = {}

    @staticmethod
    def _signature(path: Path) -> tuple[int, ...]:
        stat = path.stat()
        return (
            int(stat.st_dev),
            int(stat.st_ino),
            int(stat.st_size),
            int(stat.st_mtime_ns),
            int(stat.st_ctime_ns),
        )

    @classmethod
    def _stable_bytes(cls, path: Path, context: str) -> tuple[bytes, tuple[int, ...]]:
        before = cls._signature(path)
        raw = path.read_bytes()
        after = cls._signature(path)
        if before != after or len(raw) != after[2]:
            fail(f"{context} JSON artifact changed while it was being read")
        return raw, after

    def load_path(self, path: Path, context: str) -> Any:
        resolved = self._resolved_paths.get(path)
        if resolved is None:
            resolved = path.resolve()
            self._resolved_paths[path] = resolved
        path = resolved
        cached = self._documents.get(path)
        if cached is not None:
            return cached[0]
        raw, signature = self._stable_bytes(path, context)
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            fail(f"{context} JSON artifact cannot be parsed: {exc}")
        digest = hashlib.sha256(raw).hexdigest()
        self._documents[path] = (document, digest, signature, context)
        return document

    def load_artifact(
        self,
        root: Path,
        artifact_ref: str,
        context: str,
    ) -> tuple[Path, Any]:
        resolved_root = self._resolved_roots.get(root)
        if resolved_root is None:
            resolved_root = root.resolve()
            self._resolved_roots[root] = resolved_root
        root = resolved_root
        reference_key = (root, artifact_ref)
        artifact = self._references.get(reference_key)
        if artifact is None:
            artifact = _repo_artifact(
                root,
                artifact_ref,
                context,
                json_only=True,
            )
            self._references[reference_key] = artifact
        return artifact, self.load_path(artifact, context)

    def verify_unchanged(self) -> None:
        for (root, artifact_ref), expected_path in self._references.items():
            current_path = _repo_artifact(
                root,
                artifact_ref,
                "cached JSON source recheck",
                json_only=True,
            )
            if current_path != expected_path:
                fail(
                    "cached JSON source path changed during validation: "
                    f"{artifact_ref}"
                )
        for path, (_, digest, signature, context) in self._documents.items():
            raw, current_signature = self._stable_bytes(path, context)
            current_digest = hashlib.sha256(raw).hexdigest()
            if current_signature != signature or current_digest != digest:
                fail(f"{context} JSON artifact changed during validation: {path}")


def _load_json_file(
    path: Path,
    context: str,
    *,
    json_cache: _ValidationJsonCache | None = None,
) -> Any:
    if json_cache is not None:
        return json_cache.load_path(path, context)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"{context} JSON artifact cannot be parsed: {exc}")


def _json_scalar_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return abs(float(left) - float(right)) <= 1e-9
    return type(left) is type(right) and left == right


def _validate_v2_observation(
    value: Any,
    root: Path,
    context: str,
    *,
    expected_entity_id: str | None = None,
    json_cache: _ValidationJsonCache | None = None,
) -> dict[str, Any]:
    """Validate one machine-bound factual observation used by a comparison.

    The declared value must equal the value currently resolved from a JSON
    artifact.  This deliberately rejects a bare artifact path, copied prose,
    or a peer code without evidence on both sides.
    """

    if not isinstance(value, dict):
        fail(f"{context} must be an object")
    entity_id = _non_empty_string(value, "entity_id", context)
    if expected_entity_id is not None and entity_id != expected_entity_id:
        fail(
            f"{context}.entity_id must equal the comparison subject "
            f"{expected_entity_id!r}"
        )
    artifact_ref = _non_empty_string(value, "artifact", context)
    if json_cache is None:
        artifact = _repo_artifact(root, artifact_ref, context, json_only=True)
        document = _load_json_file(artifact, context)
    else:
        artifact, document = json_cache.load_artifact(root, artifact_ref, context)
    record_pointer = _non_empty_string(value, "record_pointer", context)
    record = _json_pointer(document, record_pointer, f"{context}.record_pointer")
    entity_pointer = _non_empty_string(value, "entity_pointer", context)
    evidence_entity_id = _json_pointer(
        record, entity_pointer, f"{context}.entity_pointer"
    )
    if evidence_entity_id != entity_id:
        fail(
            f"{context}.entity_id does not match source record identity: "
            f"declared={entity_id!r} actual={evidence_entity_id!r}"
        )
    fact_pointer = _non_empty_string(value, "fact_pointer", context)
    actual_value = _json_pointer(record, fact_pointer, f"{context}.fact_pointer")
    declared_value = require(value, "value", context)
    if not isinstance(declared_value, (str, int, float, bool)) or (
        isinstance(declared_value, str) and not declared_value.strip()
    ):
        fail(f"{context}.value must be a non-empty scalar fact")
    if isinstance(declared_value, float) and not math.isfinite(declared_value):
        fail(f"{context}.value must be finite")
    if isinstance(actual_value, float) and not math.isfinite(actual_value):
        fail(f"{context} JSON evidence value must be finite")
    if not _json_scalar_equal(actual_value, declared_value):
        fail(
            f"{context}.value does not match JSON evidence: "
            f"declared={declared_value!r} actual={actual_value!r}"
        )
    metric = _non_empty_string(value, "metric", context)
    unit = _non_empty_string(value, "unit", context)
    as_of = _bj_datetime(require(value, "as_of_bj", context), f"{context}.as_of_bj")
    return {
        "entity_id": entity_id,
        "artifact": artifact_ref,
        "record_pointer": record_pointer,
        "entity_pointer": entity_pointer,
        "fact_pointer": fact_pointer,
        "metric": metric,
        "unit": unit,
        "value": declared_value,
        "as_of": as_of,
    }


def _validate_v2_claims(
    value: Any,
    root: Path,
    context: str,
    *,
    expected_entity_id: str,
    not_after: datetime | None = None,
    json_cache: _ValidationJsonCache | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        fail(f"{context} must be a non-empty array of JSON-bound facts")
    parsed = [
        _validate_v2_observation(
            item,
            root,
            f"{context}[{index}]",
            expected_entity_id=expected_entity_id,
            json_cache=json_cache,
        )
        for index, item in enumerate(value)
    ]
    if not_after is not None and any(item["as_of"] > not_after for item in parsed):
        fail(f"{context} contains evidence dated after its stage")
    return parsed


def _validate_v2_unresolved_ids(value: Any, context: str) -> set[str]:
    items = _string_array(value, context, allow_empty=True)
    if len(items) != len(set(items)):
        fail(f"{context} contains duplicate issue ids")
    return set(items)


def _validate_v2_comparison(
    comparison: Any,
    root: Path,
    context: str,
    *,
    candidate_id: str,
    symbol: str,
    known_candidates: dict[str, str],
    earliest_at: datetime,
    latest_at: datetime,
    json_cache: _ValidationJsonCache | None = None,
) -> tuple[str, tuple[Any, ...]]:
    if not isinstance(comparison, dict):
        fail(f"{context} must be an object")
    comparison_id = _non_empty_string(comparison, "comparison_id", context)
    compared_at = _bj_datetime(
        require(comparison, "at_bj", context), f"{context}.at_bj"
    )
    if compared_at < earliest_at or compared_at > latest_at:
        fail(f"{context}.at_bj falls outside the evidence-deepening stage")
    dimensions = _string_array(comparison.get("dimensions"), f"{context}.dimensions")
    if len(dimensions) != len(set(dimensions)):
        fail(f"{context}.dimensions contains duplicates")

    counterparty = require(comparison, "counterparty", context)
    if not isinstance(counterparty, dict):
        fail(f"{context}.counterparty must be an object")
    counterparty_kind = require(counterparty, "kind", f"{context}.counterparty")
    if counterparty_kind not in {"CANDIDATE", "CAPITAL_BASELINE"}:
        fail(f"{context}.counterparty.kind is invalid: {counterparty_kind!r}")
    counterparty_entity_id = _non_empty_string(
        counterparty, "entity_id", f"{context}.counterparty"
    )
    if counterparty_kind == "CANDIDATE":
        counterparty_candidate_id = _non_empty_string(
            counterparty, "candidate_id", f"{context}.counterparty"
        )
        if counterparty_candidate_id == candidate_id:
            fail(f"{context} cannot compare a candidate with itself")
        if counterparty_candidate_id not in known_candidates:
            fail(f"{context} references unknown candidate: {counterparty_candidate_id}")
        expected_counterparty_entity = known_candidates[counterparty_candidate_id]
        if counterparty_entity_id != expected_counterparty_entity:
            fail(
                f"{context}.counterparty.entity_id must equal the referenced "
                f"candidate symbol {expected_counterparty_entity!r}"
            )
    else:
        counterparty_candidate_id = counterparty_entity_id

    subject_facts = _validate_v2_claims(
        comparison.get("subject_facts"),
        root,
        f"{context}.subject_facts",
        expected_entity_id=symbol,
        not_after=compared_at,
        json_cache=json_cache,
    )
    counterparty_facts = _validate_v2_claims(
        comparison.get("counterparty_facts"),
        root,
        f"{context}.counterparty_facts",
        expected_entity_id=counterparty_entity_id,
        not_after=compared_at,
        json_cache=json_cache,
    )
    _reason(comparison, "decision_relevance", context)

    # The fingerprint is used across candidates below.  Exact reuse of both
    # sides, dimensions and conclusion is a filled template, not comparison.
    fingerprint = (
        tuple(sorted(dimensions)),
        counterparty_kind,
        counterparty_candidate_id,
        tuple(
            (x["artifact"], x["record_pointer"], x["fact_pointer"], x["value"])
            for x in subject_facts
        ),
        tuple(
            (x["artifact"], x["record_pointer"], x["fact_pointer"], x["value"])
            for x in counterparty_facts
        ),
        re.sub(
            r"[\s\W_]+",
            "",
            str(comparison["decision_relevance"]).casefold(),
        ),
    )
    return comparison_id, fingerprint


def _validate_v2_preliminary_range(
    stage: dict[str, Any],
    root: Path,
    context: str,
    asset_type: str,
    symbol: str,
    stage_at: datetime,
    *,
    json_cache: _ValidationJsonCache | None = None,
) -> None:
    _reason(stage, "method", context)
    dimensions = set(
        _string_array(
            stage.get("methodology_dimensions"),
            f"{context}.methodology_dimensions",
        )
    )
    required_dimensions = V2_REQUIRED_METHOD_DIMENSIONS.get(asset_type, set())
    missing = required_dimensions - dimensions
    if missing:
        fail(
            f"{context} lacks asset-appropriate methodology dimensions for "
            f"{asset_type}: {sorted(missing)!r}"
        )
    if asset_type in {"STOCK", "FUND", "OTHER"} and len(dimensions) < 2:
        fail(f"{context} requires at least two declared methodology dimensions")
    _non_empty_string(stage, "horizon", context)
    reference_price = _validate_v2_observation(
        require(stage, "reference_price", context),
        root,
        f"{context}.reference_price",
        expected_entity_id=symbol,
        json_cache=json_cache,
    )
    if reference_price["as_of"] > stage_at:
        fail(f"{context}.reference_price is dated after the range stage")
    price_value = reference_price["value"]
    if (
        isinstance(price_value, bool)
        or not isinstance(price_value, (int, float))
        or not math.isfinite(float(price_value))
        or float(price_value) <= 0
    ):
        fail(f"{context}.reference_price must bind a finite positive price")
    _non_empty_string(stage, "scenario_metric", context)
    _reason(stage, "price_value_bridge", context)
    assumptions = require(stage, "bounded_assumptions", context)
    if not isinstance(assumptions, list) or not assumptions:
        fail(f"{context}.bounded_assumptions must be a non-empty array")
    for index, assumption in enumerate(assumptions):
        item_context = f"{context}.bounded_assumptions[{index}]"
        if not isinstance(assumption, dict):
            fail(f"{item_context} must be an object")
        _non_empty_string(assumption, "name", item_context)
        lower = require(assumption, "lower", item_context)
        upper = require(assumption, "upper", item_context)
        if (
            isinstance(lower, bool)
            or isinstance(upper, bool)
            or not isinstance(lower, (int, float))
            or not isinstance(upper, (int, float))
            or not math.isfinite(float(lower))
            or not math.isfinite(float(upper))
            or float(lower) > float(upper)
        ):
            fail(f"{item_context} requires numeric lower <= upper")
        _non_empty_string(assumption, "unit", item_context)
        _reason(assumption, "basis", item_context)
    scenarios = require(stage, "scenarios", context)
    if not isinstance(scenarios, dict):
        fail(f"{context}.scenarios must be an object")
    scenario_values: list[float] = []
    scenario_unit: str | None = None
    for label in ("downside", "base", "upside"):
        scenario = require(scenarios, label, f"{context}.scenarios")
        item_context = f"{context}.scenarios.{label}"
        if not isinstance(scenario, dict):
            fail(f"{item_context} must be an object")
        value = require(scenario, "value", item_context)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            fail(f"{item_context}.value must be numeric")
        if not math.isfinite(float(value)):
            fail(f"{item_context}.value must be finite")
        unit = _non_empty_string(scenario, "unit", item_context)
        scenario_unit = scenario_unit or unit
        if unit != scenario_unit:
            fail(f"{context}.scenarios must use one comparable unit")
        _reason(scenario, "basis", item_context)
        scenario_values.append(float(value))
    if not scenario_values[0] <= scenario_values[1] <= scenario_values[2]:
        fail(f"{context}.scenarios must satisfy downside <= base <= upside")
    _reason(stage, "priority_reason", context)
    _non_empty_string(stage, "research_priority", context)


def _v2_exit_code(version: dict[str, Any]) -> str | None:
    for stage_name in (
        "economic_screen",
        "evidence_deepening",
        "preliminary_value_risk",
        "research_selection",
    ):
        stage = version[stage_name]
        if stage.get("status") == "EVIDENCE_EXIT":
            return str(stage.get("exit_reason_code") or "").strip() or None
    return None


def _v2_exit_time(version: dict[str, Any]) -> datetime | None:
    for stage_name in (
        "economic_screen",
        "evidence_deepening",
        "preliminary_value_risk",
        "research_selection",
    ):
        stage = version[stage_name]
        if stage.get("status") == "EVIDENCE_EXIT":
            return _bj_datetime(stage.get("at_bj"), f"{stage_name}.at_bj")
    return None


def _deterministic_reverse_candidate(
    market_date_text: str,
    exit_reason_code: str,
    candidate_ids: list[str],
) -> str:
    return min(
        candidate_ids,
        key=lambda candidate_id: hashlib.sha256(
            f"{market_date_text}|{exit_reason_code}|{candidate_id}".encode("utf-8")
        ).hexdigest(),
    )


def _validate_funnel_v2(
    data: dict[str, Any],
    *,
    root: Path,
    market_date_value: date,
    as_of: datetime,
    mode: str,
    recovery_started: datetime | None,
    validation_scope: str = "PUBLICATION",
    json_cache: _ValidationJsonCache | None = None,
) -> dict[str, Any]:
    """Validate the substantive five-stage candidate funnel.

    This gate validates lineage, stage conservation and evidence bindings.  It
    intentionally does not judge whether the investment conclusion is correct.
    """

    if validation_scope not in {"PUBLICATION", "SCREENING"}:
        fail(f"unsupported v2 validation_scope: {validation_scope!r}")
    screening_only = validation_scope == "SCREENING"

    batches = require(data, "batches", "root")
    if not isinstance(batches, list) or not batches:
        fail("root.batches must be a non-empty array")
    batches_by_id: dict[str, dict[str, Any]] = {}
    for index, batch in enumerate(batches):
        context = f"batch[{index}]"
        if not isinstance(batch, dict):
            fail(f"{context} must be an object")
        batch_id = _non_empty_string(batch, "batch_id", context)
        if batch_id in batches_by_id:
            fail(f"duplicate batch_id: {batch_id}")
        if require(batch, "mode", context) != mode:
            fail(f"{context}.mode must equal root.mode")
        opened = _bj_datetime(require(batch, "opened_at_bj", context), f"{context}.opened_at_bj")
        completed = _bj_datetime(
            require(batch, "completed_at_bj", context), f"{context}.completed_at_bj"
        )
        if completed < opened or completed > as_of:
            fail(f"{context} has an invalid opened/completed time order")
        if recovery_started is not None and opened < recovery_started:
            fail(f"{context} cannot open before recovery_started_at_bj")
        source_ids = set(_string_array(batch.get("source_ids"), f"{context}.source_ids"))
        _reason(batch, "late_arrival_policy", context)
        batches_by_id[batch_id] = {
            "opened": opened,
            "completed": completed,
            "source_ids": source_ids,
        }

    input_sources = require(data, "input_sources", "root")
    if not isinstance(input_sources, list) or not input_sources:
        fail("root.input_sources must be a non-empty array")
    source_meta: dict[str, dict[str, Any]] = {}
    expected_inputs: dict[str, dict[str, str]] = {}
    for index, source in enumerate(input_sources):
        context = f"input_source[{index}]"
        meta, records = _load_record_source(
            source,
            root,
            context,
            require_batch=True,
            json_cache=json_cache,
        )
        source_id = meta["source_id"]
        if source_id in source_meta:
            fail(f"duplicate input source_id: {source_id}")
        batch_id = meta["batch_id"]
        if batch_id not in batches_by_id:
            fail(f"{context} references unknown batch_id: {batch_id}")
        batch = batches_by_id[batch_id]
        if source_id not in batch["source_ids"]:
            fail(f"{context} is absent from its batch.source_ids")
        if meta["available_at"] > batch["completed"]:
            fail(f"{context} arrived after its batch completion; use a later batch")
        source_meta[source_id] = meta
        for record in records:
            if record["input_key"] in expected_inputs:
                fail(f"duplicate input key across sources: {record['input_key']}")
            expected_inputs[record["input_key"]] = record
    declared_source_ids = set(source_meta)
    batched_source_ids = set().union(
        *(batch["source_ids"] for batch in batches_by_id.values())
    )
    if declared_source_ids != batched_source_ids:
        fail("batch source coverage does not equal declared input sources")

    recommendation_sources = require(data, "recommendation_sources", "root")
    if not isinstance(recommendation_sources, list) or not recommendation_sources:
        fail(
            "root.recommendation_sources must be a non-empty independent signal inventory; "
            "an empty inventory must still reference its structured source artifact"
        )
    external_signals: dict[str, set[str]] = {}
    recommendation_source_ids: set[str] = set()
    for index, source in enumerate(recommendation_sources):
        context = f"recommendation_source[{index}]"
        meta, records = _load_record_source(
            source,
            root,
            context,
            require_batch=False,
            json_cache=json_cache,
        )
        source_id = meta["source_id"]
        if source_id in recommendation_source_ids or source_id in source_meta:
            fail(f"duplicate recommendation source_id: {source_id}")
        recommendation_source_ids.add(source_id)
        signal = require(source, "signal", context)
        if signal not in SIGNALS:
            fail(f"{context}.signal is invalid: {signal!r}")
        for record in records:
            external_signals.setdefault(record["symbol"], set()).add(signal)

    candidate_artifacts = {
        _repo_artifact(root, source["artifact"], "candidate source artifact")
        for source in [*input_sources, *recommendation_sources]
    }
    context_sources = _validate_context_sources(data, root, candidate_artifacts)

    candidates = require(data, "candidates", "root")
    if not isinstance(candidates, list) or not candidates:
        fail("root.candidates must be a non-empty array")
    candidate_symbols: dict[str, str] = {}
    for index, candidate in enumerate(candidates):
        context = f"candidate[{index}]"
        if not isinstance(candidate, dict):
            fail(f"{context} must be an object")
        candidate_id = _non_empty_string(candidate, "candidate_id", context)
        symbol = _non_empty_string(candidate, "symbol", context)
        if candidate_id in candidate_symbols:
            fail(f"duplicate candidate_id: {candidate_id}")
        if symbol in candidate_symbols.values():
            fail(f"duplicate candidate symbol: {symbol}")
        candidate_symbols[candidate_id] = symbol

    assigned_inputs: set[str] = set()
    latest_versions: dict[str, dict[str, Any]] = {}
    comparison_ids: set[str] = set()
    comparison_fingerprints: dict[tuple[Any, ...], str] = {}
    all_unresolved_ids: set[str] = set()
    routed_symbols: dict[str, set[str]] = {}
    stage_counts: dict[str, int] = {}

    for index, candidate in enumerate(candidates):
        context = f"candidate[{index}]"
        candidate_id = candidate["candidate_id"]
        symbol = candidate["symbol"]
        asset_type = require(candidate, "asset_type", context)
        if asset_type not in V2_ASSET_TYPES:
            fail(f"{context}.asset_type is invalid: {asset_type!r}")
        signals = set(
            _string_array(candidate.get("signals"), f"{context}.signals", allow_empty=True)
        )
        required_signals = external_signals.get(symbol, set())
        if signals != required_signals:
            fail(
                f"{context}.signals must exactly match independent sources: "
                f"expected={sorted(required_signals)!r} actual={sorted(signals)!r}"
            )
        versions = require(candidate, "versions", context)
        if not isinstance(versions, list) or not versions:
            fail(f"{context}.versions must be a non-empty array")
        prior_version_id: str | None = None
        prior_completed: datetime | None = None
        prior_open_issues: set[str] = set()
        seen_version_ids: set[str] = set()
        for version_index, version in enumerate(versions):
            version_context = f"{context}.versions[{version_index}]"
            if not isinstance(version, dict):
                fail(f"{version_context} must be an object")
            version_id = _non_empty_string(version, "version_id", version_context)
            is_latest = version_index == len(versions) - 1
            if version_id in seen_version_ids:
                fail(f"{version_context} duplicate version_id: {version_id}")
            seen_version_ids.add(version_id)
            supersedes = version.get("supersedes_version_id")
            if version_index == 0:
                if supersedes not in (None, ""):
                    fail(f"{version_context} first version cannot supersede another version")
            elif supersedes != prior_version_id:
                fail(f"{version_context} must supersede the immediately prior version")
            input_keys = _string_array(
                version.get("input_keys"), f"{version_context}.input_keys"
            )
            if len(input_keys) != len(set(input_keys)):
                fail(f"{version_context}.input_keys contains duplicates")
            source_batches: set[str] = set()
            available_times: list[datetime] = []
            for input_key in input_keys:
                expected = expected_inputs.get(input_key)
                if expected is None:
                    fail(f"{version_context} references unknown input key: {input_key}")
                if expected["symbol"] != symbol:
                    fail(f"{version_context} input {input_key} belongs to another symbol")
                if input_key in assigned_inputs:
                    fail(f"input key assigned more than once: {input_key}")
                assigned_inputs.add(input_key)
                meta = source_meta[expected["source_id"]]
                source_batches.add(str(meta["batch_id"]))
                available_times.append(meta["available_at"])
            if len(source_batches) != 1:
                fail(f"{version_context} must contain inputs from exactly one batch")
            batch_id = _non_empty_string(version, "batch_id", version_context)
            if source_batches != {batch_id}:
                fail(f"{version_context}.batch_id does not match its input sources")
            batch = batches_by_id[batch_id]
            earliest = max([batch["opened"], *available_times])
            if prior_completed is not None:
                earliest = max(earliest, prior_completed)

            screen = require(version, "economic_screen", version_context)
            if not isinstance(screen, dict):
                fail(f"{version_context}.economic_screen must be an object")
            screen_context = f"{version_context}.economic_screen"
            screen_at = _bj_datetime(require(screen, "at_bj", screen_context), f"{screen_context}.at_bj")
            screen_status = require(screen, "status", screen_context)
            if screen_status not in V2_ECONOMIC_STATUSES:
                fail(f"{screen_context}.status is invalid: {screen_status!r}")
            if screen_at < earliest:
                fail(f"{screen_context} predates input availability or prior version")
            _validate_v2_claims(
                screen.get("economic_facts"),
                root,
                f"{screen_context}.economic_facts",
                expected_entity_id=symbol,
                not_after=screen_at,
                json_cache=json_cache,
            )
            _reason(screen, "shareholder_value_path", screen_context)
            _reason(screen, "counter_evidence", screen_context)
            _reason(screen, "research_question", screen_context)
            screen_unresolved = _validate_v2_unresolved_ids(
                screen.get("unresolved_issue_ids"), f"{screen_context}.unresolved_issue_ids"
            )
            version_unresolved = set(screen_unresolved)
            if screen_status == "EVIDENCE_EXIT":
                _non_empty_string(screen, "exit_reason_code", screen_context)
            if is_latest and signals.intersection({"STRONG_CANDIDATE", "EMPLOYEE_RECOMMENDED"}) and screen_status != "ADVANCE":
                fail(f"{version_context} strong/recommended input must advance to substantive comparison")

            resolved_prior = version.get("resolved_prior_issues", [])
            carried_prior = set(
                _string_array(
                    version.get("carried_prior_issue_ids", []),
                    f"{version_context}.carried_prior_issue_ids",
                    allow_empty=True,
                )
            )
            if version_index == 0:
                if resolved_prior not in (None, []) or carried_prior:
                    fail(f"{version_context} first version has no prior issues to resolve")
            else:
                if not isinstance(resolved_prior, list):
                    fail(f"{version_context}.resolved_prior_issues must be an array")
                resolved_ids: set[str] = set()
                for resolution_index, resolution in enumerate(resolved_prior):
                    resolution_context = (
                        f"{version_context}.resolved_prior_issues[{resolution_index}]"
                    )
                    if not isinstance(resolution, dict):
                        fail(f"{resolution_context} must be an object")
                    issue_id = _non_empty_string(resolution, "issue_id", resolution_context)
                    if issue_id in resolved_ids:
                        fail(f"duplicate resolved prior issue id: {issue_id}")
                    resolved_ids.add(issue_id)
                    resolved_at = _bj_datetime(
                        require(resolution, "resolved_at_bj", resolution_context),
                        f"{resolution_context}.resolved_at_bj",
                    )
                    if resolved_at > screen_at:
                        fail(f"{resolution_context} is resolved after the new screen")
                    _reason(resolution, "resolution", resolution_context)
                    _validate_v2_claims(
                        resolution.get("evidence_facts"),
                        root,
                        f"{resolution_context}.evidence_facts",
                        expected_entity_id=symbol,
                        not_after=resolved_at,
                        json_cache=json_cache,
                    )
                if resolved_ids & carried_prior:
                    fail(f"{version_context} prior issues cannot be both resolved and carried")
                if resolved_ids | carried_prior != prior_open_issues:
                    fail(f"{version_context} must resolve or carry every prior unresolved issue")

            deepening = require(version, "evidence_deepening", version_context)
            if not isinstance(deepening, dict):
                fail(f"{version_context}.evidence_deepening must be an object")
            deep_context = f"{version_context}.evidence_deepening"
            deep_status = require(deepening, "status", deep_context)
            if deep_status not in V2_DEEPENING_STATUSES:
                fail(f"{deep_context}.status is invalid: {deep_status!r}")
            deep_at = _bj_datetime(require(deepening, "at_bj", deep_context), f"{deep_context}.at_bj")
            if deep_at < screen_at:
                fail(f"{deep_context} predates economic_screen")
            comparisons = deepening.get("comparisons")
            if screen_status == "ADVANCE":
                if deep_status == "NOT_APPLICABLE_PRIOR_EXIT":
                    fail(f"{deep_context} cannot be not-applicable after ADVANCE")
                _validate_v2_claims(
                    deepening.get("new_evidence"),
                    root,
                    f"{deep_context}.new_evidence",
                    expected_entity_id=symbol,
                    not_after=deep_at,
                    json_cache=json_cache,
                )
                _reason(deepening, "positive_case", deep_context)
                _reason(deepening, "negative_case", deep_context)
                _reason(deepening, "decision_relevance", deep_context)
                if not isinstance(comparisons, list) or not comparisons:
                    fail(f"{deep_context}.comparisons must contain substantive comparison")
                for comparison_index, comparison in enumerate(comparisons):
                    comparison_context = f"{deep_context}.comparisons[{comparison_index}]"
                    comparison_id, fingerprint = _validate_v2_comparison(
                        comparison,
                        root,
                        comparison_context,
                        candidate_id=candidate_id,
                        symbol=symbol,
                        known_candidates=candidate_symbols,
                        earliest_at=screen_at,
                        latest_at=deep_at,
                        json_cache=json_cache,
                    )
                    if comparison_id in comparison_ids:
                        fail(f"duplicate comparison_id: {comparison_id}")
                    comparison_ids.add(comparison_id)
                    prior_owner = comparison_fingerprints.get(fingerprint)
                    if prior_owner is not None and prior_owner != candidate_id:
                        fail(
                            f"{comparison_context} duplicates a filled comparison "
                            f"template already used by {prior_owner}"
                        )
                    comparison_fingerprints[fingerprint] = candidate_id
            elif screen_status == "RESEARCH_PENDING":
                if deep_status != "RESEARCH_PENDING":
                    fail(f"{deep_context} must remain RESEARCH_PENDING")
                if comparisons not in (None, []):
                    fail(f"{deep_context} pending stage cannot contain comparisons")
            else:
                if deep_status != "NOT_APPLICABLE_PRIOR_EXIT":
                    fail(f"{deep_context} must be NOT_APPLICABLE_PRIOR_EXIT")
                if comparisons not in (None, []):
                    fail(f"{deep_context} prior-exit stage cannot contain comparisons")
            if deep_status == "EVIDENCE_EXIT":
                _non_empty_string(deepening, "exit_reason_code", deep_context)
            deep_unresolved = _validate_v2_unresolved_ids(
                deepening.get("unresolved_issue_ids"), f"{deep_context}.unresolved_issue_ids"
            )
            version_unresolved.update(deep_unresolved)

            preliminary = require(version, "preliminary_value_risk", version_context)
            if not isinstance(preliminary, dict):
                fail(f"{version_context}.preliminary_value_risk must be an object")
            range_context = f"{version_context}.preliminary_value_risk"
            range_status = require(preliminary, "status", range_context)
            if range_status not in V2_RANGE_STATUSES:
                fail(f"{range_context}.status is invalid: {range_status!r}")
            range_at = _bj_datetime(require(preliminary, "at_bj", range_context), f"{range_context}.at_bj")
            if range_at < deep_at:
                fail(f"{range_context} predates evidence_deepening")
            if deep_status == "ADVANCE":
                if range_status == "NOT_APPLICABLE_PRIOR_EXIT":
                    fail(f"{range_context} cannot be not-applicable after ADVANCE")
                _validate_v2_preliminary_range(
                    preliminary,
                    root,
                    range_context,
                    asset_type,
                    symbol,
                    range_at,
                    json_cache=json_cache,
                )
            elif deep_status == "RESEARCH_PENDING":
                if range_status != "RESEARCH_PENDING":
                    fail(f"{range_context} must remain RESEARCH_PENDING")
            elif range_status != "NOT_APPLICABLE_PRIOR_EXIT":
                fail(f"{range_context} must be NOT_APPLICABLE_PRIOR_EXIT")
            if range_status == "EVIDENCE_EXIT":
                _non_empty_string(preliminary, "exit_reason_code", range_context)
            range_unresolved = _validate_v2_unresolved_ids(
                preliminary.get("unresolved_issue_ids"), f"{range_context}.unresolved_issue_ids"
            )
            version_unresolved.update(range_unresolved)

            selection = require(version, "research_selection", version_context)
            if not isinstance(selection, dict):
                fail(f"{version_context}.research_selection must be an object")
            selection_context = f"{version_context}.research_selection"
            selection_status = require(selection, "status", selection_context)
            if selection_status not in V2_SELECTION_STATUSES:
                fail(f"{selection_context}.status is invalid: {selection_status!r}")
            selection_at = _bj_datetime(require(selection, "at_bj", selection_context), f"{selection_context}.at_bj")
            if selection_at < range_at:
                fail(f"{selection_context} predates preliminary_value_risk")
            _reason(selection, "reason", selection_context)
            if range_status == "ADVANCE":
                if selection_status in {"NOT_APPLICABLE_PRIOR_EXIT"}:
                    fail(f"{selection_context} cannot be not-applicable after ADVANCE")
                if screening_only and selection_status != "RESEARCH_PENDING":
                    fail(
                        f"{selection_context} must remain RESEARCH_PENDING in a "
                        "pre-DD screening checkpoint"
                    )
            elif range_status == "RESEARCH_PENDING":
                if selection_status != "RESEARCH_PENDING":
                    fail(f"{selection_context} must remain RESEARCH_PENDING")
            elif selection_status != "NOT_APPLICABLE_PRIOR_EXIT":
                fail(f"{selection_context} must be NOT_APPLICABLE_PRIOR_EXIT")
            if selection_status == "EVIDENCE_EXIT":
                _non_empty_string(selection, "exit_reason_code", selection_context)
            selection_unresolved = _validate_v2_unresolved_ids(
                selection.get("unresolved_issue_ids"), f"{selection_context}.unresolved_issue_ids"
            )
            version_unresolved.update(selection_unresolved)

            formal = require(version, "formal_research", version_context)
            if not isinstance(formal, dict):
                fail(f"{version_context}.formal_research must be an object")
            formal_context = f"{version_context}.formal_research"
            formal_status = require(formal, "status", formal_context)
            if formal_status not in V2_FORMAL_STATUSES:
                fail(f"{formal_context}.status is invalid: {formal_status!r}")
            formal_at = _bj_datetime(require(formal, "at_bj", formal_context), f"{formal_context}.at_bj")
            if formal_at < selection_at:
                fail(f"{formal_context} predates research_selection")
            formal_unresolved = _validate_v2_unresolved_ids(
                formal.get("unresolved_issue_ids"), f"{formal_context}.unresolved_issue_ids"
            )
            version_unresolved.update(formal_unresolved)
            if selection_status in {"NEW_DD", "REUSE_MODEL", "RECOVERY_PREEXISTING_DD"}:
                if formal_status != "COMPLETE":
                    fail(f"{formal_context} selected research must be COMPLETE")
                route = selection_status
                if route == "NEW_DD":
                    dd_dispatched = _bj_datetime(
                        require(formal, "dd_dispatched_at_bj", formal_context),
                        f"{formal_context}.dd_dispatched_at_bj",
                    )
                    if dd_dispatched <= selection_at or formal_at < dd_dispatched:
                        fail(f"{formal_context} DD dispatch/receipt time order is invalid")
                    dd_path = _repo_artifact(root, formal.get("dd_artifact"), f"{formal_context} DD")
                    evidence_selected_at, selection_path = _selection_evidence_time(
                        {
                            "selection_ref": selection.get("selection_ref"),
                            "selection_record_pointer": selection.get("selection_record_pointer"),
                        },
                        root,
                        symbol,
                        selection_context,
                        json_cache=json_cache,
                    )
                    if evidence_selected_at != selection_at:
                        fail(f"{selection_context} selection evidence time mismatch")
                    if selection_path == dd_path:
                        fail(f"{selection_context} selection_ref must be separate from DD")
                    task_ref = _repo_artifact(root, selection.get("task_ref"), f"{selection_context} task")
                    if task_ref in {selection_path, dd_path}:
                        fail(f"{selection_context} task_ref must be an independent artifact")
                elif route == "REUSE_MODEL":
                    _repo_artifact(root, formal.get("model_artifact"), f"{formal_context} model")
                    _validate_v2_claims(
                        formal.get("validity_recheck_facts"),
                        root,
                        f"{formal_context}.validity_recheck_facts",
                        expected_entity_id=symbol,
                        not_after=formal_at,
                        json_cache=json_cache,
                    )
                else:
                    if mode != "RECOVERY":
                        fail(f"{formal_context} RECOVERY_PREEXISTING_DD requires RECOVERY")
                    _repo_artifact(root, formal.get("dd_artifact"), f"{formal_context} DD")
            elif selection_status == "RESEARCH_PENDING":
                if formal_status != "RESEARCH_PENDING":
                    fail(f"{formal_context} must remain RESEARCH_PENDING")
            else:
                if formal_status != "NOT_APPLICABLE_EVIDENCE_EXIT":
                    fail(f"{formal_context} must be NOT_APPLICABLE_EVIDENCE_EXIT")

            capital = require(version, "capital_decision", version_context)
            if not isinstance(capital, dict):
                fail(f"{version_context}.capital_decision must be an object")
            capital_context = f"{version_context}.capital_decision"
            capital_status = require(capital, "status", capital_context)
            if capital_status not in V2_CAPITAL_STATUSES:
                fail(f"{capital_context}.status is invalid: {capital_status!r}")
            capital_at = _bj_datetime(require(capital, "at_bj", capital_context), f"{capital_context}.at_bj")
            if capital_at < formal_at or capital_at > batch["completed"]:
                fail(f"{capital_context} time is outside formal research/batch completion")
            _reason(capital, "reason", capital_context)
            if formal_status == "COMPLETE":
                if capital_status not in {"SELECTED", "NOT_SELECTED"}:
                    fail(f"{capital_context} completed research needs a capital decision")
                _repo_artifact(root, capital.get("decision_ref"), f"{capital_context} decision")
            elif formal_status == "RESEARCH_PENDING":
                if capital_status != "RESEARCH_PENDING":
                    fail(f"{capital_context} must remain RESEARCH_PENDING")
            elif capital_status != "EVIDENCE_EXIT":
                fail(f"{capital_context} non-researched candidate must be EVIDENCE_EXIT")

            statuses = {
                screen_status,
                deep_status,
                range_status,
                selection_status,
                formal_status,
                capital_status,
            }
            if (
                is_latest
                and not screening_only
                and statuses.intersection({"RESEARCH_PENDING"})
            ):
                fail(f"{version_context} contains unfinished research and cannot publish COMPLETE")
            prior_open_issues = carried_prior | version_unresolved
            if is_latest:
                all_unresolved_ids.update(prior_open_issues)
            prior_version_id = version_id
            prior_completed = capital_at
        latest_versions[candidate_id] = versions[-1]

    latest_stage_status_counts: dict[str, dict[str, int]] = {}
    for stage_name in (
        "economic_screen",
        "evidence_deepening",
        "preliminary_value_risk",
        "research_selection",
        "formal_research",
        "capital_decision",
    ):
        counts: dict[str, int] = {}
        for version in latest_versions.values():
            status = str(version[stage_name]["status"])
            counts[status] = counts.get(status, 0) + 1
        latest_stage_status_counts[stage_name] = counts
    stage_counts = {
        "economic_screen": len(latest_versions),
        "evidence_deepening": sum(
            version["economic_screen"]["status"] == "ADVANCE"
            for version in latest_versions.values()
        ),
        "preliminary_value_risk": sum(
            version["evidence_deepening"]["status"] == "ADVANCE"
            for version in latest_versions.values()
        ),
        "formal_research": sum(
            version["formal_research"]["status"] == "COMPLETE"
            for version in latest_versions.values()
        ),
        "capital_decision": sum(
            version["capital_decision"]["status"] in {"SELECTED", "NOT_SELECTED"}
            for version in latest_versions.values()
        ),
    }
    for candidate_id, version in latest_versions.items():
        symbol = candidate_symbols[candidate_id]
        selection_status = version["research_selection"]["status"]
        if selection_status in {"NEW_DD", "REUSE_MODEL", "RECOVERY_PREEXISTING_DD"}:
            routed_symbols.setdefault(selection_status, set()).add(symbol)
        else:
            routed_symbols.setdefault("NO_DD", set()).add(symbol)

    if assigned_inputs != set(expected_inputs):
        fail(
            "input candidate coverage mismatch: "
            f"missing={sorted(set(expected_inputs) - assigned_inputs)!r} "
            f"unexpected={sorted(assigned_inputs - set(expected_inputs))!r}"
        )
    for symbol in external_signals:
        if symbol not in candidate_symbols.values():
            fail(f"recommendation source symbol is absent from candidate pool: {symbol}")

    if screening_only:
        for candidate_id, version in latest_versions.items():
            for stage_name in (
                "economic_screen",
                "evidence_deepening",
                "preliminary_value_risk",
            ):
                if version[stage_name]["status"] == "RESEARCH_PENDING":
                    fail(
                        f"{candidate_id}.{stage_name} is unfinished; full-pool "
                        "screening cannot be accepted"
                    )
        audit = require(data, "screening_audit", "root")
        if not isinstance(audit, dict):
            fail("root.screening_audit must be an object")
        audit_at = _bj_datetime(
            require(audit, "at_bj", "screening_audit"),
            "screening_audit.at_bj",
        )
        if audit_at > as_of:
            fail("screening_audit.at_bj cannot be later than root.as_of_bj")
        latest_range_times = [
            _bj_datetime(
                version["preliminary_value_risk"].get("at_bj"),
                f"{candidate_id}.preliminary_value_risk.at_bj",
            )
            for candidate_id, version in latest_versions.items()
        ]
        if latest_range_times and audit_at < max(latest_range_times):
            fail("screening_audit.at_bj must not predate the final screening stage")
        if audit.get("ready_for_dd_selection") is not True:
            fail("screening_audit.ready_for_dd_selection must be true")
        _reason(audit, "why_full_pool_screen_is_complete", "screening_audit")
        open_issue_ids = set(
            _string_array(
                audit.get("open_issue_ids", []),
                "screening_audit.open_issue_ids",
                allow_empty=True,
            )
        )
        if open_issue_ids != all_unresolved_ids:
            fail(
                "screening_audit open issue coverage mismatch: "
                f"missing={sorted(all_unresolved_ids - open_issue_ids)!r} "
                f"unexpected={sorted(open_issue_ids - all_unresolved_ids)!r}"
            )

        exits_by_reason: dict[str, list[str]] = {}
        for candidate_id, version in latest_versions.items():
            exit_code = _v2_exit_code(version)
            if exit_code is not None:
                exits_by_reason.setdefault(exit_code, []).append(candidate_id)
        declared_distribution = require(
            audit, "unadvanced_distribution", "screening_audit"
        )
        if not isinstance(declared_distribution, list):
            fail("screening_audit.unadvanced_distribution must be an array")
        distribution: dict[str, int] = {}
        for index, item in enumerate(declared_distribution):
            context = f"screening_audit.unadvanced_distribution[{index}]"
            if not isinstance(item, dict):
                fail(f"{context} must be an object")
            reason_code = _non_empty_string(item, "exit_reason_code", context)
            count = require(item, "count", context)
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                fail(f"{context}.count must be a non-negative integer")
            if reason_code in distribution:
                fail(f"duplicate screening exit reason distribution: {reason_code}")
            distribution[reason_code] = count
        actual_distribution = {
            reason: len(candidate_ids) for reason, candidate_ids in exits_by_reason.items()
        }
        if distribution != actual_distribution:
            fail(
                "screening_audit unadvanced distribution mismatch: "
                f"expected={actual_distribution!r} actual={distribution!r}"
            )
        if audit.get("reverse_sample_policy") != "SHA256_MIN_PER_EXIT_REASON":
            fail(
                "screening_audit.reverse_sample_policy must be "
                "SHA256_MIN_PER_EXIT_REASON"
            )
        expected_samples = {
            reason: _deterministic_reverse_candidate(
                market_date_value.isoformat(), reason, candidate_ids
            )
            for reason, candidate_ids in exits_by_reason.items()
        }
        reverse_samples = require(audit, "reverse_samples", "screening_audit")
        if not isinstance(reverse_samples, list):
            fail("screening_audit.reverse_samples must be an array")
        actual_samples: dict[str, str] = {}
        for index, sample in enumerate(reverse_samples):
            context = f"screening_audit.reverse_samples[{index}]"
            if not isinstance(sample, dict):
                fail(f"{context} must be an object")
            reason_code = _non_empty_string(sample, "exit_reason_code", context)
            candidate_id = _non_empty_string(sample, "candidate_id", context)
            if reason_code in actual_samples:
                fail(f"duplicate screening reverse sample exit reason: {reason_code}")
            actual_samples[reason_code] = candidate_id
            reviewed_at = _bj_datetime(
                require(sample, "reviewed_at_bj", context),
                f"{context}.reviewed_at_bj",
            )
            candidate_version = latest_versions.get(candidate_id)
            if candidate_version is None:
                fail(f"{context} references unknown candidate_id: {candidate_id}")
            exit_at = _v2_exit_time(candidate_version)
            if exit_at is None or reviewed_at < exit_at or reviewed_at > audit_at:
                fail(
                    f"{context}.reviewed_at_bj must be after exit and not after "
                    "screening audit"
                )
            _validate_v2_claims(
                sample.get("evidence_facts"),
                root,
                f"{context}.evidence_facts",
                expected_entity_id=candidate_symbols.get(candidate_id, "__UNKNOWN__"),
                not_after=reviewed_at,
                json_cache=json_cache,
            )
            finding = require(sample, "finding", context)
            if finding == "REOPEN_POTENTIAL":
                fail(
                    f"{context} found potential and must reopen the candidate "
                    "before DD selection"
                )
            if finding != "CONFIRMED_EVIDENCE_EXIT":
                fail(f"{context}.finding is invalid: {finding!r}")
            _reason(sample, "reason", context)
        if actual_samples != expected_samples:
            fail(
                "screening_audit deterministic reverse samples mismatch: "
                f"expected={expected_samples!r} actual={actual_samples!r}"
            )

        unique_symbols = set(candidate_symbols.values())
        return {
            "status": "PASS",
            "schema_version": FUNNEL_SUBSTANCE_SCHEMA_VERSION,
            "validation_scope": "SCREENING",
            "market_date": market_date_value.isoformat(),
            "mode": mode,
            "as_of_bj": as_of.isoformat(),
            "input_source_count": len(source_meta),
            "input_observation_count": len(expected_inputs),
            "input_candidate_count": len(unique_symbols),
            "recommendation_source_count": len(recommendation_source_ids),
            "context_source_count": len(context_sources),
            "externally_signaled_symbol_count": len(external_signals),
            "batch_count": len(batches_by_id),
            "stage_counts": stage_counts,
            "latest_stage_status_counts": latest_stage_status_counts,
            "exit_distribution": actual_distribution,
            "reverse_sample_count": len(expected_samples),
            "open_issue_count": len(open_issue_ids),
        }

    stop_audit = require(data, "stop_audit", "root")
    if not isinstance(stop_audit, dict):
        fail("root.stop_audit must be an object")
    stop_at = _bj_datetime(require(stop_audit, "at_bj", "stop_audit"), "stop_audit.at_bj")
    if stop_at > as_of:
        fail("stop_audit.at_bj cannot be later than root.as_of_bj")
    latest_capital_times = [
        _bj_datetime(
            version["capital_decision"].get("at_bj"),
            f"{candidate_id}.capital_decision.at_bj",
        )
        for candidate_id, version in latest_versions.items()
    ]
    if latest_capital_times and stop_at < max(latest_capital_times):
        fail("stop_audit.at_bj must not predate the final candidate stage")
    if stop_audit.get("can_stop") is not True:
        fail("stop_audit.can_stop must be true for a complete publication")
    _reason(stop_audit, "why_stopping_is_valid", "stop_audit")

    unresolved_items = require(stop_audit, "unresolved_items", "stop_audit")
    if not isinstance(unresolved_items, list):
        fail("stop_audit.unresolved_items must be an array")
    declared_unresolved: set[str] = set()
    for index, item in enumerate(unresolved_items):
        context = f"stop_audit.unresolved_items[{index}]"
        if not isinstance(item, dict):
            fail(f"{context} must be an object")
        issue_id = _non_empty_string(item, "issue_id", context)
        if issue_id in declared_unresolved:
            fail(f"duplicate unresolved issue id: {issue_id}")
        declared_unresolved.add(issue_id)
        candidate_id = _non_empty_string(item, "candidate_id", context)
        if candidate_id not in candidate_symbols:
            fail(f"{context} references unknown candidate_id: {candidate_id}")
        _reason(item, "issue", context)
        _reason(item, "favorable_boundary", context)
        _reason(item, "adverse_boundary", context)
        if not isinstance(item.get("could_change_capital_choice"), bool):
            fail(f"{context}.could_change_capital_choice must be boolean")
        if item["could_change_capital_choice"]:
            fail(f"{context} could still change capital choice; screening cannot stop")
        _validate_v2_claims(
            item.get("evidence_facts"),
            root,
            f"{context}.evidence_facts",
            expected_entity_id=candidate_symbols[candidate_id],
            not_after=stop_at,
            json_cache=json_cache,
        )
        _repo_artifact(
            root,
            item.get("capital_comparison_ref"),
            f"{context} capital comparison",
        )
        _reason(item, "impact_basis", context)
        _non_empty_string(item, "owner", context)
        next_fetch = require(item, "next_fetch", context)
        if not isinstance(next_fetch, dict):
            fail(f"{context}.next_fetch must be an object")
        _bj_datetime(require(next_fetch, "at_bj", f"{context}.next_fetch"), f"{context}.next_fetch.at_bj")
        _reason(next_fetch, "action", f"{context}.next_fetch")
    if declared_unresolved != all_unresolved_ids:
        fail(
            "stop_audit unresolved issue coverage mismatch: "
            f"missing={sorted(all_unresolved_ids - declared_unresolved)!r} "
            f"unexpected={sorted(declared_unresolved - all_unresolved_ids)!r}"
        )

    exits_by_reason: dict[str, list[str]] = {}
    for candidate_id, version in latest_versions.items():
        exit_code = _v2_exit_code(version)
        if exit_code is not None:
            exits_by_reason.setdefault(exit_code, []).append(candidate_id)
    declared_distribution = require(stop_audit, "unadvanced_distribution", "stop_audit")
    if not isinstance(declared_distribution, list):
        fail("stop_audit.unadvanced_distribution must be an array")
    distribution: dict[str, int] = {}
    for index, item in enumerate(declared_distribution):
        context = f"stop_audit.unadvanced_distribution[{index}]"
        if not isinstance(item, dict):
            fail(f"{context} must be an object")
        reason_code = _non_empty_string(item, "exit_reason_code", context)
        count = require(item, "count", context)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            fail(f"{context}.count must be a non-negative integer")
        if reason_code in distribution:
            fail(f"duplicate exit reason distribution: {reason_code}")
        distribution[reason_code] = count
    actual_distribution = {
        reason: len(candidate_ids) for reason, candidate_ids in exits_by_reason.items()
    }
    if distribution != actual_distribution:
        fail(
            "stop_audit unadvanced distribution mismatch: "
            f"expected={actual_distribution!r} actual={distribution!r}"
        )
    if stop_audit.get("reverse_sample_policy") != "SHA256_MIN_PER_EXIT_REASON":
        fail("stop_audit.reverse_sample_policy must be SHA256_MIN_PER_EXIT_REASON")
    expected_samples = {
        reason: _deterministic_reverse_candidate(
            market_date_value.isoformat(), reason, candidate_ids
        )
        for reason, candidate_ids in exits_by_reason.items()
    }
    reverse_samples = require(stop_audit, "reverse_samples", "stop_audit")
    if not isinstance(reverse_samples, list):
        fail("stop_audit.reverse_samples must be an array")
    actual_samples: dict[str, str] = {}
    for index, sample in enumerate(reverse_samples):
        context = f"stop_audit.reverse_samples[{index}]"
        if not isinstance(sample, dict):
            fail(f"{context} must be an object")
        reason_code = _non_empty_string(sample, "exit_reason_code", context)
        candidate_id = _non_empty_string(sample, "candidate_id", context)
        if reason_code in actual_samples:
            fail(f"duplicate reverse sample exit reason: {reason_code}")
        actual_samples[reason_code] = candidate_id
        reviewed_at = _bj_datetime(
            require(sample, "reviewed_at_bj", context), f"{context}.reviewed_at_bj"
        )
        candidate_version = latest_versions.get(candidate_id)
        if candidate_version is None:
            fail(f"{context} references unknown candidate_id: {candidate_id}")
        exit_at = _v2_exit_time(candidate_version)
        if exit_at is None or reviewed_at < exit_at or reviewed_at > stop_at:
            fail(f"{context}.reviewed_at_bj must be after exit and not after stop audit")
        _validate_v2_claims(
            sample.get("evidence_facts"),
            root,
            f"{context}.evidence_facts",
            expected_entity_id=candidate_symbols.get(candidate_id, "__UNKNOWN__"),
            not_after=reviewed_at,
            json_cache=json_cache,
        )
        finding = require(sample, "finding", context)
        if finding == "REOPEN_POTENTIAL":
            fail(f"{context} found potential and must reopen the candidate before stopping")
        if finding != "CONFIRMED_EVIDENCE_EXIT":
            fail(f"{context}.finding is invalid: {finding!r}")
        _reason(sample, "reason", context)
    if actual_samples != expected_samples:
        fail(
            "stop_audit deterministic reverse samples mismatch: "
            f"expected={expected_samples!r} actual={actual_samples!r}"
        )

    unique_symbols = set(candidate_symbols.values())
    return {
        "status": "PASS",
        "schema_version": FUNNEL_SUBSTANCE_SCHEMA_VERSION,
        "market_date": market_date_value.isoformat(),
        "mode": mode,
        "as_of_bj": as_of.isoformat(),
        "input_source_count": len(source_meta),
        "input_observation_count": len(expected_inputs),
        "input_candidate_count": len(unique_symbols),
        "recommendation_source_count": len(recommendation_source_ids),
        "context_source_count": len(context_sources),
        "externally_signaled_symbol_count": len(external_signals),
        "batch_count": len(batches_by_id),
        "stage_counts": stage_counts,
        "latest_stage_status_counts": latest_stage_status_counts,
        "exit_distribution": actual_distribution,
        "reverse_sample_count": len(expected_samples),
        "unresolved_issue_count": len(declared_unresolved),
        "routed_symbols": {
            route: sorted(symbols) for route, symbols in routed_symbols.items()
        },
    }


def _light_binding(
    root: Path,
    value: Any,
    context: str,
    *,
    json_only: bool = False,
) -> Path:
    if not isinstance(value, dict):
        fail(f"{context} must be an artifact binding object")
    ref = _non_empty_string(value, "ref", context)
    declared = _non_empty_string(value, "sha256", context).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", declared):
        fail(f"{context}.sha256 must be a lowercase SHA-256 digest")
    path = _repo_artifact(root, ref, context, json_only=json_only)
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != declared:
        fail(f"{context} hash mismatch")
    return path


def _light_symbol_digest(symbols: set[str]) -> str:
    payload = json.dumps(sorted(symbols), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _light_reason_counts(value: Any, context: str, expected: int) -> dict[str, int]:
    if not isinstance(value, dict):
        fail(f"{context} must be an object")
    normalized: dict[str, int] = {}
    for key, count in value.items():
        if not isinstance(key, str) or not key.strip():
            fail(f"{context} keys must be non-empty reason codes")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            fail(f"{context}.{key} must be a non-negative integer")
        if count:
            normalized[key.strip()] = count
    if sum(normalized.values()) != expected:
        fail(f"{context} total must equal excluded_count={expected}")
    return normalized


def _light_task_contract(value: Any, context: str, symbol: str) -> None:
    if not isinstance(value, dict):
        fail(f"{context} must be an object")
    role = _non_empty_string(value, "role", context)
    if role not in {"analyst", "inquiry-team"}:
        fail(f"{context}.role must be analyst or inquiry-team")
    if _string_array(value.get("scope_symbols"), f"{context}.scope_symbols") != [symbol]:
        fail(f"{context}.scope_symbols must contain exactly {symbol}")
    _string_array(value.get("upstream_inputs"), f"{context}.upstream_inputs")
    _non_empty_string(value, "falsifiable_question", context)
    _bj_datetime(value.get("price_as_of_bj"), f"{context}.price_as_of_bj")
    _bj_datetime(value.get("fact_cutoff_bj"), f"{context}.fact_cutoff_bj")
    _string_array(value.get("required_files"), f"{context}.required_files")
    _string_array(value.get("write_scope"), f"{context}.write_scope")
    _string_array(value.get("forbidden_paths"), f"{context}.forbidden_paths")
    _non_empty_string(value, "delivery_standard", context)
    _non_empty_string(value, "validation_requirements", context)
    if value.get("cio_final_authority") is not True:
        fail(f"{context}.cio_final_authority must be true")


def _light_dispatch(
    root: Path,
    value: Any,
    context: str,
    *,
    symbol: str,
    role: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        fail(f"{context} must be an object")
    if value.get("agent_type") != role:
        fail(f"{context}.agent_type must be {role}")
    if value.get("fork_turns") != "none":
        fail(f"{context}.fork_turns must be none")
    task_name = _non_empty_string(value, "task_name", context)
    tree_path = _non_empty_string(value, "tree_path", context)
    if not tree_path.startswith("/root/") or tree_path == "/root/":
        fail(f"{context}.tree_path must identify a child in the current CIO tree")
    if tree_path.rsplit("/", 1)[-1] != task_name:
        fail(f"{context}.tree_path must end with task_name")
    if _string_array(value.get("scope_symbols"), f"{context}.scope_symbols") != [symbol]:
        fail(f"{context}.scope_symbols must contain exactly {symbol}")
    task = value.get("task")
    _light_binding(root, task, f"{context}.task")
    contract = value.get("task_contract")
    _light_task_contract(contract, f"{context}.task_contract", symbol)
    if contract.get("role") != role:
        fail(f"{context}.task_contract.role must equal {role}")
    dispatched_at = _bj_datetime(value.get("dispatched_at_bj"), f"{context}.dispatched_at_bj")
    return {
        "task_name": task_name,
        "tree_path": tree_path,
        "task": task,
        "dispatched_at_bj": dispatched_at,
    }


def _light_eligibility(
    data: dict[str, Any],
    root: Path,
    candidate_symbols: set[str],
    as_of: datetime,
) -> tuple[set[str], str]:
    eligibility = require(data, "eligibility", "root")
    if not isinstance(eligibility, dict):
        fail("root.eligibility must be an object")
    policy_ref = _non_empty_string(eligibility, "policy_ref", "root.eligibility")
    _repo_artifact(root, policy_ref, "eligibility policy")
    artifact = _light_binding(
        root,
        eligibility.get("artifact"),
        "root.eligibility.artifact",
        json_only=True,
    )
    assessed_at = _bj_datetime(
        eligibility.get("assessed_at_bj"), "root.eligibility.assessed_at_bj"
    )
    if assessed_at > as_of:
        fail("root.eligibility.assessed_at_bj cannot be later than root.as_of_bj")
    document = _load_json_file(artifact, "eligibility artifact")
    records_pointer = _non_empty_string(
        eligibility, "records_pointer", "root.eligibility"
    )
    records = _json_pointer(document, records_pointer, "root.eligibility.records_pointer")
    symbol_pointer = _non_empty_string(
        eligibility, "symbol_pointer", "root.eligibility"
    )
    st_pointer = _non_empty_string(eligibility, "st_pointer", "root.eligibility")
    assessed: dict[str, bool] = {}
    for pointer, record in _record_pointers(records_pointer, records, "eligibility"):
        symbol = _json_pointer(record, symbol_pointer, f"eligibility record {pointer}.symbol")
        is_st = _json_pointer(record, st_pointer, f"eligibility record {pointer}.is_st")
        if not isinstance(symbol, str) or not symbol.strip():
            fail(f"eligibility record {pointer} symbol must be non-empty")
        symbol = symbol.strip().upper()
        if not isinstance(is_st, bool):
            fail(f"eligibility record {pointer} ST flag must be boolean")
        if symbol in assessed:
            fail(f"duplicate eligibility symbol: {symbol}")
        assessed[symbol] = is_st
    if set(assessed) != candidate_symbols:
        missing = sorted(candidate_symbols - set(assessed))
        extra = sorted(set(assessed) - candidate_symbols)
        fail(f"eligibility coverage mismatch: missing={missing} extra={extra}")
    return {symbol for symbol, is_st in assessed.items() if is_st}, policy_ref


def _dynamic_reason(mapping: dict[str, Any], key: str, context: str) -> str:
    value = _reason(mapping, key, context)
    if _CAPACITY_EXIT.search(value):
        fail(f"{context}.{key} cannot use quota, employee capacity, or time capacity as a research exit")
    return value


def _dynamic_dd_qualifications(
    data: dict[str, Any],
    *,
    root: Path,
    deepened_symbols: set[str],
) -> tuple[set[str], dict[str, set[str]], dict[str, int]] | None:
    """Recompute the formal-research universe from per-security qualifications.

    Old, already-published v3 artifacts have no qualification schema and remain
    readable.  New phase runs bind this nested schema explicitly and cannot
    choose a DD count through a top-N list, quota, or staffing constraint.
    """

    schema = data.get("qualification_schema_version")
    if schema is None:
        return None
    if schema != DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION:
        fail(
            "root.qualification_schema_version must be "
            f"{DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION}"
        )
    records = require(data, "dd_qualification_records", "root")
    if not isinstance(records, list):
        fail("root.dd_qualification_records must be an array")
    by_symbol: dict[str, dict[str, Any]] = {}
    route_symbols: dict[str, set[str]] = {
        "NEW_DD": set(),
        "REUSE_MODEL": set(),
    }
    exit_codes: Counter[str] = Counter()
    for index, record in enumerate(records):
        context = f"root.dd_qualification_records[{index}]"
        if not isinstance(record, dict):
            fail(f"{context} must be an object")
        symbol = _non_empty_string(record, "symbol", context).upper()
        if symbol in by_symbol:
            fail(f"duplicate DD qualification symbol: {symbol}")
        by_symbol[symbol] = record

        mispricing = require(record, "mispricing_evidence", context)
        if not isinstance(mispricing, dict):
            fail(f"{context}.mispricing_evidence must be an object")
        mispricing_status = require(mispricing, "status", f"{context}.mispricing_evidence")
        if mispricing_status not in {"PRESENT", "NOT_ESTABLISHED"}:
            fail(f"{context}.mispricing_evidence.status is invalid")
        _dynamic_reason(mispricing, "reason", f"{context}.mispricing_evidence")
        source_refs = _string_array(
            mispricing.get("source_refs"),
            f"{context}.mispricing_evidence.source_refs",
        )
        for ref in source_refs:
            _repo_artifact(root, ref, f"{context}.mispricing_evidence.source_refs")

        _dynamic_reason(record, "falsifiable_question", context)

        decision = require(record, "decision_value", context)
        if not isinstance(decision, dict):
            fail(f"{context}.decision_value must be an object")
        decision_status = require(decision, "status", f"{context}.decision_value")
        if decision_status not in {"MATERIAL", "IMMATERIAL"}:
            fail(f"{context}.decision_value.status is invalid")
        _dynamic_reason(decision, "reason", f"{context}.decision_value")

        sufficiency = require(record, "evidence_sufficiency", context)
        if not isinstance(sufficiency, dict):
            fail(f"{context}.evidence_sufficiency must be an object")
        sufficiency_status = require(
            sufficiency, "status", f"{context}.evidence_sufficiency"
        )
        if sufficiency_status not in {"SUFFICIENT", "INSUFFICIENT"}:
            fail(f"{context}.evidence_sufficiency.status is invalid")
        _dynamic_reason(sufficiency, "reason", f"{context}.evidence_sufficiency")

        non_duplication = require(record, "non_duplication", context)
        if not isinstance(non_duplication, dict):
            fail(f"{context}.non_duplication must be an object")
        non_duplication_status = require(
            non_duplication, "status", f"{context}.non_duplication"
        )
        if non_duplication_status not in {"DISTINCT", "DUPLICATE"}:
            fail(f"{context}.non_duplication.status is invalid")
        compared = {
            value.upper()
            for value in _string_array(
                non_duplication.get("compared_symbols"),
                f"{context}.non_duplication.compared_symbols",
                allow_empty=True,
            )
        }
        if symbol in compared:
            fail(f"{context}.non_duplication cannot compare a security with itself")
        if not compared.issubset(deepened_symbols):
            fail(f"{context}.non_duplication references a symbol outside the deepened set")
        if non_duplication_status == "DUPLICATE" and not compared:
            fail(f"{context}.non_duplication DUPLICATE requires compared_symbols")
        _dynamic_reason(non_duplication, "reason", f"{context}.non_duplication")

        existing_model_status = require(record, "existing_model_status", context)
        if existing_model_status not in DYNAMIC_EXISTING_MODEL_STATUSES:
            fail(f"{context}.existing_model_status is invalid")
        qualifies = (
            mispricing_status == "PRESENT"
            and decision_status == "MATERIAL"
            and sufficiency_status == "SUFFICIENT"
            and non_duplication_status == "DISTINCT"
        )
        dd_required = require(record, "dd_required", context)
        formal_required = require(record, "formal_research_required", context)
        if not isinstance(dd_required, bool) or not isinstance(formal_required, bool):
            fail(f"{context}.dd_required and formal_research_required must be boolean")
        if dd_required != qualifies or formal_required != qualifies:
            fail(
                f"{context} formal research flags differ from the validator-recomputed qualification"
            )

        expected_route = "NO_FORMAL_RESEARCH"
        if qualifies:
            expected_route = {
                "NONE": "NEW_FRESH_DD",
                "VALID_REPRICE_REQUIRED": "VALID_MODEL_REPRICE",
                "CURRENT_FRESH": "CURRENT_FRESH_DD",
            }[existing_model_status]
        route = require(record, "formal_research_route", context)
        if route not in DYNAMIC_FORMAL_RESEARCH_ROUTES or route != expected_route:
            fail(
                f"{context}.formal_research_route differs from the validator-recomputed route: "
                f"expected={expected_route!r} actual={route!r}"
            )
        new_fresh = require(record, "new_fresh_dd_required", context)
        reprice = require(record, "valid_model_reprice_required", context)
        if not isinstance(new_fresh, bool) or not isinstance(reprice, bool):
            fail(f"{context} route requirement flags must be boolean")
        if new_fresh != (route == "NEW_FRESH_DD"):
            fail(f"{context}.new_fresh_dd_required differs from the recomputed route")
        if reprice != (route == "VALID_MODEL_REPRICE"):
            fail(f"{context}.valid_model_reprice_required differs from the recomputed route")

        reason_code = _non_empty_string(record, "terminal_reason_code", context)
        terminal_reason = _dynamic_reason(record, "terminal_reason", context)
        if qualifies:
            if reason_code != route:
                fail(f"{context}.terminal_reason_code must equal the required formal route")
            route_symbols["NEW_DD" if route == "NEW_FRESH_DD" else "REUSE_MODEL"].add(
                symbol
            )
        else:
            if reason_code in DYNAMIC_FORMAL_RESEARCH_ROUTES - {"NO_FORMAL_RESEARCH"}:
                fail(f"{context}.terminal_reason_code cannot declare a formal route")
            if _CAPACITY_EXIT.search(reason_code) or _CAPACITY_EXIT.search(terminal_reason):
                fail(f"{context} cannot exit because of quota or employee capacity")
            exit_codes[reason_code] += 1

    if set(by_symbol) != deepened_symbols:
        fail(
            "root.dd_qualification_records must exactly cover the evidence-deepening "
            f"candidate set: missing={sorted(deepened_symbols - set(by_symbol))} "
            f"extra={sorted(set(by_symbol) - deepened_symbols)}"
        )
    required = {
        symbol
        for symbol, record in by_symbol.items()
        if record.get("formal_research_required") is True
    }
    return required, route_symbols, dict(exit_codes)


def _source_neutral_review(
    data: dict[str, Any],
    *,
    root: Path,
    market_date_value: date,
    locked_at: datetime,
    as_of: datetime,
    source_rows: dict[str, tuple[str, str, str, dict[str, Any]]],
    stage_advances: dict[str, set[str]],
    stages: dict[str, Any],
) -> dict[str, Any] | None:
    """Recompute the two screening stages from source-neutral economic comparisons.

    Values and economic claims remain CIO evidence; the gate verifies provenance,
    chronology, arithmetic, source-stratified conservation and list independence.
    """

    if market_date_value < SOURCE_NEUTRAL_REVIEW_START_DATE:
        return None
    contract = require(data, "source_neutral_review", "root")
    path = _light_binding(root, contract, "root.source_neutral_review", json_only=True)
    review = _load_json_file(path, "source-neutral review")
    if not isinstance(review, dict) or review.get("schema_version") != SOURCE_NEUTRAL_REVIEW_SCHEMA:
        fail(f"source-neutral review schema_version must be {SOURCE_NEUTRAL_REVIEW_SCHEMA}")
    reviewed_at = _bj_datetime(review.get("reviewed_at_bj"), "source-neutral review.reviewed_at_bj")
    first_completed = _bj_datetime(
        stages["economic_screen"].get("completed_at_bj"),
        "root.stages.economic_screen.completed_at_bj",
    )
    second_completed = _bj_datetime(
        stages["evidence_deepening"].get("completed_at_bj"),
        "root.stages.evidence_deepening.completed_at_bj",
    )
    assessed = review.get("stage_assessed_at_bj")
    if not isinstance(assessed, dict) or set(assessed) != set(SOURCE_REVIEW_STAGES):
        fail("source-neutral review.stage_assessed_at_bj must cover both screening stages")
    first_assessed = _bj_datetime(
        assessed["economic_screen"],
        "source-neutral review.stage_assessed_at_bj.economic_screen",
    )
    second_assessed = _bj_datetime(
        assessed["evidence_deepening"],
        "source-neutral review.stage_assessed_at_bj.evidence_deepening",
    )
    assessed_times = {
        "economic_screen": first_assessed,
        "evidence_deepening": second_assessed,
    }
    if not (
        locked_at <= first_assessed <= first_completed
        <= second_assessed <= reviewed_at <= second_completed <= as_of
    ):
        fail("source-neutral review stage assessment times violate the screening sequence")

    rules = review.get("rules")
    if not isinstance(rules, list) or not rules:
        fail("source-neutral review.rules must be a non-empty array")
    by_rule: dict[str, dict[str, Any]] = {}
    stage_rule_counts: Counter[str] = Counter()
    for index, rule in enumerate(rules):
        context = f"source-neutral review.rules[{index}]"
        if not isinstance(rule, dict):
            fail(f"{context} must be an object")
        allowed_rule_fields = {
            "rule_id", "stage", "metric", "unit", "direction", "minimum_edge",
            "economic_hypothesis", "shareholder_channel",
        }
        if set(rule) != allowed_rule_fields:
            fail(f"{context} cannot contain symbol selectors or undeclared rule fields")
        rule_id = _non_empty_string(rule, "rule_id", context)
        stage = _non_empty_string(rule, "stage", context)
        if rule_id in by_rule or stage not in SOURCE_REVIEW_STAGES:
            fail(f"{context} has duplicate rule_id or invalid stage")
        metric = _non_empty_string(rule, "metric", context)
        unit = _non_empty_string(rule, "unit", context)
        hypothesis = _reason(rule, "economic_hypothesis", context)
        channel = _non_empty_string(rule, "shareholder_channel", context)
        if _NON_ECONOMIC_METRIC.search(metric) or _SOURCE_DISCRIMINATOR.search(
            " ".join((rule_id, metric, unit, hypothesis, channel))
        ) or re.search(r"\b\d{6}\.(?:SZ|SH|BJ)\b", rule_id, re.I):
            fail(f"{context} cannot use source identity, rank or quota as an economic rule")
        direction = rule.get("direction")
        if direction not in {"HIGHER", "LOWER"}:
            fail(f"{context}.direction must be HIGHER or LOWER")
        floor = rule.get("minimum_edge")
        if isinstance(floor, bool) or not isinstance(floor, (int, float)) or not math.isfinite(floor) or floor < 0:
            fail(f"{context}.minimum_edge must be a finite non-negative number")
        by_rule[rule_id] = rule
        stage_rule_counts[stage] += 1
    if any(stage_rule_counts[stage] == 0 for stage in SOURCE_REVIEW_STAGES):
        fail("source-neutral review needs economic rules for both screening stages")

    records = review.get("records")
    if not isinstance(records, list):
        fail("source-neutral review.records must be an array")
    by_symbol: dict[str, dict[str, Any]] = {}
    for index, record in enumerate(records):
        context = f"source-neutral review.records[{index}]"
        if not isinstance(record, dict):
            fail(f"{context} must be an object")
        symbol = _non_empty_string(record, "symbol", context).upper()
        if symbol in by_symbol:
            fail(f"duplicate source-neutral review symbol: {symbol}")
        by_symbol[symbol] = record
    if set(by_symbol) != set(source_rows):
        fail("source-neutral review.records must exactly cover the locked candidate union")

    actual_audit: dict[str, dict[str, Any]] = {
        bucket: {"input_count": 0, **{
            stage: {"advanced_count": 0, "exit_count": 0}
            for stage in LIGHT_STAGE_NAMES
        }} for bucket in SOURCE_AUDIT_BUCKETS
    }
    actual_reasons: dict[str, Counter[str]] = {
        stage: Counter() for stage in SOURCE_REVIEW_STAGES
    }
    numeric_comparisons: Counter[str] = Counter()
    missing_bridges: dict[str, Counter[str]] = {
        stage: Counter() for stage in SOURCE_REVIEW_STAGES
    }
    price_anchor_date = market_date_value - timedelta(
        days=max(0, market_date_value.weekday() - 4)
    )
    price_missing_label = f"{price_anchor_date.month}月{price_anchor_date.day}日正式收盘价"
    for symbol, record in by_symbol.items():
        context = f"source-neutral review.records[{symbol}]"
        bucket, source_ref, source_pointer, source_record = source_rows[symbol]
        if record.get("source_bucket") != bucket:
            fail(f"{context}.source_bucket differs from the locked source lineage")
        actual_audit[bucket]["input_count"] += 1
        stage_rows = record.get("stages")
        if not isinstance(stage_rows, dict) or set(stage_rows) != set(SOURCE_REVIEW_STAGES):
            fail(f"{context}.stages must contain both screening stages")
        upstream = True
        for stage in SOURCE_REVIEW_STAGES:
            row = stage_rows[stage]
            row_context = f"{context}.stages.{stage}"
            if not isinstance(row, dict):
                fail(f"{row_context} must be an object")
            status = row.get("status")
            if not upstream:
                if status != "NOT_APPLICABLE" or set(row) != {"status"}:
                    fail(f"{row_context} must be NOT_APPLICABLE after prior exit")
                continue
            allowed_row_fields = {
                "status", "rule_id", "economic_fact", "evidence_ref",
                "evidence_pointer", "fact_pointer", "price_cny", "price_as_of_bj",
                "comparison", "reason_code",
            }
            missing_bridge_fields = {"missing_fields", "owner", "next_fetch"}
            if not allowed_row_fields.issubset(row) or set(row) - allowed_row_fields - missing_bridge_fields:
                fail(f"{row_context} cannot contain preselected symbol lists or undeclared fields")
            rule_id = _non_empty_string(row, "rule_id", row_context)
            rule = by_rule.get(rule_id)
            if rule is None or rule["stage"] != stage:
                fail(f"{row_context}.rule_id does not identify a rule for this stage")
            evidence = _non_empty_string(row, "evidence_ref", row_context)
            if evidence != source_ref or row.get("evidence_pointer") != source_pointer:
                fail(f"{row_context} must bind its exact locked candidate source record")
            null_fact = row.get("economic_fact") is None and row.get("fact_pointer") is None
            if null_fact:
                if status != "EXIT" or row.get("reason_code") != "MISSING_ECONOMIC_BRIDGE":
                    fail(f"{row_context} null fact requires MISSING_ECONOMIC_BRIDGE exit")
                available_fact = any(
                    isinstance(source_record.get(key), str) and source_record[key].strip()
                    for key in ("fact", "economic_hypothesis", "opportunity_thesis", "why_now")
                ) or any(
                    isinstance(item, dict) and (
                        any(isinstance(item.get(key), str) and item[key].strip()
                            for key in ("thesis", "catalyst"))
                        or (
                            isinstance(item.get("fact_anchor"), dict)
                            and isinstance(item["fact_anchor"].get("title"), str)
                            and bool(item["fact_anchor"]["title"].strip())
                            and item["fact_anchor"]["title"].strip().casefold() != "unverified"
                        )
                    )
                    for item in source_record.get("evidence_records", [])
                )
                if available_fact:
                    fail(f"{row_context} cannot use null fact when source has an economic fact")
            else:
                if row.get("economic_fact") is None or row.get("fact_pointer") is None:
                    fail(f"{row_context} economic_fact and fact_pointer must both be null or populated")
                economic_fact = _non_empty_string(row, "economic_fact", row_context)
                fact_pointer = _non_empty_string(row, "fact_pointer", row_context)
                if re.search(
                    r"/(?:sources|source_type|source_id|source_count|specialist_source_count|baseline_candidate)(?:/|$)",
                    fact_pointer,
                ):
                    fail(f"{row_context}.fact_pointer cannot select source identity metadata")
                anchored_fact = _json_pointer(
                    source_record, fact_pointer, f"{row_context}.fact_pointer"
                )
                if not isinstance(anchored_fact, str) or not anchored_fact.strip() or anchored_fact.strip() != economic_fact:
                    fail(f"{row_context}.economic_fact must equal its locked source fact")
            price = row.get("price_cny")
            null_price = price is None and row.get("price_as_of_bj") is None
            if null_price:
                if status != "EXIT" or row.get("reason_code") != "MISSING_ECONOMIC_BRIDGE":
                    fail(f"{row_context} null price requires MISSING_ECONOMIC_BRIDGE exit")
                source_has_close = any(
                    isinstance(item, dict)
                    and (
                        (
                            isinstance(item.get("execution_friction"), dict)
                            and isinstance(item["execution_friction"].get("price_cny"), (int, float))
                            and not isinstance(item["execution_friction"]["price_cny"], bool)
                            and item["execution_friction"]["price_cny"] > 0
                            and str(item["execution_friction"].get("as_of_bj", "")).startswith(
                                price_anchor_date.isoformat()
                            )
                        ) or (
                            isinstance(item.get("current_price"), (int, float))
                            and not isinstance(item["current_price"], bool)
                            and item["current_price"] > 0
                            and str(item.get("price_as_of", "")).startswith(
                                price_anchor_date.isoformat()
                            )
                        )
                    )
                    for item in source_record.get("evidence_records", [])
                )
                if source_has_close:
                    fail(f"{row_context} cannot use null price when locked source has the formal close")
            else:
                if price is None or row.get("price_as_of_bj") is None:
                    fail(f"{row_context}.price_cny and price_as_of_bj must both be null or populated")
                if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
                    fail(f"{row_context}.price_cny must be a positive finite number")
                price_at = _bj_datetime(row.get("price_as_of_bj"), f"{row_context}.price_as_of_bj")
                if price_at > assessed_times[stage]:
                    fail(f"{row_context}.price_as_of_bj exceeds stage assessment time")
            comparison = row.get("comparison")
            if not isinstance(comparison, dict):
                fail(f"{row_context}.comparison must be an object")
            if set(comparison) != {
                "comparator", "candidate_value", "comparator_value", "economic_basis"
            }:
                fail(f"{row_context}.comparison has undeclared fields")
            comparator = _non_empty_string(comparison, "comparator", row_context)
            if _SOURCE_DISCRIMINATOR.search(comparator):
                fail(f"{row_context}.comparison cannot use source identity")
            basis = _reason(comparison, "economic_basis", row_context)
            if _SOURCE_DISCRIMINATOR.search(basis):
                fail(f"{row_context}.comparison.economic_basis cannot use source identity")
            candidate_value = comparison.get("candidate_value")
            comparator_value = comparison.get("comparator_value")
            if candidate_value is None or comparator_value is None:
                if candidate_value is not None or comparator_value is not None:
                    fail(f"{row_context}.comparison must have either two numbers or two nulls")
                if status != "EXIT" or row.get("reason_code") != "MISSING_ECONOMIC_BRIDGE":
                    fail(f"{row_context} null comparison requires MISSING_ECONOMIC_BRIDGE exit")
                missing = _string_array(row.get("missing_fields"), f"{row_context}.missing_fields")
                if any(_SOURCE_DISCRIMINATOR.search(field) for field in missing):
                    fail(f"{row_context}.missing_fields cannot describe source identity")
                if null_fact and "缺可验证经济事实" not in missing:
                    fail(f"{row_context}.missing_fields must identify 缺可验证经济事实")
                if null_price and price_missing_label not in missing:
                    fail(f"{row_context}.missing_fields must identify {price_missing_label}")
                _non_empty_string(row, "owner", row_context)
                next_fetch = row.get("next_fetch")
                if not isinstance(next_fetch, dict) or set(next_fetch) != {"at_bj", "action"}:
                    fail(f"{row_context}.next_fetch must contain at_bj and action")
                next_at = _bj_datetime(next_fetch["at_bj"], f"{row_context}.next_fetch.at_bj")
                if next_at <= reviewed_at:
                    fail(f"{row_context}.next_fetch.at_bj must follow review time")
                _reason(next_fetch, "action", f"{row_context}.next_fetch")
                expected = "EXIT"
                missing_bridges[stage][bucket] += 1
            else:
                if null_fact:
                    fail(f"{row_context} numeric comparison requires an anchored economic fact")
                if null_price:
                    fail(f"{row_context} numeric comparison requires a positive price anchor")
                if set(row) != allowed_row_fields:
                    fail(f"{row_context} numeric comparison cannot carry missing-bridge fields")
                for key, value in (("candidate_value", candidate_value), ("comparator_value", comparator_value)):
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                        fail(f"{row_context}.comparison.{key} must be a finite number")
                gap = candidate_value - comparator_value
                if rule["direction"] == "LOWER":
                    gap = -gap
                expected = "ADVANCE" if gap >= rule["minimum_edge"] else "EXIT"
                numeric_comparisons[stage] += 1
            if status != expected:
                fail(f"{row_context}.status differs from source-neutral economic comparison")
            reason_code = row.get("reason_code")
            if status == "EXIT":
                if not isinstance(reason_code, str) or not reason_code.strip():
                    fail(f"{row_context}.reason_code is required for an economic exit")
                if candidate_value is not None and reason_code == "MISSING_ECONOMIC_BRIDGE":
                    fail(f"{row_context} cannot claim a missing bridge with numeric comparison")
                if _SOURCE_DISCRIMINATOR.search(reason_code) or _CAPACITY_EXIT.search(reason_code):
                    fail(f"{row_context}.reason_code cannot use source identity or capacity")
                actual_reasons[stage][reason_code.strip()] += 1
            elif reason_code not in (None, ""):
                fail(f"{row_context}.reason_code must be empty for an advance")
            if (symbol in stage_advances[stage]) != (status == "ADVANCE"):
                fail(f"{row_context} differs from stages.{stage}.advanced_symbols")
            actual_audit[bucket][stage][
                "advanced_count" if status == "ADVANCE" else "exit_count"
            ] += 1
            upstream = status == "ADVANCE"
        # The formal stage has a separate, per-security qualification gate.
        if symbol in stage_advances["evidence_deepening"]:
            actual_audit[bucket]["formal_selection"][
                "advanced_count" if symbol in stage_advances["formal_selection"] else "exit_count"
            ] += 1

    declared_audit = review.get("source_audit")
    if declared_audit != actual_audit:
        fail("source-neutral review.source_audit does not conserve source-stratified stages")
    for stage in SOURCE_REVIEW_STAGES:
        if sum(actual_audit[bucket][stage]["advanced_count"] + actual_audit[bucket][stage]["exit_count"] for bucket in SOURCE_AUDIT_BUCKETS) and not numeric_comparisons[stage]:
            fail(f"source-neutral review {stage} has no actual economic comparisons")
        if dict(actual_reasons[stage]) != {
            code: count for code, count in stages[stage]["exclusion_reason_counts"].items() if count
        }:
            fail(f"source-neutral review {stage} exit reasons do not match stage distribution")
    return {
        "artifact": _repo_ref(root, path),
        "source_audit": actual_audit,
        "numeric_comparison_counts": dict(numeric_comparisons),
        "missing_bridge_counts": {
            stage: dict(counts) for stage, counts in missing_bridges.items()
        },
        "reviewed_at_bj": reviewed_at.isoformat(),
    }


def _validate_funnel_v3(
    data: dict[str, Any],
    *,
    root: Path,
    market_date_value: date,
    as_of: datetime,
    mode: str,
    validation_scope: str = "PUBLICATION",
) -> dict[str, Any]:
    """Validate the compact post-v2 funnel without per-excluded prose."""

    if validation_scope not in {"PUBLICATION", "SCREENING"}:
        fail(f"unsupported v3 validation_scope: {validation_scope!r}")
    input_lock = require(data, "input_lock", "root")
    if not isinstance(input_lock, dict):
        fail("root.input_lock must be an object")
    locked_at = _bj_datetime(input_lock.get("locked_at_bj"), "root.input_lock.locked_at_bj")
    if locked_at > as_of:
        fail("root.input_lock.locked_at_bj cannot be later than root.as_of_bj")
    sources = require(input_lock, "sources", "root.input_lock")
    if not isinstance(sources, list) or not sources:
        fail("root.input_lock.sources must be a non-empty array")
    seen_source_kinds: set[str] = set()
    candidate_symbols: set[str] = set()
    source_rows: dict[str, tuple[str, str, str, dict[str, Any]]] = {}
    source_ids: set[str] = set()
    for index, source in enumerate(sources):
        context = f"root.input_lock.sources[{index}]"
        if not isinstance(source, dict):
            fail(f"{context} must be an object")
        source_id = _non_empty_string(source, "source_id", context)
        if source_id in source_ids:
            fail(f"duplicate light source_id: {source_id}")
        source_ids.add(source_id)
        source_kind = _non_empty_string(source, "source_kind", context)
        if source_kind not in LIGHT_SOURCE_PATHS:
            fail(f"{context}.source_kind is not an approved opportunity source")
        if source_kind in seen_source_kinds:
            fail(f"duplicate light source_kind: {source_kind}")
        seen_source_kinds.add(source_kind)
        binding = source.get("artifact")
        artifact = _light_binding(root, binding, f"{context}.artifact", json_only=True)
        if _repo_ref(root, artifact).casefold() != LIGHT_SOURCE_PATHS[source_kind].casefold():
            fail(f"{context} {source_kind} must bind {LIGHT_SOURCE_PATHS[source_kind]}")
        source_for_records = {
            "source_id": source_id,
            "artifact": binding["ref"],
            "records_pointer": source.get("records_pointer"),
            "key_pointer": source.get("key_pointer"),
            "symbol_pointer": source.get("symbol_pointer"),
        }
        _, records = _load_record_source(source_for_records, root, context, require_batch=False)
        candidate_symbols.update(record["symbol"].upper() for record in records)
        if market_date_value >= SOURCE_NEUTRAL_REVIEW_START_DATE:
            document = _load_json_file(artifact, context)
            for parsed in records:
                symbol = parsed["symbol"].upper()
                if symbol in source_rows:
                    fail(f"source-neutral review requires one locked source record per symbol: {symbol}")
                source_record = _json_pointer(
                    document, parsed["source_record_pointer"], context
                )
                if not isinstance(source_record, dict):
                    fail(f"{context} source record must be an object")
                if source_kind == "ETF_SCOUT":
                    bucket = "ETF_SCOUT"
                else:
                    baseline = source_record.get("baseline_candidate")
                    specialist_count = source_record.get("specialist_source_count")
                    if not isinstance(baseline, bool) or (
                        isinstance(specialist_count, bool)
                        or not isinstance(specialist_count, int)
                        or specialist_count < 0
                    ):
                        fail(f"{context} needs auditable baseline and specialist lineage")
                    bucket = (
                        "SCOUT0_AND_SECTOR" if baseline and specialist_count
                        else "SCOUT0_ONLY" if baseline
                        else "SECTOR_ONLY" if specialist_count
                        else ""
                    )
                    if not bucket:
                        fail(f"{context} has no recognized Scout lineage")
                source_rows[symbol] = (
                    bucket, binding["ref"], parsed["source_record_pointer"], source_record
                )
    if "SCOUT_UNION" not in seen_source_kinds:
        fail("root.input_lock.sources must include SCOUT_UNION")
    declared_count = require(input_lock, "candidate_count", "root.input_lock")
    if declared_count != len(candidate_symbols):
        fail(
            "root.input_lock.candidate_count does not match the locked source union: "
            f"declared={declared_count!r} actual={len(candidate_symbols)}"
        )
    declared_digest = _non_empty_string(
        input_lock, "candidate_symbols_sha256", "root.input_lock"
    ).lower()
    actual_digest = _light_symbol_digest(candidate_symbols)
    if declared_digest != actual_digest:
        fail("root.input_lock.candidate_symbols_sha256 mismatch")

    st_symbols, policy_ref = _light_eligibility(data, root, candidate_symbols, as_of)
    hard_exclusions = require(data, "hard_exclusions", "root")
    if not isinstance(hard_exclusions, list):
        fail("root.hard_exclusions must be an array")
    declared_st: set[str] = set()
    for index, item in enumerate(hard_exclusions):
        context = f"root.hard_exclusions[{index}]"
        if not isinstance(item, dict):
            fail(f"{context} must be an object")
        symbol = _non_empty_string(item, "symbol", context).upper()
        if symbol in declared_st:
            fail(f"duplicate hard exclusion symbol: {symbol}")
        declared_st.add(symbol)
        if item.get("reason_code") != "ST_LABEL_HARD_EXCLUSION":
            fail(f"{context}.reason_code must be ST_LABEL_HARD_EXCLUSION")
    if declared_st != st_symbols:
        fail("root.hard_exclusions must exactly match the locked ST eligibility snapshot")

    stages = require(data, "stages", "root")
    if not isinstance(stages, dict) or set(stages) != set(LIGHT_STAGE_NAMES):
        fail(f"root.stages must contain exactly {list(LIGHT_STAGE_NAMES)!r}")
    prior_symbols = set(candidate_symbols)
    prior_completed_at = locked_at
    stage_counts: dict[str, int] = {}
    stage_advances: dict[str, set[str]] = {}
    stage_reason_counts: dict[str, dict[str, int]] = {}
    for stage_name in LIGHT_STAGE_NAMES:
        stage = stages[stage_name]
        context = f"root.stages.{stage_name}"
        if not isinstance(stage, dict):
            fail(f"{context} must be an object")
        completed_at = _bj_datetime(stage.get("completed_at_bj"), f"{context}.completed_at_bj")
        if completed_at < prior_completed_at or completed_at > as_of:
            fail(f"{context}.completed_at_bj is outside the locked research window")
        if stage.get("input_count") != len(prior_symbols):
            fail(f"{context}.input_count must equal upstream count {len(prior_symbols)}")
        advanced = {
            symbol.upper()
            for symbol in _string_array(
                stage.get("advanced_symbols"),
                f"{context}.advanced_symbols",
                allow_empty=True,
            )
        }
        if len(advanced) != len(stage.get("advanced_symbols", [])):
            fail(f"{context}.advanced_symbols contains duplicates")
        if not advanced.issubset(prior_symbols):
            fail(f"{context}.advanced_symbols contains a symbol outside its upstream set")
        if advanced & st_symbols:
            fail(f"{context} cannot advance an ST/*ST security")
        excluded_count = stage.get("excluded_count")
        if excluded_count != len(prior_symbols) - len(advanced):
            fail(f"{context}.excluded_count does not conserve the stage population")
        reasons = _light_reason_counts(
            stage.get("exclusion_reason_counts"),
            f"{context}.exclusion_reason_counts",
            excluded_count,
        )
        if stage_name == "economic_screen" and reasons.get(
            "ST_LABEL_HARD_EXCLUSION", 0
        ) != len(st_symbols):
            fail(
                "economic_screen ST_LABEL_HARD_EXCLUSION count must equal the "
                "eligibility snapshot ST count"
            )
        stage_counts[stage_name] = len(prior_symbols)
        stage_advances[stage_name] = advanced
        stage_reason_counts[stage_name] = reasons
        prior_symbols = advanced
        prior_completed_at = completed_at

    source_review = _source_neutral_review(
        data,
        root=root,
        market_date_value=market_date_value,
        locked_at=locked_at,
        as_of=as_of,
        source_rows=source_rows,
        stage_advances=stage_advances,
        stages=stages,
    )

    qualification = _dynamic_dd_qualifications(
        data,
        root=root,
        deepened_symbols=stage_advances["evidence_deepening"],
    )
    selected_symbols = stage_advances["formal_selection"]
    qualification_routes: dict[str, set[str]] | None = None
    if qualification is not None:
        required_symbols, qualification_routes, exit_reason_counts = qualification
        if selected_symbols != required_symbols:
            fail(
                "formal_selection must equal the validator-recomputed dd_required universe: "
                f"missing={sorted(required_symbols - selected_symbols)} "
                f"unexpected={sorted(selected_symbols - required_symbols)}"
            )
        if stage_reason_counts["formal_selection"] != exit_reason_counts:
            fail(
                "formal_selection.exclusion_reason_counts must be recomputed from "
                "per-security terminal_reason_code values"
            )
    records = data.get("research_records", [])
    if validation_scope == "SCREENING":
        if records not in (None, []):
            fail("screening checkpoint cannot contain completed research_records")
        if data.get("capital_comparison") not in (None, {}):
            fail("screening checkpoint cannot contain capital_comparison")
        result = {
            "status": "PASS",
            "schema_version": FUNNEL_LIGHT_SCHEMA_VERSION,
            "market_date": market_date_value.isoformat(),
            "mode": mode,
            "as_of_bj": as_of.isoformat(),
            "input_source_count": len(sources),
            "input_candidate_count": len(candidate_symbols),
            "batch_count": 1,
            "externally_signaled_symbol_count": 0,
            "stage_counts": {
                "economic_screen": len(candidate_symbols),
                "evidence_deepening": len(stage_advances["economic_screen"]),
                "preliminary_value_risk": len(stage_advances["evidence_deepening"]),
                "formal_research": len(selected_symbols),
                "capital_decision": 0,
            },
            "promoted_symbols": {
                name: sorted(symbols) for name, symbols in stage_advances.items()
            },
            "hard_exclusion_count": len(st_symbols),
            "eligibility_policy_ref": policy_ref,
            "routed_symbols": {"PENDING_DD": sorted(selected_symbols)},
        }
        if qualification is not None:
            result.update(
                {
                    "qualification_schema_version": DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION,
                    "dd_required_symbols": sorted(selected_symbols),
                    "qualification_routes": {
                        route: sorted(symbols)
                        for route, symbols in (qualification_routes or {}).items()
                    },
                }
            )
        if source_review is not None:
            result["source_neutral_review"] = source_review
        return result

    if not isinstance(records, list) or len(records) != len(selected_symbols):
        fail("root.research_records must contain exactly the formal_selection symbols")
    routed_symbols: dict[str, set[str]] = {route: set() for route in LIGHT_RESEARCH_ROUTES}
    record_symbols: set[str] = set()
    dd_artifacts: set[str] = set()
    inquiry_artifacts: set[str] = set()
    completed_inquiries = 0
    for index, record in enumerate(records):
        context = f"root.research_records[{index}]"
        if not isinstance(record, dict):
            fail(f"{context} must be an object")
        symbol = _non_empty_string(record, "symbol", context).upper()
        if symbol in record_symbols:
            fail(f"duplicate research record symbol: {symbol}")
        record_symbols.add(symbol)
        if symbol not in selected_symbols:
            fail(f"{context} symbol was not promoted by formal_selection")
        route = _non_empty_string(record, "route", context)
        if route not in LIGHT_RESEARCH_ROUTES:
            fail(f"{context}.route is invalid: {route!r}")
        routed_symbols[route].add(symbol)
        if qualification_routes is not None and symbol not in qualification_routes[route]:
            fail(f"{context}.route differs from the per-security qualification route")
        dd = require(record, "dd", context)
        if not isinstance(dd, dict) or dd.get("status") != "COMPLETE":
            fail(f"{context}.dd.status must be COMPLETE")
        dd_path = _light_binding(root, dd.get("artifact"), f"{context}.dd.artifact")
        dd_identity = _repo_ref(root, dd_path).casefold()
        if dd_identity in dd_artifacts:
            fail("formal DD artifacts must be single-security and cannot be shared")
        dd_artifacts.add(dd_identity)
        if _string_array(dd.get("artifact_scope_symbols"), f"{context}.dd.artifact_scope_symbols") != [symbol]:
            fail(f"{context}.dd.artifact_scope_symbols must contain exactly {symbol}")
        expected_return = dd.get("expected_return_pct")
        if isinstance(expected_return, bool) or not isinstance(expected_return, (int, float)):
            fail(f"{context}.dd.expected_return_pct must be numeric")
        if route == "NEW_DD":
            _light_dispatch(root, dd.get("dispatch"), f"{context}.dd.dispatch", symbol=symbol, role="analyst")
        elif dd.get("dispatch") not in (None, {}):
            fail(f"{context}.dd.dispatch is not used for REUSE_MODEL")

        inquiry = require(record, "inquiry", context)
        if not isinstance(inquiry, dict) or not isinstance(inquiry.get("required"), bool):
            fail(f"{context}.inquiry.required must be boolean")
        inquiry_required = inquiry["required"]
        inquiry_status = inquiry.get("status")
        if inquiry_required:
            if expected_return <= 0:
                fail(f"{context} cannot require inquiry for non-positive DD expected return")
            if inquiry_status != "COMPLETE" or inquiry.get("rounds") != 1:
                fail(f"{context} required inquiry must complete exactly one round")
            inquiry_path = _light_binding(
                root, inquiry.get("artifact"), f"{context}.inquiry.artifact"
            )
            inquiry_identity = _repo_ref(root, inquiry_path).casefold()
            if inquiry_identity in inquiry_artifacts:
                fail("formal inquiry artifacts must be single-security and cannot be shared")
            inquiry_artifacts.add(inquiry_identity)
            if _string_array(
                inquiry.get("artifact_scope_symbols"),
                f"{context}.inquiry.artifact_scope_symbols",
            ) != [symbol]:
                fail(f"{context}.inquiry.artifact_scope_symbols must contain exactly {symbol}")
            _light_dispatch(
                root,
                inquiry.get("dispatch"),
                f"{context}.inquiry.dispatch",
                symbol=symbol,
                role="inquiry-team",
            )
            post_return = inquiry.get("post_inquiry_expected_return_pct")
            if isinstance(post_return, bool) or not isinstance(post_return, (int, float)):
                fail(f"{context}.inquiry.post_inquiry_expected_return_pct must be numeric")
            completed_inquiries += 1
        else:
            if inquiry_status not in {"NOT_REQUIRED", "VALID_PRIOR_INQUIRY_REUSED"}:
                fail(f"{context}.inquiry.status is invalid for required=false")
            _reason(inquiry, "reason", f"{context}.inquiry")
            if inquiry_status == "VALID_PRIOR_INQUIRY_REUSED":
                _light_binding(root, inquiry.get("artifact"), f"{context}.inquiry.artifact")
        if record.get("capital_status") not in {"SELECTED", "NOT_SELECTED"}:
            fail(f"{context}.capital_status must be SELECTED or NOT_SELECTED")
    if record_symbols != selected_symbols:
        fail("research record symbols do not equal the formal_selection promotion list")

    comparison = require(data, "capital_comparison", "root")
    if not isinstance(comparison, dict):
        fail("root.capital_comparison must be an object")
    _light_binding(root, comparison.get("artifact"), "root.capital_comparison.artifact", json_only=True)
    compared = {
        symbol.upper()
        for symbol in _string_array(
            comparison.get("compared_symbols"),
            "root.capital_comparison.compared_symbols",
            allow_empty=True,
        )
    }
    if not selected_symbols.issubset(compared):
        fail("capital comparison must include every formal research symbol")

    result = {
        "status": "PASS",
        "schema_version": FUNNEL_LIGHT_SCHEMA_VERSION,
        "market_date": market_date_value.isoformat(),
        "mode": mode,
        "as_of_bj": as_of.isoformat(),
        "input_source_count": len(sources),
        "input_candidate_count": len(candidate_symbols),
        "batch_count": 1,
        "externally_signaled_symbol_count": 0,
        "stage_counts": {
            "economic_screen": len(candidate_symbols),
            "evidence_deepening": len(stage_advances["economic_screen"]),
            "preliminary_value_risk": len(stage_advances["evidence_deepening"]),
            "formal_research": len(selected_symbols),
            "capital_decision": len(selected_symbols),
        },
        "promoted_symbols": {
            name: sorted(symbols) for name, symbols in stage_advances.items()
        },
        "hard_exclusion_count": len(st_symbols),
        "eligibility_policy_ref": policy_ref,
        "new_inquiry_completed": completed_inquiries,
        "routed_symbols": {
            route: sorted(symbols) for route, symbols in routed_symbols.items()
        },
    }
    if qualification is not None:
        result.update(
            {
                "qualification_schema_version": DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION,
                "dd_required_symbols": sorted(selected_symbols),
                "qualification_routes": {
                    route: sorted(symbols)
                    for route, symbols in (qualification_routes or {}).items()
                },
            }
        )
    if source_review is not None:
        result["source_neutral_review"] = source_review
    return result


def validate_funnel(path: Path, *, root: Path | None = None) -> dict[str, Any]:
    path = path.resolve()
    root = (root or Path(__file__).resolve().parent.parent).resolve()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"funnel JSON cannot be parsed: {exc}")
    if not isinstance(data, dict):
        fail("root must be an object")

    schema_version = require(data, "schema_version", "root")
    if schema_version not in {
        FUNNEL_SCHEMA_VERSION,
        FUNNEL_SUBSTANCE_SCHEMA_VERSION,
        FUNNEL_LIGHT_SCHEMA_VERSION,
    }:
        fail(
            "root.schema_version must be one of "
            f"{FUNNEL_SCHEMA_VERSION}, {FUNNEL_SUBSTANCE_SCHEMA_VERSION}, "
            f"{FUNNEL_LIGHT_SCHEMA_VERSION}"
        )
    market_date_text = _non_empty_string(data, "market_date", "root")
    try:
        market_date_value = date.fromisoformat(market_date_text)
    except ValueError:
        fail("root.market_date must be an ISO date")
    mode = require(data, "mode", "root")
    if mode not in MODES:
        fail(f"root.mode is invalid: {mode!r}")
    as_of = _bj_datetime(require(data, "as_of_bj", "root"), "root.as_of_bj")
    _, recovery_started = _validate_recovery(data, mode, root)

    if schema_version == FUNNEL_LIGHT_SCHEMA_VERSION:
        return _validate_funnel_v3(
            data,
            root=root,
            market_date_value=market_date_value,
            as_of=as_of,
            mode=mode,
        )
    if schema_version == FUNNEL_SUBSTANCE_SCHEMA_VERSION:
        json_cache = _ValidationJsonCache()
        result = _validate_funnel_v2(
            data,
            root=root,
            market_date_value=market_date_value,
            as_of=as_of,
            mode=mode,
            recovery_started=recovery_started,
            json_cache=json_cache,
        )
        json_cache.verify_unchanged()
        return result
    if market_date_value >= FUNNEL_SUBSTANCE_GATE_START_DATE:
        fail(
            f"{market_date_value.isoformat()} requires "
            f"{FUNNEL_SUBSTANCE_SCHEMA_VERSION}; {FUNNEL_SCHEMA_VERSION} does not "
            "prove five-stage substance, bilateral evidence comparisons, or stop audit"
        )

    batches = require(data, "batches", "root")
    if not isinstance(batches, list) or not batches:
        fail("root.batches must be a non-empty array")
    batches_by_id: dict[str, dict[str, Any]] = {}
    for index, batch in enumerate(batches):
        context = f"batch[{index}]"
        if not isinstance(batch, dict):
            fail(f"{context} must be an object")
        batch_id = _non_empty_string(batch, "batch_id", context)
        if batch_id in batches_by_id:
            fail(f"duplicate batch_id: {batch_id}")
        batch_mode = require(batch, "mode", context)
        if batch_mode not in BATCH_MODES or batch_mode != mode:
            fail(f"{context}.mode must equal root.mode")
        opened = _bj_datetime(require(batch, "opened_at_bj", context), f"{context}.opened_at_bj")
        selected = _bj_datetime(
            require(batch, "selection_completed_at_bj", context),
            f"{context}.selection_completed_at_bj",
        )
        if selected < opened:
            fail(f"{context} selection cannot precede batch opening")
        if selected > as_of:
            fail(f"{context} selection cannot be later than root.as_of_bj")
        if mode == "RECOVERY" and recovery_started is not None and opened < recovery_started:
            fail(f"{context} cannot open before recovery_started_at_bj")
        source_ids = _string_array(batch.get("source_ids"), f"{context}.source_ids")
        if len(set(source_ids)) != len(source_ids):
            fail(f"{context}.source_ids contains duplicates")
        _reason(batch, "late_arrival_policy", context)
        batches_by_id[batch_id] = {
            "opened": opened,
            "selected": selected,
            "source_ids": set(source_ids),
        }

    input_sources = require(data, "input_sources", "root")
    if not isinstance(input_sources, list) or not input_sources:
        fail("root.input_sources must be a non-empty array")
    source_meta: dict[str, dict[str, Any]] = {}
    expected_rows: dict[str, dict[str, str]] = {}
    for index, source in enumerate(input_sources):
        context = f"input_source[{index}]"
        meta, records = _load_record_source(source, root, context, require_batch=True)
        source_id = meta["source_id"]
        if source_id in source_meta:
            fail(f"duplicate input source_id: {source_id}")
        batch_id = meta["batch_id"]
        if batch_id not in batches_by_id:
            fail(f"{context} references unknown batch_id: {batch_id}")
        batch = batches_by_id[batch_id]
        if source_id not in batch["source_ids"]:
            fail(f"{context} is absent from its batch.source_ids")
        if meta["available_at"] > batch["selected"]:
            fail(f"{context} arrived after its batch selection; use a later batch")
        source_meta[source_id] = meta
        for record in records:
            input_key = record["input_key"]
            if input_key in expected_rows:
                fail(f"duplicate input key across sources: {input_key}")
            expected_rows[input_key] = record

    declared_source_ids = set(source_meta)
    batched_source_ids = set().union(
        *(batch["source_ids"] for batch in batches_by_id.values())
    )
    if batched_source_ids != declared_source_ids:
        fail(
            "batch source coverage mismatch: "
            f"missing={sorted(declared_source_ids - batched_source_ids)!r} "
            f"unexpected={sorted(batched_source_ids - declared_source_ids)!r}"
        )

    recommendation_sources = require(data, "recommendation_sources", "root")
    if not isinstance(recommendation_sources, list) or not recommendation_sources:
        fail(
            "root.recommendation_sources must be a non-empty independent signal inventory"
        )
    external_signals: dict[str, set[str]] = {}
    recommendation_source_ids: set[str] = set()
    for index, source in enumerate(recommendation_sources):
        context = f"recommendation_source[{index}]"
        meta, records = _load_record_source(source, root, context, require_batch=False)
        if meta["source_id"] in recommendation_source_ids or meta["source_id"] in source_meta:
            fail(f"duplicate recommendation source_id: {meta['source_id']}")
        recommendation_source_ids.add(meta["source_id"])
        signal = require(source, "signal", context)
        if signal not in SIGNALS:
            fail(f"{context}.signal is invalid: {signal!r}")
        for record in records:
            external_signals.setdefault(record["symbol"], set()).add(signal)

    candidate_artifacts = {
        _repo_artifact(root, source["artifact"], "candidate source artifact")
        for source in [*input_sources, *recommendation_sources]
    }
    context_sources = _validate_context_sources(data, root, candidate_artifacts)

    rows = require(data, "rows", "root")
    if not isinstance(rows, list):
        fail("root.rows must be an array")
    actual_rows: dict[str, dict[str, Any]] = {}
    rows_by_symbol: dict[str, list[dict[str, Any]]] = {}
    for index, row in enumerate(rows):
        context = f"row[{index}]"
        if not isinstance(row, dict):
            fail(f"{context} must be an object")
        input_key = _non_empty_string(row, "input_key", context)
        if input_key in actual_rows:
            fail(f"duplicate row input_key: {input_key}")
        expected = expected_rows.get(input_key)
        if expected is None:
            fail(f"{context} is a virtual input reference: {input_key}")
        for field in (
            "source_id",
            "source_candidate_key",
            "source_record_pointer",
            "symbol",
        ):
            value = _non_empty_string(row, field, context)
            if value != expected[field]:
                fail(
                    f"{context}.{field} does not match source artifact: "
                    f"expected={expected[field]!r} actual={value!r}"
                )
        actual_source = _non_empty_string(row, "actual_source", context)
        if actual_source.casefold() in _GENERIC_SOURCES:
            fail(f"{context}.actual_source must identify a concrete source")
        batch_id = _non_empty_string(row, "batch_id", context)
        source = source_meta[row["source_id"]]
        if batch_id != source["batch_id"]:
            fail(f"{context}.batch_id must match its input source batch")
        batch = batches_by_id[batch_id]

        signals = set(_string_array(row.get("signals"), f"{context}.signals", allow_empty=True))
        if not signals.issubset(SIGNALS):
            fail(f"{context}.signals contains unsupported values: {sorted(signals - SIGNALS)!r}")
        externally_required = external_signals.get(row["symbol"], set())
        if signals - externally_required:
            fail(f"{context}.signals lacks independent recommendation-source evidence")

        screen = require(row, "economic_screen", context)
        if not isinstance(screen, dict):
            fail(f"{context}.economic_screen must be an object")
        screen_at = _bj_datetime(require(screen, "at_bj", f"{context}.economic_screen"), f"{context}.economic_screen.at_bj")
        screen_status = require(screen, "status", f"{context}.economic_screen")
        if screen_status not in SCREEN_STATUSES:
            fail(f"{context}.economic_screen.status is invalid: {screen_status!r}")
        _reason(screen, "reason", f"{context}.economic_screen")

        priority = require(row, "priority_comparison", context)
        if not isinstance(priority, dict):
            fail(f"{context}.priority_comparison must be an object")
        priority_at = _bj_datetime(require(priority, "at_bj", f"{context}.priority_comparison"), f"{context}.priority_comparison.at_bj")
        priority_status = require(priority, "status", f"{context}.priority_comparison")
        if priority_status not in PRIORITY_STATUSES:
            fail(f"{context}.priority_comparison.status is invalid: {priority_status!r}")
        compared = _string_array(
            priority.get("compared_with_input_keys"),
            f"{context}.priority_comparison.compared_with_input_keys",
            allow_empty=True,
        )
        if input_key in compared:
            fail(f"{context} cannot compare a candidate with itself")
        _reason(priority, "reason", f"{context}.priority_comparison")

        route = require(row, "research_route", context)
        if not isinstance(route, dict):
            fail(f"{context}.research_route must be an object")
        route_at = _bj_datetime(require(route, "decided_at_bj", f"{context}.research_route"), f"{context}.research_route.decided_at_bj")
        route_name = require(route, "route", f"{context}.research_route")
        if route_name not in RESEARCH_ROUTES:
            fail(f"{context}.research_route.route is invalid: {route_name!r}")
        _reason(route, "reason", f"{context}.research_route")
        dd_dispatched_raw = route.get("dd_dispatched_at_bj")
        dd_dispatched = None
        if dd_dispatched_raw is not None:
            dd_dispatched = _bj_datetime(
                dd_dispatched_raw, f"{context}.research_route.dd_dispatched_at_bj"
            )
        if route_name == "NEW_DD":
            if dd_dispatched is None:
                fail(f"{context} NEW_DD requires dd_dispatched_at_bj")
            dd_path = _repo_artifact(root, route.get("dd_artifact"), f"{context} DD")
            selected_at, selection_path = _selection_evidence_time(
                route,
                root,
                row["symbol"],
                f"{context}.research_route",
            )
            if selected_at != route_at:
                fail(
                    f"{context} declared research selection time does not match selection_ref"
                )
            if selection_path == dd_path:
                fail(f"{context} selection_ref must be separate from the DD artifact")
        elif route_name == "REUSE_MODEL":
            if dd_dispatched is not None:
                fail(f"{context} REUSE_MODEL cannot declare a new DD dispatch")
            _repo_artifact(root, route.get("model_artifact"), f"{context} reused model")
        elif route_name == "RECOVERY_PREEXISTING_DD":
            if mode != "RECOVERY":
                fail(f"{context} RECOVERY_PREEXISTING_DD requires RECOVERY mode")
            if dd_dispatched is not None:
                fail(f"{context} preexisting DD cannot claim a recovery dispatch time")
            _repo_artifact(root, route.get("dd_artifact"), f"{context} preexisting DD")
        elif dd_dispatched is not None:
            fail(f"{context} NO_DD cannot declare dd_dispatched_at_bj")

        disposition = require(row, "cio_disposition", context)
        if not isinstance(disposition, dict):
            fail(f"{context}.cio_disposition must be an object")
        disposition_at = _bj_datetime(require(disposition, "at_bj", f"{context}.cio_disposition"), f"{context}.cio_disposition.at_bj")
        disposition_status = require(disposition, "status", f"{context}.cio_disposition")
        if disposition_status not in DISPOSITION_STATUSES:
            fail(f"{context}.cio_disposition.status is invalid: {disposition_status!r}")
        _reason(disposition, "reason", f"{context}.cio_disposition")
        decision_ref = disposition.get("decision_ref")
        if decision_ref is not None:
            _repo_artifact(root, decision_ref, f"{context} disposition")
        if disposition_status in {"UPGRADE", "DECIDED"} and decision_ref is None:
            fail(f"{context} {disposition_status} requires decision_ref")

        if screen_at < source["available_at"] or screen_at < batch["opened"]:
            fail(f"{context} economic screen predates source availability or batch opening")
        if priority_at < screen_at:
            fail(f"{context} priority comparison predates economic screen")
        if priority_at > batch["selected"]:
            fail(f"{context} priority comparison is later than batch selection completion")
        if route_at < priority_at:
            fail(f"{context} research route predates priority comparison")
        if dd_dispatched is not None and dd_dispatched <= route_at:
            fail(f"{context} DD dispatch must be strictly later than research selection")
        if disposition_at < route_at or disposition_at < (dd_dispatched or route_at):
            fail(f"{context} CIO disposition predates research routing or DD dispatch")
        if disposition_at > as_of:
            fail(f"{context} CIO disposition is later than root.as_of_bj")
        if mode == "RECOVERY" and recovery_started is not None and screen_at < recovery_started:
            fail(f"{context} recovery screening predates recovery_started_at_bj")

        if screen_status == "EXCLUDE" and (
            priority_status != "EXCLUDE" or route_name != "NO_DD"
        ):
            fail(f"{context} excluded economic screen must remain EXCLUDE/NO_DD")
        if priority_status == "SELECT" and route_name == "NO_DD":
            fail(f"{context} selected priority cannot use NO_DD")
        if priority_status == "DEFER" and route_name == "NEW_DD":
            fail(f"{context} deferred priority cannot dispatch NEW_DD")
        if (
            signals.intersection({"STRONG_CANDIDATE", "EMPLOYEE_RECOMMENDED"})
            and priority_status == "DEFER"
            and not compared
        ):
            fail(
                f"{context} deferred strong/recommended candidate requires a "
                "concrete comparison target"
            )
        if "DD_ALREADY_DISPATCHED" in signals and route_name not in {
            "NEW_DD",
            "RECOVERY_PREEXISTING_DD",
        }:
            fail(f"{context} externally dispatched DD lacks a DD research route")

        actual_rows[input_key] = {
            "symbol": row["symbol"],
            "signals": signals,
            "compared": compared,
            "route": route_name,
            "priority_status": priority_status,
            "disposition_status": disposition_status,
        }
        rows_by_symbol.setdefault(row["symbol"], []).append(actual_rows[input_key])

    if set(actual_rows) != set(expected_rows):
        fail(
            "input candidate coverage mismatch: "
            f"missing={sorted(set(expected_rows) - set(actual_rows))!r} "
            f"unexpected={sorted(set(actual_rows) - set(expected_rows))!r}"
        )
    for input_key, row in actual_rows.items():
        unknown = set(row["compared"]) - set(expected_rows)
        if unknown:
            fail(f"{input_key} comparison references unknown input keys: {sorted(unknown)!r}")

    for symbol, required_signals in external_signals.items():
        matching = rows_by_symbol.get(symbol, [])
        if not matching:
            fail(f"recommendation source references symbol absent from input rows: {symbol}")
        declared = set().union(*(row["signals"] for row in matching))
        missing = required_signals - declared
        if missing:
            fail(
                f"externally signaled candidate {symbol} lacks row signals: {sorted(missing)!r}"
            )

    routed_symbols: dict[str, set[str]] = {}
    for row in actual_rows.values():
        routed_symbols.setdefault(row["route"], set()).add(row["symbol"])
    return {
        "status": "PASS",
        "schema_version": FUNNEL_SCHEMA_VERSION,
        "market_date": market_date_value.isoformat(),
        "mode": mode,
        "as_of_bj": as_of.isoformat(),
        "input_source_count": len(source_meta),
        "input_candidate_count": len(expected_rows),
        "recommendation_source_count": len(recommendation_source_ids),
        "context_source_count": len(context_sources),
        "externally_signaled_symbol_count": len(external_signals),
        "batch_count": len(batches_by_id),
        "routed_symbols": {
            route: sorted(symbols) for route, symbols in routed_symbols.items()
        },
    }


def validate_screening_checkpoint(
    path: Path, *, root: Path | None = None
) -> dict[str, Any]:
    """Validate a complete pre-DD v2 screening snapshot.

    Unlike ``validate_funnel``, this entry point requires every candidate to
    have completed the economic screen, evidence deepening (when advanced),
    preliminary value/risk range (when advanced), and deterministic exit
    sampling while keeping every DD route pending.  It therefore cannot be
    satisfied by setting a standalone ``screen_complete`` flag and it cannot
    retroactively bless a DD that was already selected or dispatched.
    """

    path = path.resolve()
    root = (root or Path(__file__).resolve().parent.parent).resolve()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"screening checkpoint JSON cannot be parsed: {exc}")
    if not isinstance(data, dict):
        fail("root must be an object")
    schema_version = require(data, "schema_version", "root")
    if schema_version == FUNNEL_LIGHT_SCHEMA_VERSION:
        market_date_text = _non_empty_string(data, "market_date", "root")
        try:
            market_date_value = date.fromisoformat(market_date_text)
        except ValueError:
            fail("root.market_date must be an ISO date")
        mode = require(data, "mode", "root")
        if mode not in MODES:
            fail(f"root.mode is invalid: {mode!r}")
        as_of = _bj_datetime(require(data, "as_of_bj", "root"), "root.as_of_bj")
        return _validate_funnel_v3(
            data,
            root=root,
            market_date_value=market_date_value,
            as_of=as_of,
            mode=mode,
            validation_scope="SCREENING",
        )
    if schema_version != FUNNEL_SUBSTANCE_SCHEMA_VERSION:
        fail(
            "screening checkpoint requires "
            f"root.schema_version={FUNNEL_SUBSTANCE_SCHEMA_VERSION} or "
            f"{FUNNEL_LIGHT_SCHEMA_VERSION}"
        )
    market_date_text = _non_empty_string(data, "market_date", "root")
    try:
        market_date_value = date.fromisoformat(market_date_text)
    except ValueError:
        fail("root.market_date must be an ISO date")
    mode = require(data, "mode", "root")
    if mode not in MODES:
        fail(f"root.mode is invalid: {mode!r}")
    as_of = _bj_datetime(require(data, "as_of_bj", "root"), "root.as_of_bj")
    _, recovery_started = _validate_recovery(data, mode, root)
    json_cache = _ValidationJsonCache()
    result = _validate_funnel_v2(
        data,
        root=root,
        market_date_value=market_date_value,
        as_of=as_of,
        mode=mode,
        recovery_started=recovery_started,
        validation_scope="SCREENING",
        json_cache=json_cache,
    )
    json_cache.verify_unchanged()
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    try:
        result = validate_funnel(args.path, root=args.root)
        print("[RESEARCH_FUNNEL_GATE] PASS")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[RESEARCH_FUNNEL_GATE] BLOCKED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
