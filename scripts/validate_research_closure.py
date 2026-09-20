#!/usr/bin/env python3
"""Validate a machine-readable nightly research closure gate."""

from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from validate_cio_capital_competition import (
    RISKY_ASSET_CLASSES,
    validate_competition,
    validate_nightly_time_contract,
)
from validate_research_funnel import (
    FUNNEL_GATE_START_DATE,
    FUNNEL_LIGHT_SCHEMA_VERSION,
    FUNNEL_SUBSTANCE_SCHEMA_VERSION,
    validate_funnel,
)


def fail(message: str) -> None:
    raise ValueError(message)


def require(mapping: dict[str, Any], key: str, context: str) -> Any:
    if key not in mapping:
        fail(f"{context} missing required field: {key}")
    return mapping[key]


def check_artifact(repo_root: Path, value: Any, context: str) -> None:
    if not isinstance(value, str) or not value.strip():
        fail(f"{context} artifact path is empty")
    path = repo_root / value
    if not path.is_file():
        fail(f"{context} artifact does not exist: {value}")


ETF_LANE_START_DATE = date(2026, 8, 20)
ETF_LANE_STATUSES = {
    "ETF_CLOSED",
    "ZERO_ETF_CANDIDATE_WITH_REASON",
    "ETF_DATA_PENDING",
}
ETF_ROUTING_TERMINALS = {
    "UNDERWRITTEN",
    "INQUIRY_COMPLETE",
    "NO_INQUIRY_REQUIRED",
    "NO_MAPPED_ETF_WITH_REASON",
    "NO_UNDERWRITING_WITH_REASON",
    "ZERO_ETF_CANDIDATE_WITH_REASON",
}
ETF_COUNT_FIELDS = (
    "source_beta_candidates",
    "sector_hypotheses",
    "mapped_etf_candidates",
    "underwritten_etfs",
    "new_inquiry_completed",
)
OFFSHORE_ETF_LANE_START_DATE = date(2026, 8, 24)
OFFSHORE_ETF_LANE_STATUSES = {
    "OFFSHORE_ETF_CLOSED",
    "ZERO_OFFSHORE_ETF_CANDIDATE_WITH_REASON",
    "OFFSHORE_ETF_DATA_PENDING",
}
OFFSHORE_ETF_ROUTING_TERMINALS = {
    "UNDERWRITTEN",
    "INQUIRY_COMPLETE",
    "NO_INQUIRY_REQUIRED",
    "NO_UNDERWRITING_WITH_REASON",
    "NO_ELIGIBLE_PRODUCT_WITH_REASON",
    "ZERO_OFFSHORE_ETF_CANDIDATE_WITH_REASON",
}
OFFSHORE_ETF_COUNT_FIELDS = (
    "universe_count",
    "regional_hypotheses",
    "mapped_etf_candidates",
    "underwritten_etfs",
    "new_inquiry_completed",
    "excluded_active_funds",
)
NIGHTLY_SUPPLEMENTAL_LANES_START_DATE = date(2026, 8, 27)
SINGLE_SECURITY_ARTIFACT_START_DATE = date(2026, 8, 28)
COMPLETION_INTEGRITY_START_DATE = date(2026, 8, 31)
CAPITAL_COMPETITION_GATE_START_DATE = date(2026, 8, 31)
CAPITAL_CENTER_TOLERANCE_PCT = 1e-4
CAPITAL_COMPARISON_BASES = {
    "RESEARCH_CENTER",
    "CIO_NORMALIZED_POST_INQUIRY",
}
NORMALIZED_POST_INQUIRY_STATUSES = {
    "COMPLETE",
    "VALID_PRIOR_INQUIRY_REUSED",
}
HIGH_DENSITY_UNION_THRESHOLD = 100
HIGH_DENSITY_MIN_FRESH_DD = 2
SEVEN_RESEARCH_LANE_NAMES = (
    "announcement_events",
    "fundamental_revaluation",
    "industrial_chain",
    "market_behavior",
    "multi_asset_expression",
    "portfolio_substitution",
    "old_dd_price_reopen",
)
NIGHTLY_SUPPLEMENTAL_LANE_NAMES = (
    "domestic_broad_style_etf",
    "convertible_bond",
    "ah_premium",
    "market_flow_microstructure_external",
    "late_disclosure",
    "nonmain_incremental",
)
SUPPLEMENTAL_TERMINAL_STATUSES = {
    "CLOSED",
    "ZERO_WITH_REASON",
    "DATA_PENDING",
    "DEGRADED_WITH_OWNER",
}
ACCOUNT_APPROPRIATENESS_STATUSES = {
    "VERIFIED_ELIGIBLE",
    "VERIFIED_INELIGIBLE",
    "UNVERIFIED",
}
MARKET_FLOW_REQUIRED_ITEMS = {
    "top_list",
    "block_trade",
    "margin",
    "southbound",
    "external_markets",
    "rates",
    "fx",
    "commodities",
}
MARKET_FLOW_ITEM_STATUSES = {"COVERED", "DATA_PENDING", "DEGRADED_WITH_OWNER"}
NONMAIN_BOARD_NAMES = {"chinext", "star", "bse"}
NONMAIN_INPUT_STATUSES = {"COMPLETE", "INCOMPLETE", "UNKNOWN"}
NONMAIN_DATA_QUALITY_STATUSES = {"COMPLETE", "DEGRADED", "DATA_PENDING"}
BJ = timezone(timedelta(hours=8))


def _canonical_hash(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _repo_artifact_path(repo_root: Path, value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value)
    path = path.resolve() if path.is_absolute() else (repo_root / path).resolve()
    try:
        path.relative_to(repo_root)
    except ValueError:
        return None
    return path if path.is_file() else None


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_repo_json(repo_root: Path, value: Any) -> dict[str, Any] | None:
    path = _repo_artifact_path(repo_root, value)
    if path is None:
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def _artifact_binding(
    value: Any,
    repo_root: Path,
    *,
    verify_file: bool,
) -> tuple[str, str] | None:
    if not isinstance(value, dict) or set(value) != {"ref", "sha256"}:
        return None
    ref = value.get("ref")
    digest = value.get("sha256")
    if (
        not isinstance(ref, str)
        or not ref.strip()
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest.lower())
    ):
        return None
    if verify_file:
        path = _repo_artifact_path(repo_root, ref)
        if path is None or _file_sha256(path) != digest.lower():
            return None
    return ref, digest.lower()


def _light_funnel_manifest(
    funnel: dict[str, Any], repo_root: Path
) -> list[dict[str, str]] | None:
    input_lock = funnel.get("input_lock")
    sources = input_lock.get("sources") if isinstance(input_lock, dict) else None
    if not isinstance(sources, list) or not sources:
        return None
    manifest: list[dict[str, str]] = []
    for source in sources:
        binding = _artifact_binding(
            source.get("artifact") if isinstance(source, dict) else None,
            repo_root,
            verify_file=False,
        )
        if binding is None:
            return None
        manifest.append({"ref": binding[0], "sha256": binding[1]})
    if len({item["ref"] for item in manifest}) != len(manifest):
        return None
    return sorted(manifest, key=lambda item: item["ref"])


def _indexed_dd_entries(
    entries: Any,
    repo_root: Path,
    *,
    selected_route: str,
) -> dict[str, tuple[str, str]] | None:
    if not isinstance(entries, list) or not entries:
        return None
    indexed: dict[str, tuple[str, str]] = {}
    seen_symbols: set[str] = set()
    artifact_owners: dict[tuple[str, str], str] = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("route") not in {
            "NEW_DD",
            "REUSE_MODEL",
        }:
            return None
        symbol = entry.get("symbol")
        dd = entry.get("dd")
        if not isinstance(symbol, str) or not symbol or not isinstance(dd, dict):
            return None
        if symbol in seen_symbols or dd.get("status") != "COMPLETE":
            return None
        seen_symbols.add(symbol)
        if dd.get("artifact_scope_symbols") != [symbol]:
            return None
        binding = _artifact_binding(dd.get("artifact"), repo_root, verify_file=True)
        if binding is None or binding in artifact_owners:
            return None
        artifact_owners[binding] = symbol
        if entry.get("route") == selected_route:
            indexed[symbol] = binding
    return indexed


def same_run_superseded_fresh_dd_reuse_credit(
    data: dict[str, Any],
    candidates: list[dict[str, Any]],
    repo_root: Path,
    closure_date: date | None,
) -> dict[str, Any]:
    """Credit same-run fresh DD hidden by a model-audit REUSE_MODEL reroute.

    This credit is only for the high-density union minimum.  It does not
    rewrite the closure's current fresh/reuse classification.
    """

    empty = {"count": 0, "symbols": [], "phase_state_ref": None}
    if closure_date is None:
        return empty
    phase_ref = data.get("phase_state_ref")
    phase = _read_repo_json(repo_root, phase_ref)
    funnel = _read_repo_json(repo_root, data.get("funnel_ref"))
    if phase is None or funnel is None:
        return empty
    if phase.get("schema_version") != "research-phase-run-v2":
        return empty

    run_instance_id = data.get("run_instance_id")
    run_key = data.get("run_key")
    market_date = closure_date.isoformat()
    if (
        not isinstance(run_instance_id, str)
        or not run_instance_id
        or phase.get("run_instance_id") != run_instance_id
        or data.get("phase_run_instance_id") != run_instance_id
        or funnel.get("run_instance_id") != run_instance_id
        or phase.get("run_key") != run_key
        or funnel.get("run_key") != run_key
        or phase.get("market_date") != market_date
        or funnel.get("market_date") != market_date
        or data.get("market_date") != market_date
    ):
        return empty

    input_revision = phase.get("input_revision")
    if (
        isinstance(input_revision, bool)
        or not isinstance(input_revision, int)
        or input_revision < 1
        or data.get("input_revision") != input_revision
        or data.get("phase_input_revision") != input_revision
        or funnel.get("input_revision") != input_revision
    ):
        return empty

    manifest = phase.get("input_manifest")
    manifest_hash = phase.get("input_manifest_hash")
    if (
        not isinstance(manifest, list)
        or not manifest
        or not isinstance(manifest_hash, str)
        or _canonical_hash(manifest) != manifest_hash
    ):
        return empty
    normalized_manifest: list[dict[str, str]] = []
    for item in manifest:
        binding = _artifact_binding(item, repo_root, verify_file=False)
        if binding is None:
            return empty
        normalized_manifest.append({"ref": binding[0], "sha256": binding[1]})
    normalized_manifest = sorted(normalized_manifest, key=lambda item: item["ref"])
    if len({item["ref"] for item in normalized_manifest}) != len(normalized_manifest):
        return empty
    if _light_funnel_manifest(funnel, repo_root) != normalized_manifest:
        return empty

    current_round = phase.get("light_dd_round")
    if not isinstance(current_round, dict):
        return empty
    round_binding = _artifact_binding(
        current_round.get("round"), repo_root, verify_file=True
    )
    if round_binding is None:
        return empty
    round_document = _read_repo_json(repo_root, round_binding[0])
    current_entries = current_round.get("entries")
    if (
        round_document is None
        or round_document.get("run_instance_id") != run_instance_id
        or round_document.get("run_key") != run_key
        or round_document.get("market_date") != market_date
        or round_document.get("input_revision") != input_revision
        or round_document.get("entries") != current_entries
    ):
        return empty
    current_reuse = _indexed_dd_entries(
        current_entries, repo_root, selected_route="REUSE_MODEL"
    )
    funnel_reuse = _indexed_dd_entries(
        funnel.get("research_records"), repo_root, selected_route="REUSE_MODEL"
    )
    if current_reuse is None or funnel_reuse is None or current_reuse != funnel_reuse:
        return empty

    candidate_by_symbol: dict[str, dict[str, Any]] = {}
    candidate_artifact_owners: dict[str, str] = {}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            return empty
        symbol = candidate.get("symbol")
        artifact_ref = candidate.get("dd_artifact")
        if not isinstance(symbol, str) or not isinstance(artifact_ref, str):
            return empty
        if symbol in candidate_by_symbol or artifact_ref in candidate_artifact_owners:
            return empty
        candidate_by_symbol[symbol] = candidate
        candidate_artifact_owners[artifact_ref] = symbol

    credited: set[str] = set()
    superseded_cycles = phase.get("superseded_cycles")
    if not isinstance(superseded_cycles, list):
        return empty
    for cycle in superseded_cycles:
        if not isinstance(cycle, dict):
            continue
        prior_revision = cycle.get("input_revision")
        if (
            isinstance(prior_revision, bool)
            or not isinstance(prior_revision, int)
            or prior_revision >= input_revision
            or cycle.get("prior_phase") != "FINAL_RELEASE_READY"
            or cycle.get("prior_input_manifest_hash") != manifest_hash
        ):
            continue
        archive = cycle.get("light_cycle_archive")
        if not isinstance(archive, dict) or not isinstance(
            archive.get("capital_acceptance"), dict
        ):
            continue
        archived_round = archive.get("light_dd_round")
        archived_entries = (
            archived_round.get("entries") if isinstance(archived_round, dict) else None
        )
        archived_fresh = _indexed_dd_entries(
            archived_entries, repo_root, selected_route="NEW_DD"
        )
        if archived_fresh is None:
            continue
        for symbol, binding in archived_fresh.items():
            candidate = candidate_by_symbol.get(symbol)
            if candidate is None:
                continue
            if (
                candidate.get("value_lineage") != "VALID_OLD_MODEL_REUSED"
                or candidate.get("dd_status")
                != "VALID_PRIOR_MODEL_REUSED_AFTER_SAME_RUN_MODEL_AUDIT_REOPEN"
                or candidate.get("dd_artifact") != binding[0]
                or current_reuse.get(symbol) != binding
                or funnel_reuse.get(symbol) != binding
            ):
                continue
            credited.add(symbol)

    return {
        "count": len(credited),
        "symbols": sorted(credited),
        "phase_state_ref": phase_ref,
    }


def _non_negative_int(mapping: dict[str, Any], key: str, context: str) -> int:
    value = require(mapping, key, context)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        fail(f"{context}.{key} must be a non-negative integer")
    return value


def _closure_date(data: dict[str, Any], path: Path) -> date | None:
    value = data.get("date")
    if value is None:
        value = path.stem
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, str):
        fail("root.date must be an ISO date string")
    try:
        return date.fromisoformat(value)
    except ValueError:
        fail(f"root.date is not a valid ISO date: {value!r}")


def _non_empty_strings(value: Any, context: str) -> list[str]:
    if not isinstance(value, list) or not value:
        fail(f"{context} must be a non-empty array")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        fail(f"{context} must contain only non-empty strings")
    return value


def _non_empty_string(mapping: dict[str, Any], key: str, context: str) -> str:
    value = require(mapping, key, context)
    if not isinstance(value, str) or not value.strip():
        fail(f"{context}.{key} must be a non-empty string")
    return value


def _aware_datetime(value: Any, context: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        fail(f"{context} must be a timezone-aware ISO datetime")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        fail(f"{context} must be a valid ISO datetime")
    if parsed.tzinfo is None:
        fail(f"{context} must include timezone")
    return parsed


def _validate_pending_responsibility(mapping: dict[str, Any], context: str) -> None:
    _non_empty_strings(mapping.get("missing_fields"), f"{context}.missing_fields")
    _non_empty_string(mapping, "owner", context)
    next_fetch = require(mapping, "next_fetch", context)
    if not isinstance(next_fetch, dict):
        fail(f"{context}.next_fetch must be an object")
    _aware_datetime(require(next_fetch, "at_bj", f"{context}.next_fetch"), f"{context}.next_fetch.at_bj")
    _non_empty_string(next_fetch, "action", f"{context}.next_fetch")


def _string_array(value: Any, context: str, *, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or (not value and not allow_empty):
        qualifier = "an array" if allow_empty else "a non-empty array"
        fail(f"{context} must be {qualifier}")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        fail(f"{context} must contain only non-empty strings")
    return value


def _artifact_identity(value: str) -> str:
    return Path(value).as_posix().casefold()


def _pending_requirements(data: dict[str, Any]) -> dict[str, set[str]]:
    """Return every exact DATA_PENDING unit that must prove fallback continuation."""

    pending: dict[str, set[str]] = {}

    def add(identifier: str, mapping: Any, status: Any) -> None:
        if status != "DATA_PENDING" and not (
            identifier == "etf_expression_lane" and status == "ETF_DATA_PENDING"
        ) and not (
            identifier == "offshore_etf_lane" and status == "OFFSHORE_ETF_DATA_PENDING"
        ):
            return
        if not isinstance(mapping, dict):
            fail(f"{identifier} must be an object")
        fields = _non_empty_strings(mapping.get("missing_fields"), f"{identifier}.missing_fields")
        pending[identifier] = set(fields)

    etf = data.get("etf_expression_lane")
    if isinstance(etf, dict):
        add("etf_expression_lane", etf, etf.get("status"))
    offshore = data.get("offshore_etf_lane")
    if isinstance(offshore, dict):
        add("offshore_etf_lane", offshore, offshore.get("status"))

    lanes = data.get("nightly_supplemental_lanes")
    if not isinstance(lanes, dict):
        return pending
    for name, lane in lanes.items():
        if not isinstance(lane, dict):
            continue
        if name == "market_flow_microstructure_external":
            for item in lane.get("coverage_items", []):
                if isinstance(item, dict):
                    item_name = item.get("item")
                    if isinstance(item_name, str) and item_name:
                        add(
                            f"nightly_supplemental_lanes.{name}.{item_name}",
                            item,
                            item.get("status"),
                        )
        elif name == "nonmain_incremental":
            boards = lane.get("boards", {})
            if isinstance(boards, dict):
                for board_name, board in boards.items():
                    if isinstance(board, dict):
                        add(
                            f"nightly_supplemental_lanes.{name}.{board_name}",
                            board,
                            board.get("terminal_status"),
                        )
        else:
            add(f"nightly_supplemental_lanes.{name}", lane, lane.get("status"))
    return pending


def _validate_source_attempt(value: Any, repo_root: Path, context: str) -> str:
    if not isinstance(value, dict):
        fail(f"{context} must be an object")
    if value.get("attempted") is not True:
        fail(f"{context}.attempted must be true")
    source = _non_empty_string(value, "source", context)
    _non_empty_string(value, "outcome", context)
    _non_empty_string(value, "detail", context)
    _aware_datetime(require(value, "attempted_at_bj", context), f"{context}.attempted_at_bj")
    check_artifact(repo_root, require(value, "evidence_artifact", context), context)
    return source.casefold()


def validate_completion_integrity(
    data: dict[str, Any],
    repo_root: Path,
    closure_date: date | None,
    *,
    substantive_count: int,
    fresh_dd_count: int,
    same_run_fresh_dd_reuse_count: int = 0,
) -> dict[str, Any] | None:
    if closure_date is None or closure_date < COMPLETION_INTEGRITY_START_DATE:
        return None

    integrity = require(data, "completion_integrity", "root")
    if not isinstance(integrity, dict):
        fail("completion_integrity must be an object")

    union_count = _non_negative_int(integrity, "union_candidate_count", "completion_integrity")
    triaged_count = _non_negative_int(integrity, "triaged_candidate_count", "completion_integrity")
    if triaged_count != union_count:
        fail("completion_integrity.triaged_candidate_count must equal union_candidate_count")
    if substantive_count > union_count:
        fail("scope.substantive_opportunities exceeds completion_integrity.union_candidate_count")

    distribution = require(integrity, "triage_distribution", "completion_integrity")
    if not isinstance(distribution, dict) or not distribution:
        fail("completion_integrity.triage_distribution must be a non-empty object")
    distribution_total = 0
    for key in distribution:
        if not isinstance(key, str) or not key.strip():
            fail("completion_integrity.triage_distribution keys must be non-empty strings")
        distribution_total += _non_negative_int(
            distribution, key, "completion_integrity.triage_distribution"
        )
    if distribution_total != union_count:
        fail("completion_integrity.triage_distribution must sum to union_candidate_count")
    if distribution.get("upgraded_to_substantive") != substantive_count:
        fail(
            "completion_integrity.triage_distribution.upgraded_to_substantive "
            "must equal scope.substantive_opportunities"
        )

    coverage_artifact = require(
        integrity, "coverage_statistics_artifact", "completion_integrity"
    )
    check_artifact(repo_root, coverage_artifact, "completion_integrity coverage statistics")

    seven_lanes = require(integrity, "seven_lanes", "completion_integrity")
    if not isinstance(seven_lanes, dict) or set(seven_lanes) != set(SEVEN_RESEARCH_LANE_NAMES):
        actual = set(seven_lanes) if isinstance(seven_lanes, dict) else set()
        fail(
            "completion_integrity.seven_lanes keys mismatch; "
            f"missing={sorted(set(SEVEN_RESEARCH_LANE_NAMES) - actual)}; "
            f"unexpected={sorted(actual - set(SEVEN_RESEARCH_LANE_NAMES))}"
        )
    artifact_owners: dict[str, str] = {}
    for lane_name in SEVEN_RESEARCH_LANE_NAMES:
        context = f"completion_integrity.seven_lanes.{lane_name}"
        lane = seven_lanes[lane_name]
        if not isinstance(lane, dict):
            fail(f"{context} must be an object")
        artifact = require(lane, "artifact", context)
        check_artifact(repo_root, artifact, context)
        artifact_key = _artifact_identity(artifact)
        prior = artifact_owners.get(artifact_key)
        if prior is not None:
            fail(
                f"seven research lanes require distinct artifacts: {artifact!r} "
                f"is shared by {prior} and {lane_name}"
            )
        artifact_owners[artifact_key] = lane_name
        _non_negative_int(lane, "coverage_count", context)
        _aware_datetime(require(lane, "as_of_bj", context), f"{context}.as_of_bj")
        _non_empty_strings(lane.get("sources"), f"{context}.sources")
        candidates = _string_array(
            lane.get("candidate_symbols"), f"{context}.candidate_symbols", allow_empty=True
        )
        _non_empty_strings(lane.get("exclusion_reasons"), f"{context}.exclusion_reasons")
        _non_empty_string(lane, "next_step", context)
        if not candidates:
            _non_empty_string(lane, "zero_candidate_reason", context)

    pending_requirements = _pending_requirements(data)
    pending_audit = require(integrity, "data_pending_audit", "completion_integrity")
    if not isinstance(pending_audit, dict):
        fail("completion_integrity.data_pending_audit must be an object")
    if pending_audit.get("work_continued") is not True:
        fail("completion_integrity.data_pending_audit.work_continued must be true")
    entries = require(pending_audit, "entries", "completion_integrity.data_pending_audit")
    if not isinstance(entries, list):
        fail("completion_integrity.data_pending_audit.entries must be an array")
    seen_entries: set[str] = set()
    for index, entry in enumerate(entries):
        context = f"completion_integrity.data_pending_audit.entries[{index}]"
        if not isinstance(entry, dict):
            fail(f"{context} must be an object")
        lane_id = _non_empty_string(entry, "lane", context)
        if lane_id in seen_entries:
            fail(f"duplicate DATA_PENDING audit entry: {lane_id}")
        seen_entries.add(lane_id)
        if lane_id not in pending_requirements:
            fail(f"unexpected DATA_PENDING audit entry: {lane_id}")
        fields = set(_non_empty_strings(entry.get("missing_fields"), f"{context}.missing_fields"))
        if fields != pending_requirements[lane_id]:
            fail(f"{context}.missing_fields does not match the pending lane")
        _non_empty_string(entry, "owner", context)
        _non_empty_strings(entry.get("available_fields_used"), f"{context}.available_fields_used")
        _non_empty_string(entry, "blocking_scope", context)
        _non_empty_strings(
            entry.get("unaffected_work_completed"), f"{context}.unaffected_work_completed"
        )
        primary_source = _validate_source_attempt(
            require(entry, "primary_attempt", context), repo_root, f"{context}.primary_attempt"
        )
        fallbacks = require(entry, "fallback_attempts", context)
        if not isinstance(fallbacks, list) or not fallbacks:
            fail(f"{context}.fallback_attempts must be a non-empty array")
        sources = {primary_source}
        for fallback_index, fallback in enumerate(fallbacks):
            source = _validate_source_attempt(
                fallback, repo_root, f"{context}.fallback_attempts[{fallback_index}]"
            )
            if source in sources:
                fail(f"{context} source attempts must use distinct sources")
            sources.add(source)
        _validate_pending_responsibility(entry, context)
    if seen_entries != set(pending_requirements):
        fail(
            "completion_integrity.data_pending_audit entries mismatch; "
            f"missing={sorted(set(pending_requirements) - seen_entries)}; "
            f"unexpected={sorted(seen_entries - set(pending_requirements))}"
        )

    fresh_dd_evidence_count = fresh_dd_count + same_run_fresh_dd_reuse_count
    if (
        union_count >= HIGH_DENSITY_UNION_THRESHOLD
        and fresh_dd_evidence_count < HIGH_DENSITY_MIN_FRESH_DD
    ):
        fail(
            f"high-density union ({union_count}) requires at least "
            f"{HIGH_DENSITY_MIN_FRESH_DD} fresh single-security DD artifacts"
        )

    return {
        "union_candidate_count": union_count,
        "triaged_candidate_count": triaged_count,
        "seven_lane_artifact_count": len(artifact_owners),
        "data_pending_lane_count": len(pending_requirements),
        "same_run_fresh_dd_reuse_count": same_run_fresh_dd_reuse_count,
        "fresh_dd_evidence_count": fresh_dd_evidence_count,
        "high_density_min_fresh_dd": (
            HIGH_DENSITY_MIN_FRESH_DD
            if union_count >= HIGH_DENSITY_UNION_THRESHOLD
            else 0
        ),
    }


def _validate_supplemental_common(
    lane: Any,
    repo_root: Path,
    context: str,
    *,
    statuses: set[str] | None = None,
) -> tuple[dict[str, Any], str]:
    if not isinstance(lane, dict):
        fail(f"{context} must be an object")
    status = require(lane, "status", context)
    allowed = statuses or SUPPLEMENTAL_TERMINAL_STATUSES
    if status not in allowed:
        fail(f"{context}.status is invalid: {status!r}")
    check_artifact(repo_root, require(lane, "artifact", context), context)
    if status == "ZERO_WITH_REASON":
        _non_empty_string(lane, "reason", context)
    elif status in {"DATA_PENDING", "DEGRADED_WITH_OWNER"}:
        _validate_pending_responsibility(lane, context)
    return lane, status


def _validate_domestic_broad_style_etf(
    lane: Any, repo_root: Path
) -> dict[str, Any]:
    context = "nightly_supplemental_lanes.domestic_broad_style_etf"
    lane, status = _validate_supplemental_common(lane, repo_root, context)
    counts = {
        key: _non_negative_int(lane, key, context)
        for key in (
            "universe_count",
            "deduplicated_hypotheses",
            "mapped_candidates",
            "underwritten_candidates",
            "new_inquiry_completed",
        )
    }
    if counts["deduplicated_hypotheses"] > counts["universe_count"]:
        fail(f"{context}.deduplicated_hypotheses exceeds universe_count")
    if counts["mapped_candidates"] > counts["universe_count"]:
        fail(f"{context}.mapped_candidates exceeds universe_count")
    if counts["underwritten_candidates"] > counts["mapped_candidates"]:
        fail(f"{context}.underwritten_candidates exceeds mapped_candidates")
    if counts["new_inquiry_completed"] > counts["underwritten_candidates"]:
        fail(f"{context}.new_inquiry_completed exceeds underwritten_candidates")
    if status == "ZERO_WITH_REASON" and any(
        counts[key]
        for key in ("mapped_candidates", "underwritten_candidates", "new_inquiry_completed")
    ):
        fail(f"{context} ZERO_WITH_REASON requires zero mapped/underwritten/inquiry counts")
    return {"status": status, **counts}


def _validate_convertible_bond(lane: Any, repo_root: Path) -> dict[str, Any]:
    context = "nightly_supplemental_lanes.convertible_bond"
    lane, status = _validate_supplemental_common(lane, repo_root, context)
    counts = {
        key: _non_negative_int(lane, key, context)
        for key in (
            "universe_count",
            "screened_candidates",
            "underwritten_candidates",
            "new_inquiry_completed",
        )
    }
    appropriateness = require(lane, "account_appropriateness_status", context)
    if appropriateness not in ACCOUNT_APPROPRIATENESS_STATUSES:
        fail(f"{context}.account_appropriateness_status is invalid: {appropriateness!r}")
    if counts["screened_candidates"] > counts["universe_count"]:
        fail(f"{context}.screened_candidates exceeds universe_count")
    if counts["underwritten_candidates"] > counts["screened_candidates"]:
        fail(f"{context}.underwritten_candidates exceeds screened_candidates")
    if counts["new_inquiry_completed"] > counts["underwritten_candidates"]:
        fail(f"{context}.new_inquiry_completed exceeds underwritten_candidates")
    if status == "ZERO_WITH_REASON" and any(
        counts[key]
        for key in ("screened_candidates", "underwritten_candidates", "new_inquiry_completed")
    ):
        fail(f"{context} ZERO_WITH_REASON requires zero screened/underwritten/inquiry counts")
    return {"status": status, "account_appropriateness_status": appropriateness, **counts}


def _validate_ah_premium(lane: Any, repo_root: Path) -> dict[str, Any]:
    context = "nightly_supplemental_lanes.ah_premium"
    lane, status = _validate_supplemental_common(lane, repo_root, context)
    counts = {
        key: _non_negative_int(lane, key, context)
        for key in (
            "tradable_mapping_count",
            "priority_review_count",
            "underwritten_candidates",
            "new_inquiry_completed",
        )
    }
    if counts["priority_review_count"] > counts["tradable_mapping_count"]:
        fail(f"{context}.priority_review_count exceeds tradable_mapping_count")
    if counts["underwritten_candidates"] > counts["priority_review_count"]:
        fail(f"{context}.underwritten_candidates exceeds priority_review_count")
    if counts["new_inquiry_completed"] > counts["underwritten_candidates"]:
        fail(f"{context}.new_inquiry_completed exceeds underwritten_candidates")
    if status == "ZERO_WITH_REASON" and any(
        counts[key]
        for key in ("priority_review_count", "underwritten_candidates", "new_inquiry_completed")
    ):
        fail(f"{context} ZERO_WITH_REASON requires zero review/underwritten/inquiry counts")
    return {"status": status, **counts}


def _validate_market_flow(lane: Any, repo_root: Path) -> dict[str, Any]:
    context = "nightly_supplemental_lanes.market_flow_microstructure_external"
    lane, status = _validate_supplemental_common(lane, repo_root, context)
    upgraded = _non_negative_int(lane, "upgraded_candidates", context)
    items = require(lane, "coverage_items", context)
    if not isinstance(items, list) or not items:
        fail(f"{context}.coverage_items must be a non-empty array")
    seen: set[str] = set()
    degraded = False
    pending = False
    for index, item in enumerate(items):
        item_context = f"{context}.coverage_items[{index}]"
        if not isinstance(item, dict):
            fail(f"{item_context} must be an object")
        name = _non_empty_string(item, "item", item_context)
        if name in seen:
            fail(f"duplicate market-flow coverage item: {name}")
        seen.add(name)
        item_status = require(item, "status", item_context)
        if item_status not in MARKET_FLOW_ITEM_STATUSES:
            fail(f"{item_context}.status is invalid: {item_status!r}")
        _aware_datetime(require(item, "as_of_bj", item_context), f"{item_context}.as_of_bj")
        if item_status in {"DATA_PENDING", "DEGRADED_WITH_OWNER"}:
            _validate_pending_responsibility(item, item_context)
            pending = pending or item_status == "DATA_PENDING"
            degraded = degraded or item_status == "DEGRADED_WITH_OWNER"
    if seen != MARKET_FLOW_REQUIRED_ITEMS:
        fail(
            f"{context}.coverage_items mismatch; missing={sorted(MARKET_FLOW_REQUIRED_ITEMS - seen)}; "
            f"unexpected={sorted(seen - MARKET_FLOW_REQUIRED_ITEMS)}"
        )
    if pending and status != "DATA_PENDING":
        fail(f"{context}.status must be DATA_PENDING when an item is DATA_PENDING")
    if not pending and degraded and status != "DEGRADED_WITH_OWNER":
        fail(f"{context}.status must be DEGRADED_WITH_OWNER when an item is degraded")
    if not pending and not degraded and status not in {"CLOSED", "ZERO_WITH_REASON"}:
        fail(f"{context}.status must be CLOSED or ZERO_WITH_REASON when all items are covered")
    if status == "ZERO_WITH_REASON" and upgraded:
        fail(f"{context} ZERO_WITH_REASON requires upgraded_candidates=0")
    return {"status": status, "coverage_item_count": len(items), "upgraded_candidates": upgraded}


def _validate_late_disclosure(
    lane: Any,
    repo_root: Path,
    closure_date: date,
    nightly_time_contract: dict[str, Any] | None,
) -> dict[str, Any]:
    context = "nightly_supplemental_lanes.late_disclosure"
    lane, status = _validate_supplemental_common(
        lane,
        repo_root,
        context,
        statuses={"CLOSED", "ZERO_WITH_REASON", "DATA_PENDING"},
    )
    start = _aware_datetime(require(lane, "start_cutoff_bj", context), f"{context}.start_cutoff_bj")
    end = _aware_datetime(require(lane, "end_cutoff_bj", context), f"{context}.end_cutoff_bj")
    start_bj = start.astimezone(BJ)
    end_bj = end.astimezone(BJ)
    decision_date = closure_date
    price_anchor_market_date = closure_date
    as_of_bj = None
    if nightly_time_contract is not None:
        decision_date = date.fromisoformat(nightly_time_contract["decision_date"])
        price_anchor_market_date = date.fromisoformat(
            nightly_time_contract["price_anchor_market_date"]
        )
        as_of_bj = _aware_datetime(
            nightly_time_contract["as_of_bj"], "nightly time contract as_of_bj"
        ).astimezone(BJ)
    if decision_date == price_anchor_market_date:
        if (
            start_bj.date() != closure_date
            or start_bj.time().replace(tzinfo=None) != time(18, 30)
        ):
            fail(f"{context}.start_cutoff_bj must be 18:30 BJ on the closure date")
        if end_bj <= start_bj or end_bj - start_bj > timedelta(hours=14):
            fail(f"{context}.end_cutoff_bj must be after start and within 14 hours")
    else:
        if (
            start_bj.date() != price_anchor_market_date
            or start_bj.time().replace(tzinfo=None) < time(18, 30)
        ):
            fail(
                f"{context}.start_cutoff_bj must be at or after 18:30 BJ on "
                "price_anchor_market_date for a non-trading decision"
            )
        if end_bj <= start_bj or end_bj.date() != decision_date:
            fail(
                f"{context}.end_cutoff_bj must extend through decision_date "
                "for a non-trading decision"
            )
        if as_of_bj is not None and end_bj > as_of_bj:
            fail(f"{context}.end_cutoff_bj cannot be later than closure as_of_bj")
    counts = {
        key: _non_negative_int(lane, key, context)
        for key in ("announcement_count", "security_count", "upgraded_candidates")
    }
    if counts["security_count"] > counts["announcement_count"]:
        fail(f"{context}.security_count exceeds announcement_count")
    if counts["upgraded_candidates"] > counts["security_count"]:
        fail(f"{context}.upgraded_candidates exceeds security_count")
    if status != "DATA_PENDING":
        if counts["announcement_count"] == 0 and status != "ZERO_WITH_REASON":
            fail(f"{context} with zero announcements must use ZERO_WITH_REASON")
        if counts["announcement_count"] > 0 and status == "ZERO_WITH_REASON":
            fail(f"{context} ZERO_WITH_REASON requires announcement_count=0")
    return {
        "status": status,
        "start_cutoff_bj": start.isoformat(),
        "end_cutoff_bj": end.isoformat(),
        **counts,
    }


def _validate_nonmain_incremental(lane: Any, repo_root: Path) -> dict[str, Any]:
    context = "nightly_supplemental_lanes.nonmain_incremental"
    lane, status = _validate_supplemental_common(lane, repo_root, context)
    boards = require(lane, "boards", context)
    if not isinstance(boards, dict):
        fail(f"{context}.boards must be an object")
    if set(boards) != NONMAIN_BOARD_NAMES:
        fail(
            f"{context}.boards mismatch; missing={sorted(NONMAIN_BOARD_NAMES - set(boards))}; "
            f"unexpected={sorted(set(boards) - NONMAIN_BOARD_NAMES)}"
        )
    summaries: dict[str, Any] = {}
    any_pending = False
    any_degraded = False
    for board_name in sorted(NONMAIN_BOARD_NAMES):
        board_context = f"{context}.boards.{board_name}"
        board = boards[board_name]
        if not isinstance(board, dict):
            fail(f"{board_context} must be an object")
        check_artifact(repo_root, require(board, "artifact", board_context), board_context)
        terminal = require(board, "terminal_status", board_context)
        if terminal not in SUPPLEMENTAL_TERMINAL_STATUSES:
            fail(f"{board_context}.terminal_status is invalid: {terminal!r}")
        data_quality = require(board, "data_quality", board_context)
        if data_quality not in NONMAIN_DATA_QUALITY_STATUSES:
            fail(f"{board_context}.data_quality is invalid: {data_quality!r}")
        raw = _non_negative_int(board, "raw_coverage_count", board_context)
        valid = _non_negative_int(board, "valid_coverage_count", board_context)
        upgraded = _non_negative_int(board, "upgraded_candidates", board_context)
        if valid > raw:
            fail(f"{board_context}.valid_coverage_count exceeds raw_coverage_count")
        if upgraded > valid:
            fail(f"{board_context}.upgraded_candidates exceeds valid_coverage_count")
        input_statuses = {
            key: require(board, key, board_context)
            for key in ("code_suffix_status", "name_status", "raw_input_status")
        }
        for key, value in input_statuses.items():
            if value not in NONMAIN_INPUT_STATUSES:
                fail(f"{board_context}.{key} is invalid: {value!r}")
        inputs_complete = all(value == "COMPLETE" for value in input_statuses.values())
        if inputs_complete:
            if data_quality != "COMPLETE":
                fail(f"{board_context} complete inputs require data_quality=COMPLETE")
            if terminal not in {"CLOSED", "ZERO_WITH_REASON"}:
                fail(f"{board_context} complete inputs require CLOSED or ZERO_WITH_REASON")
            if terminal == "ZERO_WITH_REASON":
                _non_empty_string(board, "reason", board_context)
                if upgraded:
                    fail(f"{board_context} ZERO_WITH_REASON requires upgraded_candidates=0")
        else:
            expected_quality = (
                "DATA_PENDING" if terminal == "DATA_PENDING" else "DEGRADED"
            )
            if terminal not in {"DATA_PENDING", "DEGRADED_WITH_OWNER"}:
                fail(
                    f"{board_context} incomplete suffix/name/raw input must be DATA_PENDING "
                    "or DEGRADED_WITH_OWNER"
                )
            if data_quality != expected_quality:
                fail(
                    f"{board_context} incomplete inputs require data_quality={expected_quality}"
                )
            _validate_pending_responsibility(board, board_context)
            any_pending = any_pending or terminal == "DATA_PENDING"
            any_degraded = any_degraded or terminal == "DEGRADED_WITH_OWNER"
        summaries[board_name] = {
            "terminal_status": terminal,
            "data_quality": data_quality,
            "raw_coverage_count": raw,
            "valid_coverage_count": valid,
            "upgraded_candidates": upgraded,
        }
    if any_pending and status != "DATA_PENDING":
        fail(f"{context}.status must be DATA_PENDING when a board is DATA_PENDING")
    if not any_pending and any_degraded and status != "DEGRADED_WITH_OWNER":
        fail(f"{context}.status must be DEGRADED_WITH_OWNER when a board is degraded")
    if not any_pending and not any_degraded and status not in {"CLOSED", "ZERO_WITH_REASON"}:
        fail(f"{context}.status must be CLOSED or ZERO_WITH_REASON when all boards are complete")
    if status == "ZERO_WITH_REASON" and any(
        item["upgraded_candidates"] for item in summaries.values()
    ):
        fail(f"{context} ZERO_WITH_REASON requires zero board upgrades")
    return {"status": status, "boards": summaries}


def validate_nightly_supplemental_lanes(
    data: dict[str, Any],
    repo_root: Path,
    closure_date: date | None,
    nightly_time_contract: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if closure_date is None or closure_date < NIGHTLY_SUPPLEMENTAL_LANES_START_DATE:
        return None
    lanes = require(data, "nightly_supplemental_lanes", "root")
    if not isinstance(lanes, dict):
        fail("nightly_supplemental_lanes must be an object")
    if set(lanes) != set(NIGHTLY_SUPPLEMENTAL_LANE_NAMES):
        fail(
            "nightly_supplemental_lanes keys mismatch; "
            f"missing={sorted(set(NIGHTLY_SUPPLEMENTAL_LANE_NAMES) - set(lanes))}; "
            f"unexpected={sorted(set(lanes) - set(NIGHTLY_SUPPLEMENTAL_LANE_NAMES))}"
        )
    return {
        "domestic_broad_style_etf": _validate_domestic_broad_style_etf(
            lanes["domestic_broad_style_etf"], repo_root
        ),
        "convertible_bond": _validate_convertible_bond(
            lanes["convertible_bond"], repo_root
        ),
        "ah_premium": _validate_ah_premium(lanes["ah_premium"], repo_root),
        "market_flow_microstructure_external": _validate_market_flow(
            lanes["market_flow_microstructure_external"], repo_root
        ),
        "late_disclosure": _validate_late_disclosure(
            lanes["late_disclosure"],
            repo_root,
            closure_date,
            nightly_time_contract,
        ),
        "nonmain_incremental": _validate_nonmain_incremental(
            lanes["nonmain_incremental"], repo_root
        ),
    }


def validate_etf_expression_lane(
    data: dict[str, Any], repo_root: Path, closure_date: date | None
) -> dict[str, Any] | None:
    if closure_date is None or closure_date < ETF_LANE_START_DATE:
        return None

    lane = require(data, "etf_expression_lane", "root")
    if not isinstance(lane, dict):
        fail("etf_expression_lane must be an object")
    status = require(lane, "status", "etf_expression_lane")
    if status not in ETF_LANE_STATUSES:
        fail(f"etf_expression_lane.status is invalid: {status!r}")
    check_artifact(repo_root, require(lane, "artifact", "etf_expression_lane"), "ETF lane")

    counts = {
        key: _non_negative_int(lane, key, "etf_expression_lane")
        for key in ETF_COUNT_FIELDS
    }
    if counts["mapped_etf_candidates"] > (
        counts["source_beta_candidates"] + counts["sector_hypotheses"]
    ):
        fail("mapped_etf_candidates exceeds source candidates plus sector hypotheses")
    if counts["underwritten_etfs"] > counts["mapped_etf_candidates"]:
        fail("underwritten_etfs exceeds mapped_etf_candidates")
    if counts["new_inquiry_completed"] > counts["underwritten_etfs"]:
        fail("new_inquiry_completed exceeds underwritten_etfs")

    if status == "ETF_CLOSED":
        routing = require(lane, "sector_routing", "etf_expression_lane")
        if not isinstance(routing, list) or not routing:
            fail("ETF_CLOSED requires non-empty sector_routing")
        sectors: set[str] = set()
        for index, item in enumerate(routing):
            context = f"etf_expression_lane.sector_routing[{index}]"
            if not isinstance(item, dict):
                fail(f"{context} must be an object")
            sector = require(item, "sector", context)
            if not isinstance(sector, str) or not sector.strip():
                fail(f"{context}.sector must be a non-empty string")
            if sector in sectors:
                fail(f"duplicate ETF sector routing: {sector}")
            sectors.add(sector)
            terminal = item.get("terminal_status", item.get("status"))
            if terminal not in ETF_ROUTING_TERMINALS:
                fail(f"{context} lacks an explicit terminal_status")
            if terminal.endswith("WITH_REASON") and not item.get("reason"):
                fail(f"{context} terminal status requires a non-empty reason")
    elif status == "ETF_DATA_PENDING":
        _non_empty_strings(lane.get("missing_fields"), "etf_expression_lane.missing_fields")
        if not isinstance(lane.get("last_available_date"), str) or not lane["last_available_date"].strip():
            fail("ETF_DATA_PENDING requires last_available_date")
        next_fetch = lane.get("next_fetch")
        if isinstance(next_fetch, dict):
            owner = next_fetch.get("owner", next_fetch.get("responsible"))
            due = next_fetch.get(
                "due_at_bj",
                next_fetch.get("scheduled_at_bj", next_fetch.get("next_attempt_at_bj")),
            )
            if not isinstance(owner, str) or not owner.strip() or not isinstance(due, str) or not due.strip():
                fail("ETF_DATA_PENDING next_fetch requires owner/responsible and scheduled time")
        elif isinstance(next_fetch, str) and next_fetch.strip():
            owner = lane.get("owner", lane.get("responsible"))
            if not isinstance(owner, str) or not owner.strip():
                fail("ETF_DATA_PENDING string next_fetch requires top-level owner/responsible")
        else:
            fail("ETF_DATA_PENDING requires explicit next_fetch responsibility")

    elif status == "ZERO_ETF_CANDIDATE_WITH_REASON":
        _non_negative_int(lane, "coverage_count", "etf_expression_lane")
        reason = lane.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            fail("ZERO_ETF_CANDIDATE_WITH_REASON requires a non-empty reason")
        if counts["mapped_etf_candidates"] or counts["underwritten_etfs"] or counts["new_inquiry_completed"]:
            fail("ZERO_ETF_CANDIDATE_WITH_REASON requires zero mapped/underwritten/inquiry counts")

    return {"status": status, **counts}


def validate_offshore_etf_lane(
    data: dict[str, Any], repo_root: Path, closure_date: date | None
) -> dict[str, Any] | None:
    if closure_date is None or closure_date < OFFSHORE_ETF_LANE_START_DATE:
        return None

    lane = require(data, "offshore_etf_lane", "root")
    if not isinstance(lane, dict):
        fail("offshore_etf_lane must be an object")
    status = require(lane, "status", "offshore_etf_lane")
    if status not in OFFSHORE_ETF_LANE_STATUSES:
        fail(f"offshore_etf_lane.status is invalid: {status!r}")
    check_artifact(
        repo_root,
        require(lane, "artifact", "offshore_etf_lane"),
        "offshore ETF lane",
    )
    counts = {
        key: _non_negative_int(lane, key, "offshore_etf_lane")
        for key in OFFSHORE_ETF_COUNT_FIELDS
    }
    if counts["mapped_etf_candidates"] > counts["universe_count"]:
        fail("offshore mapped_etf_candidates exceeds universe_count")
    if counts["underwritten_etfs"] > counts["mapped_etf_candidates"]:
        fail("offshore underwritten_etfs exceeds mapped_etf_candidates")
    if counts["new_inquiry_completed"] > counts["underwritten_etfs"]:
        fail("offshore new_inquiry_completed exceeds underwritten_etfs")

    if status == "OFFSHORE_ETF_CLOSED":
        routing = require(lane, "regional_routing", "offshore_etf_lane")
        if not isinstance(routing, list) or not routing:
            fail("OFFSHORE_ETF_CLOSED requires non-empty regional_routing")
        hypotheses: set[str] = set()
        for index, item in enumerate(routing):
            context = f"offshore_etf_lane.regional_routing[{index}]"
            if not isinstance(item, dict):
                fail(f"{context} must be an object")
            hypothesis = require(item, "region_or_index", context)
            if not isinstance(hypothesis, str) or not hypothesis.strip():
                fail(f"{context}.region_or_index must be a non-empty string")
            if hypothesis in hypotheses:
                fail(f"duplicate offshore ETF routing: {hypothesis}")
            hypotheses.add(hypothesis)
            terminal = item.get("terminal_status", item.get("status"))
            if terminal not in OFFSHORE_ETF_ROUTING_TERMINALS:
                fail(f"{context} lacks an explicit terminal_status")
            if terminal.endswith("WITH_REASON") and not item.get("reason"):
                fail(f"{context} terminal status requires a non-empty reason")
    elif status == "OFFSHORE_ETF_DATA_PENDING":
        _non_empty_strings(
            lane.get("missing_fields"),
            "offshore_etf_lane.missing_fields",
        )
        if not isinstance(lane.get("last_available_date"), str) or not lane["last_available_date"].strip():
            fail("OFFSHORE_ETF_DATA_PENDING requires last_available_date")
        next_fetch = lane.get("next_fetch")
        if isinstance(next_fetch, dict):
            owner = next_fetch.get("owner", next_fetch.get("responsible"))
            due = next_fetch.get(
                "due_at_bj",
                next_fetch.get("scheduled_at_bj", next_fetch.get("next_attempt_at_bj")),
            )
            if not isinstance(owner, str) or not owner.strip() or not isinstance(due, str) or not due.strip():
                fail("OFFSHORE_ETF_DATA_PENDING next_fetch requires owner and scheduled time")
        else:
            fail("OFFSHORE_ETF_DATA_PENDING requires structured next_fetch responsibility")
    else:
        reason = lane.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            fail("ZERO_OFFSHORE_ETF_CANDIDATE_WITH_REASON requires a non-empty reason")
        if counts["mapped_etf_candidates"] or counts["underwritten_etfs"] or counts["new_inquiry_completed"]:
            fail("ZERO_OFFSHORE_ETF_CANDIDATE_WITH_REASON requires zero mapped/underwritten/inquiry counts")

    if lane.get("includes_active_funds") is not False:
        fail("offshore_etf_lane must explicitly set includes_active_funds=false")
    if lane.get("secondary_market_qdii_quota_gate") is not False:
        fail("offshore_etf_lane must not use QDII quota as a secondary-market eligibility gate")
    return {"status": status, **counts}


def validate_capital_competition_gate(
    data: dict[str, Any],
    repo_root: Path,
    closure_date: date | None,
    candidates: list[dict[str, Any]],
    closure_time_contract: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if closure_date is None or closure_date < CAPITAL_COMPETITION_GATE_START_DATE:
        return None

    context = "capital_competition_gate"
    gate = require(data, context, "root")
    if not isinstance(gate, dict):
        fail(f"{context} must be an object")
    artifact = _non_empty_string(gate, "artifact", context)
    check_artifact(repo_root, artifact, f"{context} competition")
    artifact_path = Path(artifact)
    if not artifact_path.is_absolute():
        artifact_path = repo_root / artifact_path

    report = validate_competition(artifact_path, root=repo_root)
    if report.get("status") != "PASS":
        codes = [item.get("code") for item in report.get("errors", [])]
        fail(
            f"{context} independent validation failed: "
            + json.dumps(codes, ensure_ascii=False)
        )

    competition = json.loads(artifact_path.read_text(encoding="utf-8"))
    competition_time_contract, competition_time_errors = (
        validate_nightly_time_contract(competition, required=True)
    )
    if competition_time_errors:
        fail(
            f"{context} artifact nightly time contract failed: "
            + json.dumps(competition_time_errors, ensure_ascii=False)
        )
    if closure_time_contract is None or competition_time_contract is None:
        fail(f"{context} nightly time contracts are required")
    competition_as_of = _aware_datetime(
        competition.get("as_of_bj"), f"{context}.artifact.as_of_bj"
    )
    closure_as_of = _aware_datetime(
        require(data, "as_of_bj", "root"), "root.as_of_bj"
    )
    if competition_time_contract["decision_date"] != closure_time_contract["decision_date"]:
        fail(
            f"{context} artifact decision_date must equal closure decision date"
        )
    if (
        competition_time_contract["price_anchor_market_date"]
        != closure_time_contract["price_anchor_market_date"]
    ):
        fail(f"{context} artifact price anchor market date must equal closure contract")
    if (
        competition_time_contract["next_a_share_open_bj"]
        != closure_time_contract["next_a_share_open_bj"]
    ):
        fail(f"{context} artifact next A-share open must equal closure contract")
    if competition_as_of > closure_as_of:
        fail(f"{context} artifact as_of_bj cannot be later than closure as_of_bj")

    candidates_by_symbol: dict[str, dict[str, Any]] = {}
    closure_positive_centers: dict[str, float] = {}
    for candidate in candidates:
        symbol = candidate.get("symbol")
        if isinstance(symbol, str):
            candidates_by_symbol[symbol] = candidate
        center = candidate.get("post_inquiry_expected_return_pct")
        if not isinstance(center, (int, float)) or isinstance(center, bool):
            center = candidate.get("dd_expected_return_pct")
        if (
            isinstance(symbol, str)
            and isinstance(center, (int, float))
            and not isinstance(center, bool)
            and float(center) > 0
        ):
            closure_positive_centers[symbol] = float(center)

    mapping = gate.get("candidate_mapping")
    if not isinstance(mapping, list):
        fail(f"{context}.candidate_mapping must be an array")
    mapping_by_symbol: dict[str, tuple[str, str]] = {}
    mapped_candidate_ids: set[str] = set()
    for index, item in enumerate(mapping):
        item_context = f"{context}.candidate_mapping[{index}]"
        if not isinstance(item, dict):
            fail(f"{item_context} must be an object")
        symbol = _non_empty_string(item, "symbol", item_context)
        candidate_id = _non_empty_string(
            item, "competition_candidate_id", item_context
        )
        comparison_basis = item.get("comparison_basis", "RESEARCH_CENTER")
        if comparison_basis not in CAPITAL_COMPARISON_BASES:
            fail(
                f"{item_context}.comparison_basis must be one of "
                f"{sorted(CAPITAL_COMPARISON_BASES)!r}"
            )
        if symbol in mapping_by_symbol:
            fail(f"{context}.candidate_mapping has duplicate symbol: {symbol}")
        if candidate_id in mapped_candidate_ids:
            fail(
                f"{context}.candidate_mapping has duplicate competition_candidate_id: {candidate_id}"
            )
        mapping_by_symbol[symbol] = (candidate_id, comparison_basis)
        mapped_candidate_ids.add(candidate_id)

    expected_symbols = set(closure_positive_centers)
    actual_symbols = set(mapping_by_symbol)
    if actual_symbols != expected_symbols:
        fail(
            f"{context} positive-center symbol coverage mismatch: "
            f"expected={sorted(expected_symbols)!r} actual={sorted(actual_symbols)!r}"
        )

    alternatives = competition.get("alternatives")
    if not isinstance(alternatives, list):
        fail(f"{context} artifact alternatives must be an array")
    alternatives_by_id = {
        item.get("candidate_id"): item
        for item in alternatives
        if isinstance(item, dict) and isinstance(item.get("candidate_id"), str)
    }
    declared_positive = set(
        (competition.get("capital_competition") or {}).get(
            "positive_center_candidate_ids"
        )
        or []
    )
    for symbol, expected_center in closure_positive_centers.items():
        candidate_id, comparison_basis = mapping_by_symbol[symbol]
        alternative = alternatives_by_id.get(candidate_id)
        if not isinstance(alternative, dict):
            fail(
                f"{context} mapping references unknown competition candidate: {candidate_id}"
            )
        if alternative.get("symbol") != symbol:
            fail(
                f"{context} symbol/candidate mapping mismatch: {symbol} -> {candidate_id}"
            )
        if alternative.get("asset_class") not in RISKY_ASSET_CLASSES:
            fail(f"{context} mapped candidate is not a risky asset: {candidate_id}")
        if candidate_id not in declared_positive:
            fail(
                f"{context} mapped positive center is absent from positive_center_candidate_ids: {candidate_id}"
            )
        actual_center_field = "research_central_after_cost_return_pct"
        if comparison_basis == "CIO_NORMALIZED_POST_INQUIRY":
            closure_candidate = candidates_by_symbol[symbol]
            post_inquiry_center = closure_candidate.get(
                "post_inquiry_expected_return_pct"
            )
            if isinstance(post_inquiry_center, bool) or not isinstance(
                post_inquiry_center, (int, float)
            ):
                fail(
                    f"{context} normalized post-inquiry basis requires numeric "
                    f"post_inquiry_expected_return_pct for {symbol}"
                )
            inquiry_status = closure_candidate.get("inquiry_status")
            if inquiry_status not in NORMALIZED_POST_INQUIRY_STATUSES:
                fail(
                    f"{context} normalized post-inquiry basis requires COMPLETE or "
                    f"valid prior inquiry for {symbol}, got {inquiry_status!r}"
                )
            if not isinstance(alternative.get("normalization_bridge"), dict):
                fail(
                    f"{context} normalized post-inquiry basis requires a fully "
                    f"validated normalization_bridge for {candidate_id}"
                )
            expected_center = float(post_inquiry_center)
            actual_center_field = "cio_normalized_expected_return_pct"

        actual_center = alternative.get(actual_center_field)
        if isinstance(actual_center, bool) or not isinstance(
            actual_center, (int, float)
        ):
            fail(
                f"{context} mapped candidate {actual_center_field} must be numeric: "
                f"{candidate_id}"
            )
        if abs(float(actual_center) - expected_center) > CAPITAL_CENTER_TOLERANCE_PCT:
            fail(
                f"{context} center mismatch for {symbol}: "
                f"basis={comparison_basis} closure={expected_center} "
                f"competition={float(actual_center)}"
            )

    return {
        "status": "PASS",
        "artifact": artifact,
        "as_of_bj": competition.get("as_of_bj"),
        "market_date": competition_time_contract["market_date"],
        "closure_date": competition_time_contract["closure_date"],
        "next_a_share_open_bj": competition_time_contract[
            "next_a_share_open_bj"
        ],
        "positive_center_candidate_count": len(closure_positive_centers),
        "mapped_candidate_count": len(mapping_by_symbol),
        "independent_validation_status": report.get("status"),
    }


def validate_research_funnel_gate(
    data: dict[str, Any],
    repo_root: Path,
    closure_date: date | None,
    candidates: list[dict[str, Any]],
    exclusions: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Bind current closures to an independently validated selection lineage."""

    if closure_date is None or closure_date < FUNNEL_GATE_START_DATE:
        return None

    funnel_ref = _non_empty_string(data, "funnel_ref", "root")
    check_artifact(repo_root, funnel_ref, "research funnel")
    funnel_path = Path(funnel_ref)
    if not funnel_path.is_absolute():
        funnel_path = repo_root / funnel_path
    report = validate_funnel(funnel_path, root=repo_root)

    if report["market_date"] != closure_date.isoformat():
        fail("research funnel market_date must equal closure date")
    if closure_date == FUNNEL_GATE_START_DATE and report["mode"] != "RECOVERY":
        fail("2026-09-09 research closure requires a truthful RECOVERY funnel")
    if closure_date > FUNNEL_GATE_START_DATE and report.get("schema_version") not in {
        FUNNEL_SUBSTANCE_SCHEMA_VERSION,
        FUNNEL_LIGHT_SCHEMA_VERSION,
    }:
        fail(
            f"{closure_date.isoformat()} research closure requires "
            f"{FUNNEL_SUBSTANCE_SCHEMA_VERSION} or {FUNNEL_LIGHT_SCHEMA_VERSION}"
        )
    funnel_as_of = _aware_datetime(report["as_of_bj"], "research funnel as_of_bj")
    closure_as_of = _aware_datetime(
        require(data, "as_of_bj", "root"), "root.as_of_bj"
    )
    if funnel_as_of > closure_as_of:
        fail("research funnel as_of_bj cannot be later than closure as_of_bj")

    routed = {
        route: set(symbols) for route, symbols in report["routed_symbols"].items()
    }
    if report.get("schema_version") == FUNNEL_LIGHT_SCHEMA_VERSION:
        all_input_symbols = set(
            report.get("promoted_symbols", {}).get("economic_screen", [])
        )
    else:
        all_input_symbols = set().union(*routed.values()) if routed else set()
    for index, candidate in enumerate(candidates):
        symbol = candidate.get("symbol")
        if symbol not in all_input_symbols:
            fail(f"candidate[{index}] {symbol!r} is absent from research funnel inputs")
        dd_status = candidate.get("dd_status")
        lineage = candidate.get("value_lineage")
        if dd_status == "FRESH_COMPLETE" and symbol not in (
            routed.get("NEW_DD", set())
            | routed.get("RECOVERY_PREEXISTING_DD", set())
        ):
            fail(f"{symbol} fresh DD lacks a selection-time funnel route")
        if lineage == "VALID_OLD_MODEL_REUSED" and symbol not in routed.get(
            "REUSE_MODEL", set()
        ):
            fail(f"{symbol} old-model reuse lacks a funnel reuse route")

    for index, item in enumerate(exclusions):
        symbol = item.get("symbol")
        if symbol not in all_input_symbols:
            fail(f"excluded[{index}] {symbol!r} is absent from research funnel inputs")

    completion = data.get("completion_integrity")
    if isinstance(completion, dict):
        union_count = completion.get("union_candidate_count")
        if union_count != report["input_candidate_count"]:
            fail(
                "research funnel unique candidate count does not match "
                f"completion_integrity: funnel={report['input_candidate_count']} "
                f"closure={union_count!r}"
            )

    return {
        "status": report["status"],
        "artifact": funnel_ref,
        "mode": report["mode"],
        "schema_version": report["schema_version"],
        "as_of_bj": report["as_of_bj"],
        "input_candidate_count": report["input_candidate_count"],
        "batch_count": report["batch_count"],
        "externally_signaled_symbol_count": report[
            "externally_signaled_symbol_count"
        ],
    }


def validate(path: Path, *, repo_root: Path | None = None) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        fail("root must be an object")

    repo_root = (repo_root or Path(__file__).resolve().parent.parent).resolve()
    parsed_date = _closure_date(data, path)
    gate_status = require(data, "gate_status", "root")
    if gate_status != "CLOSED":
        fail(f"gate_status must be CLOSED, got {gate_status!r}")

    closure_time_contract, closure_time_errors = validate_nightly_time_contract(
        data,
        required=(
            parsed_date is not None
            and parsed_date >= CAPITAL_COMPETITION_GATE_START_DATE
        ),
    )
    if closure_time_errors:
        fail(
            "nightly market time contract failed: "
            + json.dumps(closure_time_errors, ensure_ascii=False)
        )
    if (
        closure_time_contract is not None
        and parsed_date is not None
        and closure_time_contract["decision_date"] != parsed_date.isoformat()
    ):
        fail("root.date and root.decision_date must identify the same research run")

    scope = require(data, "scope", "root")
    if not isinstance(scope, dict):
        fail("scope must be an object")
    legacy_summary = (
        parsed_date is not None
        and parsed_date < ETF_LANE_START_DATE
        and ("candidates" not in data or "excluded_substantive_opportunities" not in data)
    )
    if legacy_summary:
        substantive_count = scope.get(
            "substantive_opportunities", scope.get("substantive_opportunity_count")
        )
        if isinstance(substantive_count, bool) or not isinstance(substantive_count, int) or substantive_count < 0:
            fail("legacy scope requires non-negative substantive opportunity count")
        return {
            "date": data.get("date"),
            "gate_status": gate_status,
            "legacy_schema_compatible": True,
            "substantive_opportunities": substantive_count,
        }

    candidates = require(data, "candidates", "root")
    exclusions = require(data, "excluded_substantive_opportunities", "root")
    if not isinstance(candidates, list) or not isinstance(exclusions, list):
        fail("scope must be an object; candidates and exclusions must be arrays")

    final_count = require(scope, "final_underwriting_set", "scope")
    excluded_count = require(scope, "excluded_substantive_count", "scope")
    substantive_count = require(scope, "substantive_opportunities", "scope")
    if len(candidates) != final_count:
        fail(f"candidate count {len(candidates)} != final_underwriting_set {final_count}")
    if len(exclusions) != excluded_count:
        fail(f"exclusion count {len(exclusions)} != excluded_substantive_count {excluded_count}")
    if final_count + excluded_count != substantive_count:
        fail("final_underwriting_set + excluded_substantive_count != substantive_opportunities")

    symbols: set[str] = set()
    fresh_dd_count = 0
    old_model_count = 0
    new_inquiry_count = 0
    dd_artifact_owners: dict[str, str] = {}
    inquiry_artifact_owners: dict[str, str] = {}

    for index, candidate in enumerate(candidates):
        context = f"candidate[{index}]"
        if not isinstance(candidate, dict):
            fail(f"{context} must be an object")
        symbol = require(candidate, "symbol", context)
        if symbol in symbols:
            fail(f"duplicate candidate symbol: {symbol}")
        symbols.add(symbol)

        lineage = require(candidate, "value_lineage", context)
        if lineage == "SCREENING_ESTIMATE":
            fail(f"{symbol} uses prohibited SCREENING_ESTIMATE lineage")
        require(candidate, "final_status", context)
        dd_required = bool(require(candidate, "dd_required", context))
        inquiry_required = bool(require(candidate, "inquiry_required", context))
        dd_status = require(candidate, "dd_status", context)
        inquiry_status = require(candidate, "inquiry_status", context)

        source_artifact = candidate.get("source_artifact")
        if source_artifact:
            check_artifact(repo_root, source_artifact, f"{symbol} source")

        if dd_status == "FRESH_COMPLETE":
            fresh_dd_count += 1
            dd_artifact = candidate.get("dd_artifact")
            check_artifact(repo_root, dd_artifact, f"{symbol} DD")
            if parsed_date is not None and parsed_date >= SINGLE_SECURITY_ARTIFACT_START_DATE:
                prior_symbol = dd_artifact_owners.get(dd_artifact)
                if prior_symbol is not None:
                    fail(
                        f"DD artifact must be single-security: {dd_artifact!r} "
                        f"is shared by {prior_symbol} and {symbol}"
                    )
                dd_artifact_owners[dd_artifact] = symbol
        if lineage == "VALID_OLD_MODEL_REUSED":
            old_model_count += 1
            check_artifact(repo_root, candidate.get("dd_artifact"), f"{symbol} old model")
        if dd_required and dd_status != "FRESH_COMPLETE":
            fail(f"{symbol} requires fresh DD but dd_status={dd_status!r}")

        dd_return = candidate.get("dd_expected_return_pct")
        if dd_status == "FRESH_COMPLETE" and not isinstance(dd_return, (int, float)):
            fail(f"{symbol} fresh DD lacks numeric dd_expected_return_pct")
        if dd_status == "FRESH_COMPLETE" and dd_return <= 0 and inquiry_required:
            fail(f"{symbol} has non-positive DD return but inquiry_required=true")

        if inquiry_required:
            if not isinstance(dd_return, (int, float)) or dd_return <= 0:
                fail(f"{symbol} inquiry requires strictly positive DD expected return")
            if inquiry_status != "COMPLETE":
                fail(f"{symbol} inquiry_required=true but inquiry_status={inquiry_status!r}")
            inquiry_artifact = candidate.get("inquiry_artifact")
            check_artifact(repo_root, inquiry_artifact, f"{symbol} inquiry")
            if parsed_date is not None and parsed_date >= SINGLE_SECURITY_ARTIFACT_START_DATE:
                prior_symbol = inquiry_artifact_owners.get(inquiry_artifact)
                if prior_symbol is not None:
                    fail(
                        f"inquiry artifact must be single-security: {inquiry_artifact!r} "
                        f"is shared by {prior_symbol} and {symbol}"
                    )
                inquiry_artifact_owners[inquiry_artifact] = symbol
            if not isinstance(candidate.get("post_inquiry_expected_return_pct"), (int, float)):
                fail(f"{symbol} completed inquiry lacks post_inquiry_expected_return_pct")
        elif isinstance(dd_return, (int, float)) and dd_return > 0 and inquiry_status == "NOT_REQUIRED":
            if not candidate.get("no_inquiry_reason"):
                fail(f"{symbol} positive DD/model return lacks no_inquiry_reason")

        if inquiry_status == "COMPLETE":
            new_inquiry_count += 1
        elif inquiry_status == "VALID_PRIOR_INQUIRY_REUSED":
            check_artifact(repo_root, candidate.get("inquiry_artifact"), f"{symbol} prior inquiry")

    exclusion_symbols: set[str] = set()
    for index, item in enumerate(exclusions):
        context = f"excluded[{index}]"
        if not isinstance(item, dict):
            fail(f"{context} must be an object")
        symbol = require(item, "symbol", context)
        if symbol in symbols or symbol in exclusion_symbols:
            fail(f"duplicate or overlapping excluded symbol: {symbol}")
        exclusion_symbols.add(symbol)
        if not require(item, "reason", context):
            fail(f"{symbol} exclusion reason is empty")
        check_artifact(repo_root, require(item, "source_artifact", context), f"{symbol} exclusion source")

    if fresh_dd_count != require(scope, "fresh_dd_completed", "scope"):
        fail(f"fresh DD count {fresh_dd_count} does not match scope")
    if old_model_count != require(scope, "valid_old_models_reused", "scope"):
        fail(f"old model count {old_model_count} does not match scope")
    if new_inquiry_count != require(scope, "new_inquiry_completed", "scope"):
        fail(f"new inquiry count {new_inquiry_count} does not match scope")

    etf_lane = validate_etf_expression_lane(data, repo_root, parsed_date)
    offshore_etf_lane = validate_offshore_etf_lane(data, repo_root, parsed_date)
    nightly_supplemental_lanes = validate_nightly_supplemental_lanes(
        data, repo_root, parsed_date, closure_time_contract
    )
    same_run_fresh_dd_reuse_credit = same_run_superseded_fresh_dd_reuse_credit(
        data,
        candidates,
        repo_root,
        parsed_date,
    )
    completion_integrity = validate_completion_integrity(
        data,
        repo_root,
        parsed_date,
        substantive_count=substantive_count,
        fresh_dd_count=fresh_dd_count,
        same_run_fresh_dd_reuse_count=same_run_fresh_dd_reuse_credit["count"],
    )
    capital_competition_gate = validate_capital_competition_gate(
        data,
        repo_root,
        parsed_date,
        candidates,
        closure_time_contract,
    )
    research_funnel_gate = validate_research_funnel_gate(
        data,
        repo_root,
        parsed_date,
        candidates,
        exclusions,
    )

    result = {
        "date": data.get("date"),
        "gate_status": gate_status,
        "substantive_opportunities": substantive_count,
        "final_underwriting_set": final_count,
        "fresh_dd_completed": fresh_dd_count,
        "valid_old_models_reused": old_model_count,
        "new_inquiry_completed": new_inquiry_count,
        "excluded_substantive_count": excluded_count,
        "same_run_fresh_dd_reuse_credit": same_run_fresh_dd_reuse_credit,
    }
    if etf_lane is not None:
        result["etf_expression_lane"] = etf_lane
    if offshore_etf_lane is not None:
        result["offshore_etf_lane"] = offshore_etf_lane
    if nightly_supplemental_lanes is not None:
        result["nightly_supplemental_lanes"] = nightly_supplemental_lanes
    if completion_integrity is not None:
        result["completion_integrity"] = completion_integrity
    if capital_competition_gate is not None:
        result["capital_competition_gate"] = capital_competition_gate
    if research_funnel_gate is not None:
        result["research_funnel_gate"] = research_funnel_gate
    if closure_time_contract is not None:
        result.update(closure_time_contract)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    try:
        result = validate(args.path.resolve(), repo_root=args.root)
        print("[RESEARCH_CLOSURE_GATE] PASS")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[RESEARCH_CLOSURE_GATE] BLOCKED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
