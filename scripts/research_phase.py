#!/usr/bin/env python3
"""Persistent, input-bound phase control for CIO research runs.

This module enforces ordering and artifact lineage.  It never chooses an
investment threshold, security, DD count, inquiry count, or capital outcome.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Iterable
import uuid

from validate_research_funnel import (
    DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION,
    FUNNEL_LIGHT_SCHEMA_VERSION,
    FUNNEL_SUBSTANCE_SCHEMA_VERSION,
    _light_binding,
    _light_dispatch,
    validate_funnel,
    validate_screening_checkpoint,
)
from validate_cio_capital_competition import validate_competition


SCHEMA = "research-phase-run-v1"
LIGHT_SCHEMA = "research-phase-run-v2"
POINTER_SCHEMA = "research-phase-active-pointer-v1"
DD_PLAN_SCHEMA = "research-dd-plan-v1"
LIGHT_DD_ROUND_SCHEMA = "research-dd-round-v2"
INQUIRY_PLAN_SCHEMA = "research-inquiry-plan-v1"
LIGHT_INQUIRY_ROUND_SCHEMA = "research-inquiry-round-v2"
BJ = timezone(timedelta(hours=8))
PHASES = (
    "ECONOMIC_SCREEN",
    "DD_AUTHORIZATION",
    "DD_RESEARCH",
    "INQUIRY_AUTHORIZATION",
    "INQUIRY_RESEARCH",
    "CAPITAL_COMPARISON",
    "FINAL_RELEASE_READY",
    "TERMINATED_STRUCTURAL_INVALID",
)
TERMINAL_PHASES = {"TERMINATED_STRUCTURAL_INVALID"}
PERMIT_TOKEN = re.compile(r"\bRESEARCH_PHASE_PERMIT=([A-Za-z0-9._:-]+)\b")
TASK_HASH_TOKEN = re.compile(r"\bRESEARCH_PHASE_TASK_SHA256=([a-fA-F0-9]{64})\b")
SCOPE_TOKEN = re.compile(r"\bRESEARCH_PHASE_SCOPE_SYMBOLS=(\d{6}\.(?:SZ|SH|BJ))\b", re.I)
SYMBOL = re.compile(r"(?<!\d)(\d{6}\.(?:SZ|SH|BJ))(?!\w)", re.IGNORECASE)
FORMAL_TASK_NAME = re.compile(
    r"^rp_(dd|inquiry)_([0-9a-f]{8}_[0-9a-f]{4}_[0-9a-f]{4}_[0-9a-f]{4}_[0-9a-f]{12})$"
)
DESKTOP_ENCRYPTED_MESSAGE = re.compile(r"^gAAAAA[A-Za-z0-9_-]{80,}={0,2}$")
EMPLOYEE_FORBIDDEN_PHASE_COMMANDS = (
    "begin",
    "accept-screen",
    "authorize-dd",
    "record-dispatch",
    "resign-failed-dispatch",
    "withdraw-reuse",
    "authorize-revision",
    "return-for-correction",
    "migrate-rejected-draft",
    "revoke-unreviewed-result",
    "rearm-correction",
    "accept-result",
    "close-dd",
    "close-inquiry",
    "accept-capital",
    "record-evidence",
    "reopen-input",
    "repair-reopen-contract",
    "terminate-structural",
    "activate-successor",
)
DEFAULT_POINTER = Path(".codex/research_phase_active.json")
REJECTED_DRAFT_ARCHIVE = Path(
    "research/notes/2026-09-11_dispatch_funnel_contract/rejected_drafts"
)


def fail(message: str) -> None:
    raise ValueError(message)


def now_bj() -> datetime:
    return datetime.now(BJ)


def parse_bj(value: Any, context: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        fail(f"{context} must be a non-empty timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        fail(f"{context} is not an ISO timestamp: {exc}")
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(hours=8):
        fail(f"{context} must use Beijing UTC+08:00")
    return parsed


def repo_root(root: Path | None = None) -> Path:
    return (root or Path(__file__).resolve().parent.parent).resolve()


def resolve_repo_path(
    root: Path, value: str | Path, context: str, *, must_exist: bool = True
) -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        fail(f"{context} must be a non-empty repository path")
    path = Path(value)
    path = path.resolve() if path.is_absolute() else (root / path).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        fail(f"{context} escapes repository root: {value}")
    if must_exist and not path.is_file():
        fail(f"{context} does not exist: {value}")
    return path


def repo_ref(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root).as_posix()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_hash(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def read_json(path: Path, context: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"{context} is not valid UTF-8 JSON: {exc}")
    if not isinstance(value, dict):
        fail(f"{context} root must be an object")
    return value


def atomic_write_json(path: Path, value: dict[str, Any], root: Path) -> None:
    path = resolve_repo_path(root, path, "output", must_exist=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    if read_json(temp, "temporary write") != value:
        fail("temporary JSON read-back differs")
    temp.replace(path)
    if read_json(path, "final write") != value:
        fail("final JSON read-back differs")


def artifact_binding(root: Path, value: str | Path, context: str) -> dict[str, str]:
    path = resolve_repo_path(root, value, context)
    return {"ref": repo_ref(root, path), "sha256": sha256(path)}


def archive_rejected_draft(
    root: Path,
    permit_id: str,
    source: dict[str, str],
) -> dict[str, str]:
    """Copy a rejected mutable draft to a content-addressed immutable audit path."""

    source_path = resolve_repo_path(root, source.get("ref"), "rejected DD draft")
    expected = source.get("sha256")
    if not isinstance(expected, str) or sha256(source_path) != expected:
        fail("rejected DD draft changed before immutable archival")
    suffix = source_path.suffix.lower() or ".txt"
    archive_path = resolve_repo_path(
        root,
        REJECTED_DRAFT_ARCHIVE / permit_id / f"{expected}{suffix}",
        "rejected DD draft archive",
        must_exist=False,
    )
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    if archive_path.exists():
        if not archive_path.is_file() or sha256(archive_path) != expected:
            fail("rejected DD draft archive collision or hash mismatch")
    else:
        temp = archive_path.with_suffix(archive_path.suffix + ".tmp")
        temp.write_bytes(source_path.read_bytes())
        if sha256(temp) != expected:
            fail("rejected DD draft archive read-back hash mismatch")
        temp.replace(archive_path)
    return {"ref": repo_ref(root, archive_path), "sha256": expected}


def artifact_manifest(
    root: Path, values: Iterable[str | Path], context: str
) -> list[dict[str, str]]:
    paths = {
        resolve_repo_path(root, value, context).resolve()
        for value in values
    }
    return [
        artifact_binding(root, path, context)
        for path in sorted(paths, key=lambda item: repo_ref(root, item))
    ]


def _history_event(
    state: dict[str, Any], event_type: str, at: datetime, details: dict[str, Any]
) -> dict[str, Any]:
    previous = state.get("history", [])[-1]["event_hash"] if state.get("history") else None
    event = {
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "at_bj": at.isoformat(),
        "previous_event_hash": previous,
        "details": details,
    }
    event["event_hash"] = canonical_hash(event)
    return event


def _seal_state(state: dict[str, Any]) -> dict[str, Any]:
    state = deepcopy(state)
    state.pop("state_digest", None)
    state["state_digest"] = canonical_hash(state)
    return state


def _write_state(path: Path, state: dict[str, Any], root: Path) -> dict[str, Any]:
    state = deepcopy(state)
    state["revision"] = int(state.get("revision", 0)) + 1
    state["updated_at_bj"] = now_bj().isoformat()
    sealed = _seal_state(state)
    atomic_write_json(path, sealed, root)
    return load_state(path, root=root)


def _verify_history(state: dict[str, Any]) -> None:
    previous = None
    history = state.get("history")
    if not isinstance(history, list) or not history:
        fail("phase state history must be a non-empty array")
    for index, event in enumerate(history):
        if not isinstance(event, dict):
            fail(f"history[{index}] must be an object")
        if event.get("previous_event_hash") != previous:
            fail(f"history[{index}] previous hash mismatch")
        declared = event.get("event_hash")
        unsigned = dict(event)
        unsigned.pop("event_hash", None)
        if declared != canonical_hash(unsigned):
            fail(f"history[{index}] event hash mismatch")
        previous = declared


def _verify_structural_termination(state: dict[str, Any]) -> None:
    termination = state.get("termination")
    is_terminal = state.get("current_phase") in TERMINAL_PHASES
    if not is_terminal:
        if termination is not None:
            fail("non-terminal phase state cannot declare termination")
        return
    if state.get("schema_version") != LIGHT_SCHEMA:
        fail("structural termination is only supported for research-phase-run-v2")
    if not isinstance(termination, dict):
        fail("terminal phase state requires a termination audit object")
    if termination.get("status") != "TERMINATED_STRUCTURAL_INVALID":
        fail("termination status does not match current_phase")
    prior_phase = termination.get("prior_phase")
    if prior_phase not in set(PHASES) - TERMINAL_PHASES - {"FINAL_RELEASE_READY"}:
        fail("termination prior_phase must be an unfinished research phase")
    old_digest = termination.get("old_state_digest")
    if not isinstance(old_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", old_digest):
        fail("termination old_state_digest must be a lowercase sha256")
    if not isinstance(termination.get("operator"), str) or not termination["operator"].strip():
        fail("termination operator must be non-empty")
    if not isinstance(termination.get("reason"), str) or len(termination["reason"].strip()) < 20:
        fail("termination reason is not substantive")
    parse_bj(termination.get("terminated_at_bj"), "termination.terminated_at_bj")
    boundary = termination.get("successor_boundary")
    if not isinstance(boundary, dict):
        fail("termination successor_boundary must be an object")
    boundary_id = boundary.get("boundary_id")
    unsigned_boundary = dict(boundary)
    unsigned_boundary.pop("boundary_id", None)
    if boundary_id != canonical_hash(unsigned_boundary):
        fail("termination successor boundary digest mismatch")
    manifest = boundary.get("input_manifest")
    if not isinstance(manifest, list) or not manifest:
        fail("termination successor boundary input_manifest must be non-empty")
    if boundary.get("input_manifest_hash") != canonical_hash(manifest):
        fail("termination successor boundary input manifest hash mismatch")
    if boundary.get("prior_work_migrated") is not False:
        fail("termination successor boundary must forbid prior-work migration")
    history = state.get("history", [])
    if not history or history[-1].get("event_type") != "STRUCTURAL_RUN_TERMINATED":
        fail("terminal phase state must end with STRUCTURAL_RUN_TERMINATED")
    if history[-1].get("details") != termination:
        fail("termination audit differs from its history event")
    pre_revision = termination.get("pre_termination_revision")
    pre_updated_at = termination.get("pre_termination_updated_at_bj")
    if not isinstance(pre_revision, int) or pre_revision < 0:
        fail("termination pre_termination_revision is invalid")
    parse_bj(pre_updated_at, "termination.pre_termination_updated_at_bj")
    reconstructed = deepcopy(state)
    reconstructed.pop("state_digest", None)
    reconstructed.pop("termination", None)
    reconstructed["current_phase"] = prior_phase
    reconstructed["revision"] = pre_revision
    reconstructed["updated_at_bj"] = pre_updated_at
    reconstructed["history"] = reconstructed["history"][:-1]
    if canonical_hash(reconstructed) != old_digest:
        fail("termination old_state_digest does not reconstruct the pre-termination run")


def _iter_bindings(state: dict[str, Any]) -> Iterable[tuple[str, dict[str, str]]]:
    for index, item in enumerate(state.get("input_manifest", [])):
        yield f"input_manifest[{index}]", item
    authority = state.get("authority_binding")
    if isinstance(authority, dict):
        yield "authority_binding", authority
    for index, item in enumerate(state.get("evidence_manifest", [])):
        yield f"evidence_manifest[{index}]", item
    screening = state.get("screening_credential")
    if isinstance(screening, dict):
        yield "screening_credential.checkpoint", screening.get("checkpoint", {})
    plan = state.get("dd_plan")
    if isinstance(plan, dict):
        yield "dd_plan.plan", plan.get("plan", {})
        for index, item in enumerate(plan.get("entries", [])):
            if isinstance(item, dict):
                for key in ("task", "validity_recheck"):
                    if isinstance(item.get(key), dict):
                        yield f"dd_plan.entries[{index}].{key}", item[key]
    for permit_id, permit in state.get("permits", {}).items():
        if not isinstance(permit, dict):
            continue
        for key in (
            "task",
            "revision_task",
            "correction_task",
            "rejected_artifact",
            "rejected_artifact_migration_evidence",
            "failure_evidence",
        ):
            if isinstance(permit.get(key), dict):
                yield f"permits.{permit_id}.{key}", permit[key]
        for index, result in enumerate(permit.get("results", [])):
            if isinstance(result, dict) and isinstance(result.get("artifact"), dict):
                yield f"permits.{permit_id}.results[{index}]", result["artifact"]
        for index, result in enumerate(permit.get("revoked_results", [])):
            if isinstance(result, dict) and isinstance(result.get("artifact"), dict):
                yield f"permits.{permit_id}.revoked_results[{index}]", result["artifact"]
        for index, migration in enumerate(permit.get("rejected_artifact_migrations", [])):
            if isinstance(migration, dict) and isinstance(migration.get("evidence"), dict):
                yield f"permits.{permit_id}.rejected_artifact_migrations[{index}].evidence", migration["evidence"]
    for permit_id, permit in state.get("invalidated_permits", {}).items():
        if not isinstance(permit, dict):
            continue
        for key in (
            "task",
            "revision_task",
            "correction_task",
            "rejected_artifact",
            "rejected_artifact_migration_evidence",
            "failure_evidence",
        ):
            if isinstance(permit.get(key), dict):
                yield f"invalidated_permits.{permit_id}.{key}", permit[key]
        for index, result in enumerate(permit.get("results", [])):
            if isinstance(result, dict) and isinstance(result.get("artifact"), dict):
                yield f"invalidated_permits.{permit_id}.results[{index}]", result["artifact"]
        for index, result in enumerate(permit.get("revoked_results", [])):
            if isinstance(result, dict) and isinstance(result.get("artifact"), dict):
                yield f"invalidated_permits.{permit_id}.revoked_results[{index}]", result["artifact"]
        for index, migration in enumerate(permit.get("rejected_artifact_migrations", [])):
            if isinstance(migration, dict) and isinstance(migration.get("evidence"), dict):
                yield f"invalidated_permits.{permit_id}.rejected_artifact_migrations[{index}].evidence", migration["evidence"]
    for index, withdrawal in enumerate(state.get("withdrawn_reuse", [])):
        if not isinstance(withdrawal, dict):
            continue
        if isinstance(withdrawal.get("evidence"), dict):
            yield f"withdrawn_reuse[{index}].evidence", withdrawal["evidence"]
        original = withdrawal.get("original_entry")
        if isinstance(original, dict) and isinstance(original.get("validity_recheck"), dict):
            yield f"withdrawn_reuse[{index}].original_entry.validity_recheck", original[
                "validity_recheck"
            ]
    inquiry = state.get("inquiry_plan")
    if isinstance(inquiry, dict):
        yield "inquiry_plan.plan", inquiry.get("plan", {})
    capital = state.get("capital_acceptance")
    if isinstance(capital, dict):
        yield "capital_acceptance.funnel", capital.get("funnel", {})
        yield "capital_acceptance.competition", capital.get("competition", {})
    for index, binding in enumerate(state.get("light_bindings", [])):
        if isinstance(binding, dict):
            yield f"light_bindings[{index}]", binding


def load_state(
    path: Path,
    *,
    root: Path | None = None,
    verify_dependencies: bool = True,
    verify_input_contract: bool = True,
) -> dict[str, Any]:
    root = repo_root(root)
    path = resolve_repo_path(root, path, "phase state")
    state = read_json(path, "phase state")
    if state.get("schema_version") not in {SCHEMA, LIGHT_SCHEMA}:
        fail(f"phase state schema must be {SCHEMA} or {LIGHT_SCHEMA}")
    qualification_schema = state.get("qualification_schema_version")
    if qualification_schema is not None and qualification_schema != DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION:
        fail(
            "phase state qualification_schema_version must be "
            f"{DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION}"
        )
    phase = state.get("current_phase")
    if phase not in PHASES:
        fail(f"invalid current_phase: {phase!r}")
    declared = state.get("state_digest")
    unsigned = dict(state)
    unsigned.pop("state_digest", None)
    if declared != canonical_hash(unsigned):
        fail("phase state digest mismatch")
    _verify_history(state)
    _verify_structural_termination(state)
    if (
        verify_input_contract
        and state.get("schema_version") == LIGHT_SCHEMA
        and "input_contract" in state
    ):
        expected_contract = _light_input_contract(root, state.get("input_manifest", []))
        if state.get("input_contract") != expected_contract:
            fail("v2 input_contract differs from the locked Scout/ETF inputs")
    predecessor = state.get("predecessor_termination")
    if predecessor is not None:
        if not isinstance(predecessor, dict):
            fail("predecessor_termination must be an object")
        predecessor_path = resolve_repo_path(
            root, predecessor.get("state_ref"), "terminated predecessor"
        )
        # A terminated predecessor may bind mutable ``latest.json`` source
        # paths whose bytes legitimately changed after its boundary was
        # sealed.  Its own state/history/termination digests remain mandatory;
        # current source bytes belong to the successor input revision.
        predecessor_state = load_state(
            predecessor_path, root=root, verify_dependencies=False
        )
        if predecessor_state.get("current_phase") not in TERMINAL_PHASES:
            fail("predecessor_termination does not reference a terminal run")
        termination = predecessor_state["termination"]
        boundary = termination["successor_boundary"]
        checks = {
            "run_instance_id": predecessor_state["run_instance_id"],
            "old_state_digest": termination["old_state_digest"],
            "terminal_state_digest": predecessor_state["state_digest"],
            "boundary_id": boundary["boundary_id"],
            "prior_work_migrated": False,
        }
        for field, expected in checks.items():
            if predecessor.get(field) != expected:
                fail(f"predecessor_termination {field} mismatch")
        if boundary.get("successor_state_ref") != repo_ref(root, path):
            fail("predecessor successor state_ref mismatch")
        for field in ("run_key", "market_date", "fact_cutoff_bj"):
            if boundary.get(field) != state.get(field):
                fail(f"predecessor successor boundary {field} mismatch")
        initial_event = state.get("history", [])[0]
        initial_details = (
            initial_event.get("details") if isinstance(initial_event, dict) else None
        )
        if (
            not isinstance(initial_details, dict)
            or initial_event.get("event_type") != "LIGHT_INPUT_LOCKED"
        ):
            fail("successor run does not begin with LIGHT_INPUT_LOCKED")
        initial_contract = initial_details.get("input_contract")
        if not isinstance(initial_contract, dict):
            fail("successor initial input_contract is invalid")
        initial_manifest = sorted(
            [deepcopy(binding) for binding in initial_contract.values()],
            key=lambda entry: entry.get("ref", "") if isinstance(entry, dict) else "",
        )
        if boundary.get("input_manifest_hash") != initial_details.get(
            "input_manifest_hash"
        ):
            fail("predecessor successor boundary initial input hash mismatch")
        if boundary.get("input_manifest") != initial_manifest:
            fail("predecessor successor boundary initial input manifest mismatch")
        if initial_details.get("predecessor_termination") != predecessor:
            fail("successor initial predecessor audit mismatch")
        if state.get("prior_work_migrated") is not False:
            fail("successor run cannot migrate predecessor work")
    if verify_dependencies:
        for context, binding in _iter_bindings(state):
            if not isinstance(binding, dict):
                fail(f"{context} binding is invalid")
            path_value = binding.get("ref")
            expected = binding.get("sha256")
            artifact = resolve_repo_path(root, path_value, context)
            if sha256(artifact) != expected:
                fail(f"{context} hash changed; explicit input/evidence reopen is required")
    return state


def active_pointer_path(root: Path) -> Path:
    return root / DEFAULT_POINTER


def write_active_pointer(root: Path, state_path: Path, state: dict[str, Any]) -> None:
    pointer = {
        "schema_version": POINTER_SCHEMA,
        "state_ref": repo_ref(root, state_path),
        "run_instance_id": state["run_instance_id"],
        "updated_at_bj": now_bj().isoformat(),
    }
    atomic_write_json(active_pointer_path(root), pointer, root)


def load_active_state(root: Path) -> tuple[Path, dict[str, Any]]:
    pointer_path = active_pointer_path(root)
    if not pointer_path.is_file():
        fail("no active research phase pointer; formal research is fail-closed")
    pointer = read_json(pointer_path, "active phase pointer")
    if pointer.get("schema_version") != POINTER_SCHEMA:
        fail(f"active pointer schema must be {POINTER_SCHEMA}")
    state_path = resolve_repo_path(root, pointer.get("state_ref"), "active state")
    state = load_state(state_path, root=root)
    if pointer.get("run_instance_id") != state.get("run_instance_id"):
        fail("active pointer run_instance_id mismatch")
    if state.get("current_phase") in TERMINAL_PHASES:
        fail("active pointer references a structurally terminated research run")
    return state_path, state


def _pointer_state_allow_terminal(root: Path) -> tuple[Path, dict[str, Any]] | None:
    pointer_path = active_pointer_path(root)
    if not pointer_path.is_file():
        return None
    pointer = read_json(pointer_path, "active phase pointer")
    if pointer.get("schema_version") != POINTER_SCHEMA:
        fail(f"active pointer schema must be {POINTER_SCHEMA}")
    state_path = resolve_repo_path(root, pointer.get("state_ref"), "active state")
    state = load_state(
        state_path,
        root=root,
        verify_dependencies=False,
        verify_input_contract=False,
    )
    if pointer.get("run_instance_id") != state.get("run_instance_id"):
        fail("active pointer run_instance_id mismatch")
    if state.get("current_phase") == "FINAL_RELEASE_READY":
        # A released run is an immutable historical boundary.  Its mutable
        # Scout ``latest.json`` source paths may legitimately advance before
        # the next run starts, so only those old input bytes are exempt from
        # live dependency verification here.  The sealed state, history,
        # pointer identity, declared v2 input contract, and every downstream
        # dependency remain mandatory.  Normal load_state() calls still
        # reject the released run's stale inputs.
        manifest = state.get("input_manifest")
        if not isinstance(manifest, list) or not manifest:
            fail("released phase state input_manifest is invalid")
        for index, binding in enumerate(manifest):
            context = f"input_manifest[{index}]"
            if not isinstance(binding, dict):
                fail(f"{context} binding is invalid")
            resolve_repo_path(root, binding.get("ref"), context)
            expected = binding.get("sha256")
            if not isinstance(expected, str) or not re.fullmatch(
                r"[0-9a-f]{64}", expected
            ):
                fail(f"{context} sha256 is invalid")
        if state.get("schema_version") == LIGHT_SCHEMA:
            contract = state.get("input_contract")
            if not isinstance(contract, dict) or set(contract) != {
                "SCOUT_UNION",
                "ETF_SCOUT",
            }:
                fail("released v2 input_contract is invalid")
            declared = sorted(
                [deepcopy(binding) for binding in contract.values()],
                key=lambda entry: entry.get("ref", "")
                if isinstance(entry, dict)
                else "",
            )
            if manifest != declared:
                fail("released v2 input_contract differs from input_manifest")
        for context, binding in _iter_bindings(state):
            if context.startswith("input_manifest["):
                continue
            if not isinstance(binding, dict):
                fail(f"{context} binding is invalid")
            artifact = resolve_repo_path(root, binding.get("ref"), context)
            if sha256(artifact) != binding.get("sha256"):
                fail(
                    f"{context} hash changed; explicit input/evidence reopen is required"
                )
    else:
        # Unfinished and structurally terminated runs keep the ordinary
        # fail-closed dependency checks; neither can be bypassed as history.
        state = load_state(state_path, root=root)
    return state_path, state


def _light_input_contract(
    root: Path, manifest: list[dict[str, str]]
) -> dict[str, dict[str, str]]:
    """Bind a v2 run to the two source classes accepted by research-funnel-v3."""

    if len(manifest) != 2:
        fail("research-phase-run-v2 requires exactly Scout Union and ETF Scout inputs")
    roles: dict[str, dict[str, str]] = {}
    for binding in manifest:
        ref = str(binding.get("ref", ""))
        data = read_json(resolve_repo_path(root, ref, "v2 locked input"), "v2 locked input")
        if (
            data.get("selection_policy") == "ETF_SCOUT_MAX_10_SECURITIES_BEFORE_CIO"
            and isinstance(data.get("candidates"), list)
        ):
            role = "ETF_SCOUT"
        elif (
            data.get("policy")
            == "BASELINE_UNION_FIVE_SECTOR_SCOUTS_DOSSIER_MAINTENANCE_ONLY"
            and data.get("baseline_preserved") is True
            and isinstance(data.get("candidates"), list)
        ):
            role = "SCOUT_UNION"
        else:
            fail(
                f"v2 locked input is neither a Scout Union nor ETF Scout artifact: {ref}"
            )
        if role in roles:
            fail(f"research-phase-run-v2 has duplicate {role} inputs")
        roles[role] = dict(binding)
    if set(roles) != {"SCOUT_UNION", "ETF_SCOUT"}:
        fail("research-phase-run-v2 requires one Scout Union and one ETF Scout input")
    candidates = read_json(
        resolve_repo_path(root, roles["ETF_SCOUT"]["ref"], "ETF Scout input"),
        "ETF Scout input",
    ).get("candidates")
    if not isinstance(candidates, list) or len(candidates) > 10:
        fail("ETF Scout input must expose no more than 10 candidates")
    return roles


def begin_run(
    state_path: Path,
    *,
    run_key: str,
    market_date: str,
    fact_cutoff_bj: str,
    input_refs: list[str | Path],
    authority_ref: str | Path | None,
    quarantine_targets: list[str],
    root: Path | None = None,
    at_bj: datetime | None = None,
    activate: bool = True,
) -> dict[str, Any]:
    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "phase state output", must_exist=False)
    if state_path.exists():
        fail("phase state already exists; a compliant run requires a new state file")
    if not run_key.strip():
        fail("run_key must be non-empty")
    try:
        date.fromisoformat(market_date)
    except ValueError:
        fail("market_date must be an ISO date")
    cutoff = parse_bj(fact_cutoff_bj, "fact_cutoff_bj")
    at = at_bj or now_bj()
    if at.tzinfo is None or at.utcoffset() != timedelta(hours=8):
        fail("begin time must use Beijing UTC+08:00")
    if not input_refs:
        fail("at least one locked input artifact is required")
    manifest = artifact_manifest(root, input_refs, "locked input")
    authority_binding = None
    if authority_ref is not None:
        authority_binding = artifact_binding(root, authority_ref, "reset authority")
        authority = read_json(
            resolve_repo_path(root, authority_binding["ref"], "reset authority"),
            "reset authority",
        )
        authority_at = parse_bj(authority.get("authority_at_bj"), "authority_at_bj")
        if at <= authority_at:
            fail("new phase run must start after reset authority")
        if authority.get("previous_work_counts_as_new_run_completion") is not False:
            fail("reset authority must explicitly forbid prior-work migration")
    run_instance_id = str(uuid.uuid4())
    state: dict[str, Any] = {
        "schema_version": SCHEMA,
        "run_instance_id": run_instance_id,
        "run_key": run_key.strip(),
        "market_date": market_date,
        "fact_cutoff_bj": cutoff.isoformat(),
        "started_at_bj": at.isoformat(),
        "updated_at_bj": at.isoformat(),
        "revision": 0,
        "input_revision": 1,
        "input_manifest": manifest,
        "input_manifest_hash": canonical_hash(manifest),
        "authority_binding": authority_binding,
        "prior_work_migrated": False,
        "current_phase": "ECONOMIC_SCREEN",
        "quarantined_targets": sorted(set(quarantine_targets)),
        "evidence_manifest": [],
        "superseded_cycles": [],
        "permits": {},
        "agent_registry": {},
        "history": [],
    }
    state["history"].append(
        _history_event(
            state,
            "INPUT_LOCKED",
            at,
            {
                "input_revision": 1,
                "input_manifest_hash": state["input_manifest_hash"],
                "fact_cutoff_bj": cutoff.isoformat(),
                "prior_work_migrated": False,
            },
        )
    )
    sealed = _seal_state(state)
    atomic_write_json(state_path, sealed, root)
    loaded = load_state(state_path, root=root)
    if activate:
        write_active_pointer(root, state_path, loaded)
    return loaded


def begin_light_run(
    state_path: Path,
    *,
    run_key: str,
    market_date: str,
    fact_cutoff_bj: str,
    input_refs: list[str | Path],
    root: Path | None = None,
    at_bj: datetime | None = None,
    activate: bool = True,
    terminated_predecessor: Path | None = None,
) -> dict[str, Any]:
    """Start a v2 phase run with locked inputs and no dispatch permits."""

    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "light phase state output", must_exist=False)
    if state_path.exists():
        fail("phase state already exists; a compliant run requires a new state file")
    if not isinstance(run_key, str) or not run_key.strip():
        fail("run_key must be non-empty")
    try:
        date.fromisoformat(market_date)
    except ValueError:
        fail("market_date must be an ISO date")
    cutoff = parse_bj(fact_cutoff_bj, "fact_cutoff_bj")
    at = at_bj or now_bj()
    if at.tzinfo is None or at.utcoffset() != timedelta(hours=8):
        fail("begin time must use Beijing UTC+08:00")
    if not input_refs:
        fail("at least one locked input artifact is required")
    manifest = artifact_manifest(root, input_refs, "locked input")
    input_contract = _light_input_contract(root, manifest)
    predecessor_audit = None
    pointed = _pointer_state_allow_terminal(root) if activate else None
    if pointed is not None:
        pointed_path, pointed_state = pointed
        pointed_phase = pointed_state.get("current_phase")
        if pointed_phase in TERMINAL_PHASES:
            if terminated_predecessor is None:
                fail(
                    "a structurally terminated active run requires an explicit "
                    "terminated_predecessor link"
                )
            predecessor_path = resolve_repo_path(
                root, terminated_predecessor, "terminated predecessor"
            )
            if predecessor_path != pointed_path:
                fail("terminated_predecessor is not the active terminal run")
            termination = pointed_state["termination"]
            if at <= parse_bj(
                termination["terminated_at_bj"], "termination.terminated_at_bj"
            ):
                fail("successor run must start after structural termination")
            boundary = termination["successor_boundary"]
            actual_boundary = {
                "successor_state_ref": repo_ref(root, state_path),
                "run_key": run_key.strip(),
                "market_date": market_date,
                "fact_cutoff_bj": cutoff.isoformat(),
                "input_manifest": manifest,
                "input_manifest_hash": canonical_hash(manifest),
                "prior_work_migrated": False,
            }
            actual_boundary["boundary_id"] = canonical_hash(actual_boundary)
            if actual_boundary != boundary:
                fail("new v2 run does not match the terminated run successor boundary")
            predecessor_audit = {
                "state_ref": repo_ref(root, predecessor_path),
                "run_instance_id": pointed_state["run_instance_id"],
                "old_state_digest": termination["old_state_digest"],
                "terminal_state_digest": pointed_state["state_digest"],
                "boundary_id": boundary["boundary_id"],
                "prior_work_migrated": False,
            }
        elif pointed_phase != "FINAL_RELEASE_READY":
            fail(
                "an unfinished active research run already exists; terminate a "
                "structurally invalid v2 run before replacement"
            )
        elif terminated_predecessor is not None:
            fail("terminated_predecessor does not reference a terminal run")
    elif terminated_predecessor is not None:
        fail("terminated_predecessor requires the matching active terminal pointer")
    state: dict[str, Any] = {
        "schema_version": LIGHT_SCHEMA,
        "run_instance_id": str(uuid.uuid4()),
        "run_key": run_key.strip(),
        "market_date": market_date,
        "fact_cutoff_bj": cutoff.isoformat(),
        "started_at_bj": at.isoformat(),
        "updated_at_bj": at.isoformat(),
        "revision": 0,
        "input_revision": 1,
        "input_manifest": manifest,
        "input_manifest_hash": canonical_hash(manifest),
        "input_contract": input_contract,
        "qualification_schema_version": DYNAMIC_DD_QUALIFICATION_SCHEMA_VERSION,
        "authority_binding": None,
        "prior_work_migrated": False,
        "current_phase": "ECONOMIC_SCREEN",
        "evidence_manifest": [],
        "light_bindings": [],
        "history": [],
    }
    if predecessor_audit is not None:
        state["predecessor_termination"] = predecessor_audit
    state["history"].append(
        _history_event(
            state,
            "LIGHT_INPUT_LOCKED",
            at,
            {
                "input_revision": 1,
                "input_manifest_hash": state["input_manifest_hash"],
                "fact_cutoff_bj": cutoff.isoformat(),
                "input_contract": input_contract,
                "predecessor_termination": predecessor_audit,
            },
        )
    )
    sealed = _seal_state(state)
    atomic_write_json(state_path, sealed, root)
    loaded = load_state(state_path, root=root)
    if activate:
        write_active_pointer(root, state_path, loaded)
    return loaded


def terminate_structural_run(
    state_path: Path,
    *,
    reason: str,
    operator: str,
    successor_state_path: Path,
    successor_run_key: str,
    successor_market_date: str,
    successor_fact_cutoff_bj: str,
    successor_input_refs: list[str | Path],
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Fail-close an unreachable v2 run and bind the exact clean successor.

    This is intentionally not a generic cancel operation.  It is limited to a
    v2 run that has not passed screening, and it never copies research output
    or phase credentials into the successor boundary.
    """

    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "phase state")
    active = _pointer_state_allow_terminal(root)
    if active is None or active[0] != state_path:
        fail("structural termination is only allowed for the current active run")
    state = active[1]
    if state.get("schema_version") != LIGHT_SCHEMA:
        fail("structural termination is only supported for research-phase-run-v2")
    if state.get("current_phase") in TERMINAL_PHASES:
        fail("research run is already structurally terminated")
    if state.get("current_phase") != "ECONOMIC_SCREEN" or state.get("screening_credential"):
        fail("structural termination is limited to an unaccepted ECONOMIC_SCREEN run")
    if state.get("light_bindings"):
        fail("structural termination cannot discard accepted research bindings")
    if not isinstance(reason, str) or len(reason.strip()) < 20:
        fail("structural termination reason is not substantive")
    if not isinstance(operator, str) or not operator.strip():
        fail("structural termination operator must be non-empty")
    successor_path = resolve_repo_path(
        root, successor_state_path, "successor phase state", must_exist=False
    )
    if successor_path.exists():
        fail("successor phase state already exists")
    if successor_path == state_path:
        fail("successor phase state must use a new file")
    if not isinstance(successor_run_key, str) or not successor_run_key.strip():
        fail("successor run_key must be non-empty")
    try:
        date.fromisoformat(successor_market_date)
    except ValueError:
        fail("successor market_date must be an ISO date")
    successor_cutoff = parse_bj(
        successor_fact_cutoff_bj, "successor_fact_cutoff_bj"
    )
    successor_manifest = artifact_manifest(
        root, successor_input_refs, "successor locked input"
    )
    _light_input_contract(root, successor_manifest)
    boundary = {
        "successor_state_ref": repo_ref(root, successor_path),
        "run_key": successor_run_key.strip(),
        "market_date": successor_market_date,
        "fact_cutoff_bj": successor_cutoff.isoformat(),
        "input_manifest": successor_manifest,
        "input_manifest_hash": canonical_hash(successor_manifest),
        "prior_work_migrated": False,
    }
    boundary["boundary_id"] = canonical_hash(boundary)
    at = at_bj or now_bj()
    if at.tzinfo is None or at.utcoffset() != timedelta(hours=8):
        fail("termination time must use Beijing UTC+08:00")
    if at < parse_bj(state["updated_at_bj"], "state.updated_at_bj"):
        fail("termination time cannot predate the active run state")
    termination = {
        "status": "TERMINATED_STRUCTURAL_INVALID",
        "terminated_at_bj": at.isoformat(),
        "operator": operator.strip(),
        "reason": reason.strip(),
        "prior_phase": state["current_phase"],
        "pre_termination_revision": state["revision"],
        "pre_termination_updated_at_bj": state["updated_at_bj"],
        "old_state_digest": state["state_digest"],
        "prior_work_migrated": False,
        "successor_boundary": boundary,
    }
    state["current_phase"] = "TERMINATED_STRUCTURAL_INVALID"
    state["termination"] = termination
    state["history"].append(
        _history_event(state, "STRUCTURAL_RUN_TERMINATED", at, termination)
    )
    return _write_state(state_path, state, root)


def activate_bound_successor(
    state_path: Path,
    terminated_predecessor: Path,
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    """Finish the fail-safe pointer handoff after a bound successor was written."""

    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "successor phase state")
    state = load_state(state_path, root=root)
    predecessor_path = resolve_repo_path(
        root, terminated_predecessor, "terminated predecessor"
    )
    predecessor = load_state(predecessor_path, root=root)
    if predecessor.get("current_phase") not in TERMINAL_PHASES:
        fail("predecessor is not structurally terminated")
    linkage = state.get("predecessor_termination")
    if not isinstance(linkage, dict) or linkage.get("state_ref") != repo_ref(
        root, predecessor_path
    ):
        fail("successor does not carry the requested predecessor linkage")
    pointed = _pointer_state_allow_terminal(root)
    if pointed is None or pointed[0] != predecessor_path:
        fail("active pointer no longer references the terminated predecessor")
    write_active_pointer(root, state_path, state)
    active_path, active_state = load_active_state(root)
    if active_path != state_path or active_state["state_digest"] != state["state_digest"]:
        fail("successor pointer read-back mismatch")
    return active_state


def _funnel_input_manifest(root: Path, data: dict[str, Any]) -> list[dict[str, str]]:
    if data.get("schema_version") == FUNNEL_LIGHT_SCHEMA_VERSION:
        input_lock = data.get("input_lock")
        if not isinstance(input_lock, dict):
            fail("light screening checkpoint input_lock must be an object")
        sources = input_lock.get("sources")
        if not isinstance(sources, list):
            fail("light screening checkpoint input_lock.sources must be an array")
        refs: list[str] = []
        for index, source in enumerate(sources):
            binding = source.get("artifact") if isinstance(source, dict) else None
            ref = binding.get("ref") if isinstance(binding, dict) else None
            if not isinstance(ref, str) or not ref.strip():
                fail(f"input_lock.sources[{index}].artifact.ref is missing")
            refs.append(ref)
        return artifact_manifest(root, refs, "light funnel input")
    refs: list[str] = []
    for group in ("input_sources", "recommendation_sources", "context_sources"):
        items = data.get(group)
        if group == "context_sources" and items is None:
            items = []
        if not isinstance(items, list):
            fail(f"screening checkpoint {group} must be an array")
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                fail(f"{group}[{index}] must be an object")
            ref = item.get("artifact")
            if not isinstance(ref, str) or not ref.strip():
                fail(f"{group}[{index}].artifact is missing")
            refs.append(ref)
    return artifact_manifest(root, refs, "funnel input")


def accept_screen(
    state_path: Path,
    checkpoint_path: Path,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state["current_phase"] != "ECONOMIC_SCREEN":
        fail("screening can only be accepted from ECONOMIC_SCREEN")
    checkpoint_path = resolve_repo_path(root, checkpoint_path, "screening checkpoint")
    checkpoint = read_json(checkpoint_path, "screening checkpoint")
    report = validate_screening_checkpoint(checkpoint_path, root=root)
    is_light = state.get("schema_version") == LIGHT_SCHEMA
    expected_funnel_schema = (
        FUNNEL_LIGHT_SCHEMA_VERSION if is_light else FUNNEL_SUBSTANCE_SCHEMA_VERSION
    )
    if report.get("schema_version") != expected_funnel_schema:
        fail(
            "screening schema does not match phase state: "
            f"expected={expected_funnel_schema!r} actual={report.get('schema_version')!r}"
        )
    expected_qualification_schema = state.get("qualification_schema_version")
    if expected_qualification_schema is not None:
        if checkpoint.get("qualification_schema_version") != expected_qualification_schema:
            fail("screening checkpoint lacks the active dynamic DD qualification schema")
        if report.get("qualification_schema_version") != expected_qualification_schema:
            fail("screening report did not independently validate the dynamic DD universe")
    for field, expected in (
        ("run_key", state["run_key"]),
        ("run_instance_id", state["run_instance_id"]),
        ("input_revision", state["input_revision"]),
        ("market_date", state["market_date"]),
        ("fact_cutoff_bj", state["fact_cutoff_bj"]),
    ):
        if checkpoint.get(field) != expected:
            fail(f"screening checkpoint {field} mismatch")
    if _funnel_input_manifest(root, checkpoint) != state["input_manifest"]:
        fail("screening checkpoint input manifest differs from the locked input version")
    started = parse_bj(state["started_at_bj"], "state.started_at_bj")
    recovery = checkpoint.get("recovery")
    if state.get("authority_binding") is not None:
        if checkpoint.get("mode") != "RECOVERY" or not isinstance(recovery, dict):
            fail("reset-bound run requires a RECOVERY screening checkpoint")
        recovered = parse_bj(
            recovery.get("recovery_started_at_bj"),
            "recovery.recovery_started_at_bj",
        )
        if recovered < started:
            fail("screening recovery started before this new phase run")
        for candidate in checkpoint.get("candidates", []):
            versions = candidate.get("versions") if isinstance(candidate, dict) else None
            if not isinstance(versions, list) or not versions:
                continue
            for stage_name in (
                "economic_screen",
                "evidence_deepening",
                "preliminary_value_risk",
            ):
                stage_at = parse_bj(
                    versions[-1].get(stage_name, {}).get("at_bj"),
                    f"recovery {candidate.get('candidate_id')}.{stage_name}.at_bj",
                )
                if stage_at < started:
                    fail("reset-bound screening stages cannot predate the new phase run")
    at = at_bj or now_bj()
    checkpoint_as_of = parse_bj(checkpoint.get("as_of_bj"), "checkpoint.as_of_bj")
    if at < checkpoint_as_of or at < started:
        fail("screening acceptance cannot be backdated")
    credential = {
        "credential_id": f"screen-{uuid.uuid4()}",
        "input_revision": state["input_revision"],
        "input_manifest_hash": state["input_manifest_hash"],
        "accepted_at_bj": at.isoformat(),
        "checkpoint": artifact_binding(root, checkpoint_path, "screening checkpoint"),
        "checkpoint_as_of_bj": checkpoint_as_of.isoformat(),
        "report": report,
    }
    state["screening_credential"] = credential
    state["current_phase"] = "DD_RESEARCH" if is_light else "DD_AUTHORIZATION"
    state["history"].append(
        _history_event(
            state,
            "FULL_POOL_SCREEN_ACCEPTED",
            at,
            {
                "credential_id": credential["credential_id"],
                "input_revision": state["input_revision"],
                "checkpoint_sha256": credential["checkpoint"]["sha256"],
                "input_candidate_count": report["input_candidate_count"],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def _validate_plan_identity(
    plan: dict[str, Any], state: dict[str, Any], schema: str, context: str
) -> datetime:
    if plan.get("schema_version") != schema:
        fail(f"{context}.schema_version must be {schema}")
    for field in ("run_key", "run_instance_id", "input_revision"):
        if plan.get(field) != state.get(field):
            fail(f"{context}.{field} mismatch")
    created = parse_bj(plan.get("created_at_bj"), f"{context}.created_at_bj")
    screen_at = parse_bj(
        state["screening_credential"]["accepted_at_bj"],
        "screening credential accepted_at_bj",
    )
    if created <= screen_at:
        fail(f"{context} must be created after full-pool screening acceptance")
    return created


def _locked_holding_reunderwrite_symbols(
    root: Path,
    state: dict[str, Any],
    checkpoint: dict[str, Any],
) -> set[str]:
    """Derive the reunderwrite lane only from locked holdings-review context."""

    locked_manifest = state.get("input_manifest")
    if not isinstance(locked_manifest, list):
        fail("phase state input_manifest is invalid")
    required: set[str] = set()
    seen: set[str] = set()
    for index, source in enumerate(checkpoint.get("context_sources", [])):
        if not isinstance(source, dict) or source.get("context_type") != "HOLDINGS_DAILY_REVIEW":
            continue
        context = f"context_sources[{index}] HOLDINGS_DAILY_REVIEW"
        if source.get("candidate_records") is not False:
            fail(f"{context}.candidate_records must be false")
        binding = artifact_binding(root, source.get("artifact"), context)
        if binding not in locked_manifest:
            fail(f"{context} is not present in the active locked input manifest")
        manifest = read_json(
            resolve_repo_path(root, binding["ref"], context),
            context,
        )
        items = manifest.get("items")
        if not isinstance(items, list):
            fail(f"{context}.items must be an array")
        for item_index, item in enumerate(items):
            item_context = f"{context}.items[{item_index}]"
            if not isinstance(item, dict):
                fail(f"{item_context} must be an object")
            symbol = str(item.get("symbol", "")).upper()
            if not SYMBOL.fullmatch(symbol):
                fail(f"{item_context}.symbol is invalid")
            if symbol in seen:
                fail(f"duplicate holdings-review symbol across locked context: {symbol}")
            seen.add(symbol)
            status = item.get("status")
            if not isinstance(status, str) or not status.strip():
                fail(f"{item_context}.status must be a non-empty string")
            if status == "REUNDERWRITE_REQUIRED":
                required.add(symbol)
    return required


def authorize_dd_plan(
    state_path: Path,
    plan_path: Path,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state["current_phase"] != "DD_AUTHORIZATION":
        fail("DD plan can only be authorized after full-pool screening acceptance")
    plan_path = resolve_repo_path(root, plan_path, "DD plan")
    plan = read_json(plan_path, "DD plan")
    created = _validate_plan_identity(plan, state, DD_PLAN_SCHEMA, "DD plan")
    if plan.get("screening_credential_id") != state["screening_credential"]["credential_id"]:
        fail("DD plan screening credential mismatch")
    entries = plan.get("entries")
    if not isinstance(entries, list):
        fail("DD plan.entries must be an array")
    if not entries:
        reason = plan.get("zero_selection_reason")
        if not isinstance(reason, str) or len(reason.strip()) < 12:
            fail("empty DD plan requires a substantive zero_selection_reason")
    checkpoint = read_json(
        resolve_repo_path(
            root,
            state["screening_credential"]["checkpoint"]["ref"],
            "accepted screening checkpoint",
        ),
        "accepted screening checkpoint",
    )
    screen_eligible = {
        str(candidate.get("symbol", "")).upper()
        for candidate in checkpoint.get("candidates", [])
        if isinstance(candidate, dict)
        and isinstance(candidate.get("versions"), list)
        and candidate["versions"]
        and all(
            candidate["versions"][-1].get(stage, {}).get("status") == "ADVANCE"
            for stage in ("economic_screen", "evidence_deepening", "preliminary_value_risk")
        )
    }
    holding_reunderwrite_symbols = (
        _locked_holding_reunderwrite_symbols(root, state, checkpoint)
        if any(
            isinstance(item, dict) and item.get("route") == "HOLDING_REUNDERWRITE"
            for item in entries
        )
        else set()
    )
    seen_symbols: set[str] = set()
    seen_task_refs: set[str] = set()
    normalized: list[dict[str, Any]] = []
    permits = dict(state.get("permits", {}))
    for index, item in enumerate(entries):
        context = f"DD plan.entries[{index}]"
        if not isinstance(item, dict):
            fail(f"{context} must be an object")
        symbol = str(item.get("symbol", "")).upper()
        if not SYMBOL.fullmatch(symbol):
            fail(f"{context}.symbol must be a single A-share/ETF/convertible-bond code")
        if symbol in seen_symbols:
            fail(f"duplicate DD plan symbol: {symbol}")
        route = item.get("route")
        if route not in {"NEW_DD", "REUSE_MODEL", "HOLDING_REUNDERWRITE"}:
            fail(
                f"{context}.route must be NEW_DD, REUSE_MODEL, "
                "or HOLDING_REUNDERWRITE"
            )
        if route == "HOLDING_REUNDERWRITE":
            if symbol not in holding_reunderwrite_symbols:
                fail(
                    "DD plan HOLDING_REUNDERWRITE symbol is not marked "
                    f"REUNDERWRITE_REQUIRED in locked holdings context: {symbol}"
                )
        elif symbol not in screen_eligible:
            fail(
                "DD plan symbol was not ADVANCE-complete in the accepted "
                f"full-pool screen: {symbol}"
            )
        seen_symbols.add(symbol)
        if item.get("scope_symbols") != [symbol]:
            fail(f"{context}.scope_symbols must contain exactly the target symbol")
        reason = item.get("selection_reason")
        if not isinstance(reason, str) or len(reason.strip()) < 12:
            fail(f"{context}.selection_reason is not substantive")
        normalized_item: dict[str, Any] = {
            "symbol": symbol,
            "scope_symbols": [symbol],
            "route": route,
            "selection_reason": reason.strip(),
        }
        if route in {"NEW_DD", "HOLDING_REUNDERWRITE"}:
            task = artifact_binding(root, item.get("task_ref"), f"{context}.task_ref")
            if task["ref"] in seen_task_refs:
                fail("two DD symbols cannot share a task artifact")
            seen_task_refs.add(task["ref"])
            task_text = resolve_repo_path(root, task["ref"], "DD task").read_text(
                encoding="utf-8"
            )
            if symbol not in task_text.upper():
                fail(f"{context}.task_ref does not name its target symbol")
            permit_id = f"dd-{uuid.uuid4()}"
            permit = {
                "permit_id": permit_id,
                "kind": "DD",
                "role": "analyst",
                "symbol": symbol,
                "route": route,
                "input_revision": state["input_revision"],
                "screening_credential_id": state["screening_credential"]["credential_id"],
                "task": task,
                "status": "AUTHORIZED",
                "issued_at_bj": (at_bj or now_bj()).isoformat(),
                "target": None,
                "results": [],
            }
            permits[permit_id] = permit
            normalized_item.update({"task": task, "permit_id": permit_id})
        else:
            recheck = artifact_binding(
                root,
                item.get("validity_recheck_ref"),
                f"{context}.validity_recheck_ref",
            )
            rechecked_at = parse_bj(
                item.get("validity_rechecked_at_bj"),
                f"{context}.validity_rechecked_at_bj",
            )
            screen_at = parse_bj(
                state["screening_credential"]["accepted_at_bj"],
                "screening credential accepted_at_bj",
            )
            if rechecked_at <= screen_at or rechecked_at > created:
                fail(
                    f"{context} validity recheck must follow screening acceptance "
                    "and be recorded no later than DD plan creation"
                )
            normalized_item.update(
                {"validity_recheck": recheck, "validity_rechecked_at_bj": rechecked_at.isoformat()}
            )
        normalized.append(normalized_item)
    at = at_bj or now_bj()
    if at < created:
        fail("DD authorization cannot be backdated")
    state["dd_plan"] = {
        "plan": artifact_binding(root, plan_path, "DD plan"),
        "authorized_at_bj": at.isoformat(),
        "entries": normalized,
    }
    state["permits"] = permits
    state["current_phase"] = "DD_RESEARCH"
    state["history"].append(
        _history_event(
            state,
            "DD_PLAN_AUTHORIZED",
            at,
            {
                "new_dd_count": sum(item["route"] == "NEW_DD" for item in normalized),
                "holding_reunderwrite_count": sum(
                    item["route"] == "HOLDING_REUNDERWRITE" for item in normalized
                ),
                "reuse_model_count": sum(item["route"] == "REUSE_MODEL" for item in normalized),
                "permit_ids": [
                    item["permit_id"] for item in normalized if "permit_id" in item
                ],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def formal_task_name(permit: dict[str, Any]) -> str:
    """Return the only accepted clear-text Desktop task name for a permit."""

    kind = str(permit.get("kind", "")).lower()
    permit_id = str(permit.get("permit_id", ""))
    prefix = f"{kind}-"
    if kind not in {"dd", "inquiry"} or not permit_id.startswith(prefix):
        fail("formal permit has an invalid kind/id binding")
    try:
        token = str(uuid.UUID(permit_id[len(prefix) :])).replace("-", "_")
    except ValueError:
        fail("formal permit id does not contain a canonical UUID")
    return f"rp_{kind}_{token}"


def permit_id_from_task_name(task_name: Any) -> str | None:
    """Parse an explicit permit id; never search the permit table by role or symbol."""

    if not isinstance(task_name, str):
        return None
    match = FORMAL_TASK_NAME.fullmatch(task_name)
    if not match:
        return None
    kind, token = match.groups()
    try:
        identifier = str(uuid.UUID(token.replace("_", "-")))
    except ValueError:
        return None
    return f"{kind}-{identifier}"


def _permit_plan_error(state: dict[str, Any], permit: dict[str, Any]) -> str | None:
    """Confirm a permit is still linked to the accepted screen and active plan."""

    credential = state.get("screening_credential")
    if not isinstance(credential, dict):
        return "formal permit has no accepted screening credential"
    if permit.get("screening_credential_id") != credential.get("credential_id"):
        return "formal permit screening credential mismatch"
    if credential.get("input_revision") != state.get("input_revision"):
        return "screening credential belongs to an old input revision"
    kind = permit.get("kind")
    symbol = permit.get("symbol")
    permit_id = permit.get("permit_id")
    if kind == "DD":
        plan = state.get("dd_plan")
        entries = plan.get("entries") if isinstance(plan, dict) else None
        if not isinstance(entries, list):
            return "formal DD permit has no authorized DD plan"
        matches = [
            item
            for item in entries
            if isinstance(item, dict)
            and item.get("route") in {"NEW_DD", "HOLDING_REUNDERWRITE"}
            and item.get("symbol") == symbol
            and item.get("permit_id") == permit_id
        ]
        if len(matches) != 1:
            return "formal DD permit is not uniquely linked to the authorized DD list"
        if matches[0].get("task") != permit.get("task"):
            return "formal DD permit task differs from the authorized DD list"
    elif kind == "INQUIRY":
        plan = state.get("inquiry_plan")
        decisions = plan.get("decisions") if isinstance(plan, dict) else None
        if not isinstance(decisions, list):
            return "formal inquiry permit has no authorized inquiry plan"
        matches = [
            item
            for item in decisions
            if isinstance(item, dict)
            and item.get("required") is True
            and item.get("symbol") == symbol
            and item.get("permit_id") == permit_id
        ]
        if len(matches) != 1:
            return "formal inquiry permit is not uniquely linked to the authorized inquiry list"
        if matches[0].get("task") != permit.get("task"):
            return "formal inquiry permit task differs from the authorized inquiry list"
    else:
        return "formal permit kind is invalid"
    return None


def _is_desktop_encrypted_message(message: Any) -> bool:
    return isinstance(message, str) and DESKTOP_ENCRYPTED_MESSAGE.fullmatch(message) is not None


def acknowledge_task(
    state_path: Path,
    permit_id: str,
    task_name: str,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Record the agent-side signature/permit check before substantive tools are used."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict):
        fail("unknown or invalidated phase permit")
    expected_phase = "DD_RESEARCH" if permit.get("kind") == "DD" else "INQUIRY_RESEARCH"
    if state.get("current_phase") != expected_phase:
        fail(f"task acknowledgement is not allowed in {state.get('current_phase')}")
    if permit.get("status") not in {
        "DISPATCH_RESERVED",
        "DISPATCHED",
        "REVISION_DISPATCHED",
        "CORRECTION_DISPATCHED",
    }:
        fail("task acknowledgement requires a reserved or recorded formal dispatch")
    if task_name != formal_task_name(permit) or permit_id_from_task_name(task_name) != permit_id:
        fail("task_name does not exactly encode the permit")
    linkage_error = _permit_plan_error(state, permit)
    if linkage_error:
        fail(linkage_error)
    task_key = {
        "REVISION_DISPATCHED": "revision_task",
        "CORRECTION_DISPATCHED": "correction_task",
    }.get(permit.get("status"), "task")
    task = permit.get(task_key)
    if not isinstance(task, dict):
        fail("permit has no active task binding")
    task_path = resolve_repo_path(root, task.get("ref"), "permit-bound task")
    if sha256(task_path) != task.get("sha256"):
        fail("permit-bound task hash changed")
    if permit.get("symbol") not in task_path.read_text(encoding="utf-8").upper():
        fail("permit-bound task does not name its single security")
    at = at_bj or now_bj()
    dispatch_field = {
        "DISPATCH_RESERVED": "reserved_at_bj",
        "DISPATCHED": "dispatched_at_bj",
        "REVISION_DISPATCHED": "revision_dispatched_at_bj",
        "CORRECTION_DISPATCHED": "correction_dispatched_at_bj",
    }[permit["status"]]
    if at <= parse_bj(permit.get(dispatch_field), f"permit.{dispatch_field}"):
        fail("task acknowledgement must follow recorded dispatch")
    acknowledgements = permit.setdefault("task_acknowledgements", [])
    if any(item.get("task_sha256") == task["sha256"] for item in acknowledgements):
        fail("task signature/permit acknowledgement is already recorded")
    acknowledgement = {
        "acknowledged_at_bj": at.isoformat(),
        "task_name": task_name,
        "task_ref": task["ref"],
        "task_sha256": task["sha256"],
        "symbol": permit["symbol"],
        "target": permit.get("target"),
        "provisional_target_binding": permit.get("target") is None,
    }
    acknowledgements.append(acknowledgement)
    state["history"].append(
        _history_event(
            state,
            f"{permit['kind']}_TASK_ACKNOWLEDGED",
            at,
            {
                "permit_id": permit_id,
                "task_name": task_name,
                "task_sha256": task["sha256"],
                "symbol": permit["symbol"],
                "target": permit.get("target"),
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def resign_failed_dispatch(
    state_path: Path,
    permit_id: str,
    target: str,
    *,
    outcome: str,
    reason: str,
    evidence_path: Path,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Invalidate one failed dispatch and issue a fresh permit for the same task only."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict):
        fail("failed-dispatch resign requires a current permit")
    expected_phase = "DD_RESEARCH" if permit.get("kind") == "DD" else "INQUIRY_RESEARCH"
    if state.get("current_phase") != expected_phase:
        fail(f"failed dispatch cannot be resigned in {state.get('current_phase')}")
    if permit.get("status") != "DISPATCHED" or permit.get("target") != target:
        fail("failed-dispatch resign requires the exact DISPATCHED permit and target")
    if permit.get("results"):
        fail("a permit with accepted results cannot be invalidated as a dispatch failure")
    if outcome not in {"ERRORED", "INTERRUPTED"}:
        fail("failed dispatch outcome must be ERRORED or INTERRUPTED")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("failed dispatch reason is not substantive")
    linkage_error = _permit_plan_error(state, permit)
    if linkage_error:
        fail(linkage_error)
    evidence = artifact_binding(root, evidence_path, "failed dispatch evidence")
    at = at_bj or now_bj()
    if at <= parse_bj(permit.get("dispatched_at_bj"), "permit.dispatched_at_bj"):
        fail("failed dispatch invalidation must follow recorded dispatch")

    old_permit = deepcopy(permit)
    old_permit["status"] = "DISPATCH_FAILED_INVALIDATED"
    old_permit["failure_outcome"] = outcome
    old_permit["failure_reason"] = reason.strip()
    old_permit["failure_evidence"] = evidence
    old_permit["invalidated_at_bj"] = at.isoformat()

    replacement_id = f"{str(permit['kind']).lower()}-{uuid.uuid4()}"
    replacement = {
        "permit_id": replacement_id,
        "kind": permit["kind"],
        "role": permit["role"],
        "symbol": permit["symbol"],
        "input_revision": permit["input_revision"],
        "screening_credential_id": permit["screening_credential_id"],
        "task": deepcopy(permit["task"]),
        "status": "AUTHORIZED",
        "issued_at_bj": at.isoformat(),
        "target": None,
        "results": [],
        "resigned_from_permit_id": permit_id,
        "failure_evidence": evidence,
    }
    if permit.get("kind") == "DD":
        entries = state["dd_plan"]["entries"]
    else:
        entries = state["inquiry_plan"]["decisions"]
    matches = [item for item in entries if item.get("permit_id") == permit_id]
    if len(matches) != 1:
        fail("failed permit is not uniquely present in the active formal plan")
    matches[0]["permit_id"] = replacement_id

    state.setdefault("invalidated_permits", {})[permit_id] = old_permit
    del state["permits"][permit_id]
    state["permits"][replacement_id] = replacement
    registry = state.get("agent_registry", {}).get(target)
    if isinstance(registry, dict):
        registry["status"] = "DISPATCH_FAILED_INVALIDATED"
        registry["invalidated_at_bj"] = at.isoformat()
        registry["replacement_permit_id"] = replacement_id
    state["history"].append(
        _history_event(
            state,
            f"{permit['kind']}_DISPATCH_FAILED_RESIGNED",
            at,
            {
                "permit_id": permit_id,
                "replacement_permit_id": replacement_id,
                "target": target,
                "symbol": permit["symbol"],
                "outcome": outcome,
                "evidence_sha256": evidence["sha256"],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def withdraw_reuse(
    state_path: Path,
    symbol: str,
    *,
    reason: str,
    evidence_path: Path,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Withdraw an invalid REUSE_MODEL route without authorizing another DD."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state.get("current_phase") != "DD_RESEARCH":
        fail("REUSE_MODEL withdrawal is only allowed in DD_RESEARCH")
    symbol = str(symbol).upper()
    if not SYMBOL.fullmatch(symbol):
        fail("withdraw-reuse symbol must be one exact security code")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("withdraw-reuse reason is not substantive")
    entries = state.get("dd_plan", {}).get("entries")
    if not isinstance(entries, list):
        fail("active DD plan is missing")
    if any(item.get("symbol") == symbol for item in state.get("withdrawn_reuse", [])):
        fail("REUSE_MODEL route is already withdrawn")
    matches = [
        (index, item)
        for index, item in enumerate(entries)
        if isinstance(item, dict) and item.get("symbol") == symbol
    ]
    if len(matches) != 1:
        fail("withdraw-reuse requires one symbol already present in the DD plan")
    index, entry = matches[0]
    if entry.get("route") != "REUSE_MODEL":
        fail("withdraw-reuse cannot remove a NEW_DD route")
    evidence = artifact_binding(root, evidence_path, "REUSE_MODEL withdrawal evidence")
    at = at_bj or now_bj()
    if at <= parse_bj(state["dd_plan"]["authorized_at_bj"], "DD plan authorized_at_bj"):
        fail("REUSE_MODEL withdrawal must follow DD plan authorization")
    original_entry = deepcopy(entry)
    del entries[index]
    withdrawal = {
        "symbol": symbol,
        "route": "REUSE_MODEL",
        "status": "WITHDRAWN_SCOPE_INVALID_RESEARCH_PENDING",
        "reason": reason.strip(),
        "evidence": evidence,
        "withdrawn_at_bj": at.isoformat(),
        "original_entry": original_entry,
        "new_dd_authorized": False,
        "capital_outcome": None,
    }
    state.setdefault("withdrawn_reuse", []).append(withdrawal)
    state["history"].append(
        _history_event(
            state,
            "REUSE_MODEL_WITHDRAWN",
            at,
            {
                "symbol": symbol,
                "reason": reason.strip(),
                "evidence_sha256": evidence["sha256"],
                "remaining_new_dd_count": sum(
                    item.get("route") == "NEW_DD" for item in entries
                ),
                "remaining_reuse_model_count": sum(
                    item.get("route") == "REUSE_MODEL" for item in entries
                ),
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def reserve_dispatch(
    state_path: Path,
    permit_id: str,
    *,
    tool_call_id: str,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Consume a permit before invoking a formal research agent."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict):
        fail("unknown phase permit")
    if permit.get("status") != "AUTHORIZED" or permit.get("target") is not None:
        fail("permit is already consumed, dispatched, or closed")
    expected_phase = "DD_RESEARCH" if permit["kind"] == "DD" else "INQUIRY_RESEARCH"
    if state["current_phase"] != expected_phase:
        fail(f"{permit['kind']} dispatch is not allowed in {state['current_phase']}")
    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
        fail("tool_call_id must be non-empty")
    at = at_bj or now_bj()
    issued = parse_bj(permit["issued_at_bj"], "permit.issued_at_bj")
    if at < issued:
        fail("dispatch reservation cannot predate permit issuance")
    permit["status"] = "DISPATCH_RESERVED"
    permit["reservation_tool_call_id"] = tool_call_id.strip()
    permit["reserved_at_bj"] = at.isoformat()
    state["history"].append(
        _history_event(
            state,
            f"{permit['kind']}_DISPATCH_RESERVED",
            at,
            {"permit_id": permit_id, "symbol": permit["symbol"], "tool_call_id": tool_call_id},
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def record_dispatch(
    state_path: Path,
    permit_id: str,
    target: str,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict):
        fail("unknown phase permit")
    if permit.get("status") != "DISPATCH_RESERVED":
        fail("permit requires an unconsumed PreToolUse reservation")
    expected_phase = "DD_RESEARCH" if permit["kind"] == "DD" else "INQUIRY_RESEARCH"
    if state["current_phase"] != expected_phase:
        fail(f"{permit['kind']} dispatch is not allowed in {state['current_phase']}")
    if not isinstance(target, str) or not target.strip():
        fail("dispatch target must be non-empty")
    if target in state.get("quarantined_targets", []):
        fail("a quarantined pre-reset target cannot receive a new dispatch")
    at = at_bj or now_bj()
    reserved = parse_bj(permit["reserved_at_bj"], "permit.reserved_at_bj")
    if at < reserved:
        fail("recorded dispatch must not predate permit reservation")
    permit["status"] = "DISPATCHED"
    permit["target"] = target.strip()
    permit["dispatched_at_bj"] = at.isoformat()
    for acknowledgement in permit.get("task_acknowledgements", []):
        if isinstance(acknowledgement, dict) and acknowledgement.get("target") is None:
            acknowledgement["target"] = target.strip()
            acknowledgement["provisional_target_binding"] = False
            acknowledgement["target_bound_at_bj"] = at.isoformat()
    state.setdefault("agent_registry", {})[target.strip()] = {
        "role": permit["role"],
        "permit_id": permit_id,
        "registered_at_bj": at.isoformat(),
    }
    state["history"].append(
        _history_event(
            state,
            f"{permit['kind']}_DISPATCH_RECORDED",
            at,
            {"permit_id": permit_id, "target": target.strip(), "symbol": permit["symbol"]},
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def return_dd_for_correction(
    state_path: Path,
    permit_id: str,
    target: str,
    correction_task_path: Path,
    rejected_artifact_path: Path,
    *,
    reason: str,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Reject an unaccepted DD draft and authorize one bounded same-agent correction."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict) or permit.get("kind") != "DD":
        fail("return-for-correction requires a current DD permit")
    if state.get("current_phase") != "DD_RESEARCH":
        fail("return-for-correction is only allowed in DD_RESEARCH")
    if permit.get("status") != "DISPATCHED" or permit.get("target") != target:
        fail("return-for-correction requires the exact DISPATCHED permit and original target")
    if permit.get("results"):
        fail("return-for-correction cannot rewrite an already accepted DD result")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("return-for-correction reason is not substantive")
    linkage_error = _permit_plan_error(state, permit)
    if linkage_error:
        fail(linkage_error)
    correction_task = artifact_binding(root, correction_task_path, "DD correction task")
    correction_text = resolve_repo_path(
        root, correction_task["ref"], "DD correction task"
    ).read_text(encoding="utf-8")
    if permit["symbol"] not in correction_text.upper():
        fail("DD correction task does not name its single permitted target")
    rejected_source = artifact_binding(
        root, rejected_artifact_path, "rejected DD draft"
    )
    rejected_text = resolve_repo_path(
        root, rejected_source["ref"], "rejected DD draft"
    ).read_text(encoding="utf-8")
    if permit["symbol"] not in rejected_text.upper():
        fail("rejected DD draft does not name its permitted target")
    if correction_task["ref"] == rejected_source["ref"]:
        fail("correction task and rejected DD draft must be separate artifacts")
    rejected_artifact = archive_rejected_draft(root, permit_id, rejected_source)
    at = at_bj or now_bj()
    if at <= parse_bj(permit.get("dispatched_at_bj"), "permit.dispatched_at_bj"):
        fail("return-for-correction must follow the original dispatch")
    permit["correction_task"] = correction_task
    permit["correction_reason"] = reason.strip()
    permit["rejected_artifact"] = rejected_artifact
    permit["rejected_artifact_source"] = {
        "ref": rejected_source["ref"],
        "sha256_at_rejection": rejected_source["sha256"],
        "mutable_after_authorization": True,
    }
    permit["correction_authorized_at_bj"] = at.isoformat()
    permit["status"] = "CORRECTION_AUTHORIZED"
    state["history"].append(
        _history_event(
            state,
            "DD_DRAFT_REJECTED_CORRECTION_AUTHORIZED",
            at,
            {
                "permit_id": permit_id,
                "target": target,
                "symbol": permit["symbol"],
                "reason": reason.strip(),
                "rejected_artifact_sha256": rejected_artifact["sha256"],
                "rejected_artifact_archive_ref": rejected_artifact["ref"],
                "rejected_artifact_source_ref": rejected_source["ref"],
                "correction_task_sha256": correction_task["sha256"],
                "accepted_result_count": 0,
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def migrate_changed_rejected_draft_binding(
    state_path: Path,
    permit_id: str,
    target: str,
    evidence_path: Path,
    *,
    reason: str,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Detach one legacy mutable rejected-draft binding without inventing a snapshot."""

    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "phase state")
    state = load_state(state_path, root=root, verify_dependencies=False)
    if state.get("current_phase") != "DD_RESEARCH":
        fail("rejected-draft migration is only allowed in DD_RESEARCH")
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict) or permit.get("kind") != "DD":
        fail("rejected-draft migration requires a current DD permit")
    if permit.get("target") != target:
        fail("rejected-draft migration requires the exact original target")
    if permit.get("status") not in {"CORRECTION_AUTHORIZED", "CORRECTION_DISPATCHED"}:
        fail("rejected-draft migration requires an active legacy correction")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("rejected-draft migration reason is not substantive")
    legacy = permit.get("rejected_artifact")
    if not isinstance(legacy, dict):
        fail("permit has no legacy rejected-artifact binding")
    legacy_ref = legacy.get("ref")
    legacy_sha = legacy.get("sha256")
    source_path = resolve_repo_path(root, legacy_ref, "legacy rejected DD draft")
    observed_sha = sha256(source_path)
    if not isinstance(legacy_sha, str) or observed_sha == legacy_sha:
        fail("legacy rejected DD draft has not changed; migration is not applicable")

    skipped_context = f"permits.{permit_id}.rejected_artifact"
    skipped = False
    for context, binding in _iter_bindings(state):
        if context == skipped_context:
            skipped = True
            continue
        if not isinstance(binding, dict):
            fail(f"{context} binding is invalid")
        artifact = resolve_repo_path(root, binding.get("ref"), context)
        if sha256(artifact) != binding.get("sha256"):
            fail(f"{context} hash changed; rejected-draft migration cannot mask it")
    if not skipped:
        fail("legacy rejected DD draft binding was not uniquely located")

    evidence = artifact_binding(root, evidence_path, "rejected-draft migration evidence")
    evidence_text = resolve_repo_path(
        root, evidence["ref"], "rejected-draft migration evidence"
    ).read_text(encoding="utf-8")
    if permit["symbol"] not in evidence_text.upper():
        fail("rejected-draft migration evidence does not name the permitted target")
    at = at_bj or now_bj()
    permit.pop("rejected_artifact")
    permit["rejected_artifact_source"] = {
        "ref": legacy_ref,
        "sha256_at_rejection": legacy_sha,
        "mutable_after_authorization": True,
    }
    permit.setdefault("rejected_artifact_history", []).append(
        {
            "source_ref": legacy_ref,
            "sha256_at_rejection": legacy_sha,
            "observed_sha256_at_migration": observed_sha,
            "archive_status": "UNAVAILABLE_SOURCE_MUTATED_BEFORE_SNAPSHOT",
            "migrated_at_bj": at.isoformat(),
        }
    )
    permit["rejected_artifact_migration_evidence"] = evidence
    state["history"].append(
        _history_event(
            state,
            "DD_REJECTED_DRAFT_BINDING_MIGRATED_AFTER_SOURCE_MUTATION",
            at,
            {
                "permit_id": permit_id,
                "target": target,
                "symbol": permit["symbol"],
                "reason": reason.strip(),
                "source_ref": legacy_ref,
                "sha256_at_rejection": legacy_sha,
                "observed_sha256_at_migration": observed_sha,
                "archive_status": "UNAVAILABLE_SOURCE_MUTATED_BEFORE_SNAPSHOT",
                "evidence_sha256": evidence["sha256"],
            },
        )
    )
    return _write_state(state_path, state, root)


def migrate_legacy_rejected_draft_bindings(
    state_path: Path,
    items: list[tuple[str, str, Path]],
    *,
    reason: str,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Migrate an explicit set of legacy mutable rejected-draft bindings atomically."""

    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "phase state")
    state = load_state(state_path, root=root, verify_dependencies=False)
    if state.get("current_phase") != "DD_RESEARCH":
        fail("legacy rejected-draft migration is only allowed in DD_RESEARCH")
    if not items:
        fail("legacy rejected-draft migration requires at least one explicit item")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("legacy rejected-draft migration reason is not substantive")
    permit_ids = [permit_id for permit_id, _, _ in items]
    if len(set(permit_ids)) != len(permit_ids):
        fail("legacy rejected-draft migration items must use unique permits")

    selected: dict[str, tuple[dict[str, Any], str, Path, dict[str, str]]] = {}
    allowed_contexts: set[str] = set()
    for permit_id, target, evidence_path in items:
        permit = state.get("permits", {}).get(permit_id)
        if not isinstance(permit, dict) or permit.get("kind") != "DD":
            fail(f"legacy rejected-draft migration requires current DD permit: {permit_id}")
        if permit.get("target") != target:
            fail(f"legacy rejected-draft migration target mismatch: {permit_id}")
        if permit.get("status") not in {"CORRECTION_AUTHORIZED", "CORRECTION_DISPATCHED"}:
            fail(f"legacy rejected-draft migration requires active correction: {permit_id}")
        legacy = permit.get("rejected_artifact")
        if not isinstance(legacy, dict) or not isinstance(legacy.get("sha256"), str):
            fail(f"permit has no legacy rejected-artifact binding: {permit_id}")
        selected[permit_id] = (permit, target, evidence_path, deepcopy(legacy))
        allowed_contexts.add(f"permits.{permit_id}.rejected_artifact")

    located: set[str] = set()
    for context, binding in _iter_bindings(state):
        if context in allowed_contexts:
            located.add(context)
            continue
        if not isinstance(binding, dict):
            fail(f"{context} binding is invalid")
        artifact = resolve_repo_path(root, binding.get("ref"), context)
        if sha256(artifact) != binding.get("sha256"):
            fail(f"{context} hash changed; legacy migration cannot mask it")
    if located != allowed_contexts:
        fail("legacy rejected-draft bindings were not uniquely located")

    at = at_bj or now_bj()
    for permit_id, (permit, target, evidence_path, legacy) in selected.items():
        evidence = artifact_binding(root, evidence_path, "rejected-draft migration evidence")
        evidence_text = resolve_repo_path(
            root, evidence["ref"], "rejected-draft migration evidence"
        ).read_text(encoding="utf-8")
        if permit["symbol"] not in evidence_text.upper():
            fail(f"migration evidence does not name permitted target: {permit_id}")
        source_path = resolve_repo_path(
            root, legacy.get("ref"), "legacy rejected DD draft", must_exist=False
        )
        observed_sha = sha256(source_path) if source_path.is_file() else None
        if observed_sha == legacy["sha256"]:
            archived = archive_rejected_draft(root, permit_id, legacy)
            permit["rejected_artifact"] = archived
            archive_status = "SNAPSHOT_RECOVERED_BEFORE_SOURCE_CHANGE"
            archive_ref = archived["ref"]
        else:
            permit.pop("rejected_artifact")
            archive_status = (
                "UNAVAILABLE_SOURCE_MUTATED_BEFORE_SNAPSHOT"
                if observed_sha is not None
                else "UNAVAILABLE_SOURCE_MISSING_BEFORE_SNAPSHOT"
            )
            archive_ref = None
        permit["rejected_artifact_source"] = {
            "ref": legacy["ref"],
            "sha256_at_rejection": legacy["sha256"],
            "mutable_after_authorization": True,
        }
        migration = {
            "source_ref": legacy["ref"],
            "sha256_at_rejection": legacy["sha256"],
            "observed_sha256_at_migration": observed_sha,
            "archive_status": archive_status,
            "archive_ref": archive_ref,
            "evidence": evidence,
            "migrated_at_bj": at.isoformat(),
        }
        permit.setdefault("rejected_artifact_migrations", []).append(migration)
        state["history"].append(
            _history_event(
                state,
                "DD_LEGACY_REJECTED_DRAFT_BINDING_MIGRATED",
                at,
                {
                    "permit_id": permit_id,
                    "target": target,
                    "symbol": permit["symbol"],
                    "reason": reason.strip(),
                    "source_ref": legacy["ref"],
                    "sha256_at_rejection": legacy["sha256"],
                    "observed_sha256_at_migration": observed_sha,
                    "archive_status": archive_status,
                    "archive_ref": archive_ref,
                    "evidence_sha256": evidence["sha256"],
                },
            )
        )
    return _write_state(state_path, state, root)


def revoke_unreviewed_result_for_correction(
    state_path: Path,
    permit_id: str,
    target: str,
    correction_task_path: Path,
    *,
    result_sha256: str,
    reason: str,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Revoke an unreviewed COMPLETE transition and return the same DD target."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict) or permit.get("kind") != "DD":
        fail("revoke-unreviewed-result requires a current DD permit")
    if state.get("current_phase") != "DD_RESEARCH":
        fail("revoke-unreviewed-result is only allowed in DD_RESEARCH")
    if permit.get("status") != "COMPLETE" or permit.get("target") != target:
        fail("revoke-unreviewed-result requires the exact COMPLETE permit and original target")
    linkage_error = _permit_plan_error(state, permit)
    if linkage_error:
        fail(linkage_error)
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("revoke-unreviewed-result reason is not substantive")
    results = permit.get("results")
    if not isinstance(results, list) or len(results) != 1:
        fail("revoke-unreviewed-result currently requires exactly one initial result")
    result = results[0]
    artifact = result.get("artifact") if isinstance(result, dict) else None
    if not isinstance(artifact, dict) or artifact.get("sha256") != result_sha256:
        fail("result_sha256 does not match the sole accepted result")
    correction_task = artifact_binding(root, correction_task_path, "DD correction task")
    correction_text = resolve_repo_path(
        root, correction_task["ref"], "DD correction task"
    ).read_text(encoding="utf-8")
    if permit["symbol"] not in correction_text.upper():
        fail("DD correction task does not name its single permitted target")
    if correction_task["ref"] == artifact.get("ref"):
        fail("correction task and unreviewed DD result must be separate artifacts")
    archived = archive_rejected_draft(root, permit_id, artifact)
    accepted_events = [
        event
        for event in state.get("history", [])
        if isinstance(event, dict)
        and event.get("event_type") == "DD_RESULT_ACCEPTED"
        and isinstance(event.get("details"), dict)
        and event["details"].get("permit_id") == permit_id
        and event["details"].get("artifact_sha256") == result_sha256
    ]
    if len(accepted_events) != 1:
        fail("accepted result does not have one unique history event")
    at = at_bj or now_bj()
    accepted_at = parse_bj(result.get("accepted_at_bj"), "result.accepted_at_bj")
    if at <= accepted_at:
        fail("unreviewed result revocation must follow the recorded acceptance")
    revoked = deepcopy(result)
    revoked["artifact"] = archived
    revoked["source_artifact"] = {
        "ref": artifact["ref"],
        "sha256_at_revocation": artifact["sha256"],
        "mutable_after_authorization": True,
    }
    revoked["revoked_at_bj"] = at.isoformat()
    revoked["revocation_reason"] = reason.strip()
    revoked["acceptance_event_id"] = accepted_events[0]["event_id"]
    revoked["acceptance_event_hash"] = accepted_events[0]["event_hash"]
    permit.setdefault("revoked_results", []).append(revoked)
    permit["results"] = []
    permit["correction_task"] = correction_task
    permit["correction_reason"] = reason.strip()
    permit["rejected_artifact"] = archived
    permit["rejected_artifact_source"] = {
        "ref": artifact["ref"],
        "sha256_at_rejection": artifact["sha256"],
        "mutable_after_authorization": True,
    }
    permit["correction_authorized_at_bj"] = at.isoformat()
    permit["status"] = "CORRECTION_AUTHORIZED"
    state["history"].append(
        _history_event(
            state,
            "DD_UNREVIEWED_RESULT_ACCEPTANCE_REVOKED_CORRECTION_AUTHORIZED",
            at,
            {
                "permit_id": permit_id,
                "target": target,
                "symbol": permit["symbol"],
                "reason": reason.strip(),
                "revoked_artifact_sha256": result_sha256,
                "revoked_artifact_archive_ref": archived["ref"],
                "correction_task_sha256": correction_task["sha256"],
                "acceptance_event_id": accepted_events[0]["event_id"],
                "acceptance_event_hash": accepted_events[0]["event_hash"],
                "cio_result_accepted": False,
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def rearm_undelivered_correction(
    state_path: Path,
    permit_id: str,
    target: str,
    *,
    reason: str,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Re-arm one correction whose dispatched turn ended before task acknowledgement."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict) or permit.get("kind") != "DD":
        fail("correction redelivery requires a current DD permit")
    if state.get("current_phase") != "DD_RESEARCH":
        fail("correction redelivery is only allowed in DD_RESEARCH")
    if permit.get("status") != "CORRECTION_DISPATCHED" or permit.get("target") != target:
        fail("correction redelivery requires the exact dispatched correction and original target")
    if permit.get("results"):
        fail("correction redelivery cannot replace an accepted result")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("correction redelivery reason is not substantive")
    task = permit.get("correction_task")
    if not isinstance(task, dict):
        fail("correction redelivery has no active correction task")
    if any(
        isinstance(item, dict) and item.get("task_sha256") == task.get("sha256")
        for item in permit.get("task_acknowledgements", [])
    ):
        fail("correction task was already acknowledged and cannot be redelivered")
    migrations = permit.get("rejected_artifact_migrations", [])
    if not migrations:
        fail("correction redelivery requires the audited legacy-binding migration")
    linkage_error = _permit_plan_error(state, permit)
    if linkage_error:
        fail(linkage_error)
    at = at_bj or now_bj()
    dispatched_at = parse_bj(
        permit.get("correction_dispatched_at_bj"), "permit.correction_dispatched_at_bj"
    )
    if at <= dispatched_at:
        fail("correction redelivery authorization must follow the failed dispatch")
    permit["status"] = "CORRECTION_AUTHORIZED"
    permit["correction_redelivery_count"] = int(permit.get("correction_redelivery_count", 0)) + 1
    permit["correction_redelivery_authorized_at_bj"] = at.isoformat()
    permit["correction_redelivery_reason"] = reason.strip()
    state["history"].append(
        _history_event(
            state,
            "DD_UNACKNOWLEDGED_CORRECTION_REDELIVERY_AUTHORIZED",
            at,
            {
                "permit_id": permit_id,
                "target": target,
                "symbol": permit["symbol"],
                "task_sha256": task["sha256"],
                "reason": reason.strip(),
                "prior_correction_dispatched_at_bj": dispatched_at.isoformat(),
                "redelivery_count": permit["correction_redelivery_count"],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def authorize_dd_revision(
    state_path: Path,
    permit_id: str,
    task_path: Path,
    *,
    reason: str,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Authorize one correction turn on the already bound DD agent."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict) or permit.get("kind") != "DD":
        fail("DD revision requires a DD permit")
    if permit.get("status") != "COMPLETE" or not permit.get("target"):
        fail("DD revision requires a completed, target-bound DD")
    if state.get("current_phase") != "DD_RESEARCH":
        fail("DD revision can only be authorized before DD closes")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("DD revision reason is not substantive")
    task = artifact_binding(root, task_path, "DD revision task")
    task_text = resolve_repo_path(root, task["ref"], "DD revision task").read_text(
        encoding="utf-8"
    )
    if permit["symbol"] not in task_text.upper():
        fail("DD revision task does not name its single permitted target")
    at = at_bj or now_bj()
    completed = parse_bj(
        permit["results"][-1]["accepted_at_bj"], "prior DD result accepted_at_bj"
    )
    if at <= completed:
        fail("DD revision authorization must follow prior result acceptance")
    permit["revision_task"] = task
    permit["revision_reason"] = reason.strip()
    permit["revision_authorized_at_bj"] = at.isoformat()
    permit["status"] = "REVISION_AUTHORIZED"
    state["history"].append(
        _history_event(
            state,
            "DD_REVISION_AUTHORIZED",
            at,
            {"permit_id": permit_id, "symbol": permit["symbol"], "task_sha256": task["sha256"]},
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def accept_agent_result(
    state_path: Path,
    permit_id: str,
    artifact_path: Path,
    *,
    revision_reason: str | None = None,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root)
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict):
        fail("unknown phase permit")
    expected_phase = "DD_RESEARCH" if permit["kind"] == "DD" else "INQUIRY_RESEARCH"
    if state["current_phase"] != expected_phase:
        fail(f"{permit['kind']} result is not accepted in {state['current_phase']}")
    if permit.get("status") not in {
        "DISPATCHED",
        "REVISION_DISPATCHED",
        "CORRECTION_DISPATCHED",
    }:
        fail("agent result requires a recorded dispatch")
    is_revision = permit.get("status") == "REVISION_DISPATCHED"
    is_correction = permit.get("status") == "CORRECTION_DISPATCHED"
    if is_revision:
        expected_reason = permit.get("revision_reason")
        if revision_reason != expected_reason:
            fail("revised result must repeat the authorized revision_reason exactly")
        active_task = permit.get("revision_task")
    elif is_correction:
        expected_reason = permit.get("correction_reason")
        if revision_reason != expected_reason:
            fail("corrected result must repeat the authorized correction reason exactly")
        active_task = permit.get("correction_task")
    elif revision_reason is not None:
        fail("initial result cannot declare a revision_reason")
    else:
        active_task = permit.get("task")
    if not isinstance(active_task, dict):
        fail("agent result has no active task binding")
    acknowledgements = permit.get("task_acknowledgements", [])
    if not any(
        isinstance(item, dict)
        and item.get("task_sha256") == active_task.get("sha256")
        and item.get("task_name") == formal_task_name(permit)
        and item.get("target") == permit.get("target")
        for item in acknowledgements
    ):
        fail("agent result requires prior task signature/permit acknowledgement")
    artifact = artifact_binding(root, artifact_path, f"{permit['kind']} artifact")
    for other_id, other in state.get("permits", {}).items():
        if other_id == permit_id or not isinstance(other, dict):
            continue
        for result in other.get("results", []):
            if result.get("artifact", {}).get("ref") == artifact["ref"]:
                fail("formal DD/inquiry artifacts cannot be shared across permits")
    text = resolve_repo_path(root, artifact["ref"], "agent result").read_text(
        encoding="utf-8"
    )
    if permit["symbol"] not in text.upper():
        fail("agent result does not name its permitted target symbol")
    at = at_bj or now_bj()
    dispatch_field = (
        "revision_dispatched_at_bj"
        if is_revision
        else "correction_dispatched_at_bj" if is_correction else "dispatched_at_bj"
    )
    dispatched = parse_bj(permit[dispatch_field], f"permit.{dispatch_field}")
    if at <= dispatched:
        fail("agent result acceptance must follow recorded dispatch")
    result = {
        "artifact": artifact,
        "accepted_at_bj": at.isoformat(),
        "revision": len(permit.get("results", [])) + 1,
        "revision_reason": revision_reason,
    }
    permit.setdefault("results", []).append(result)
    permit["status"] = "COMPLETE"
    if is_revision:
        permit.pop("revision_task", None)
    if is_correction:
        permit.pop("correction_task", None)
    state["history"].append(
        _history_event(
            state,
            f"{permit['kind']}_RESULT_ACCEPTED",
            at,
            {
                "permit_id": permit_id,
                "symbol": permit["symbol"],
                "artifact_sha256": artifact["sha256"],
                "revision": result["revision"],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def close_dd_and_authorize_inquiry(
    state_path: Path,
    plan_path: Path,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state["current_phase"] != "DD_RESEARCH":
        fail("DD can only be closed from DD_RESEARCH")
    dd_permits = [
        permit
        for permit in state.get("permits", {}).values()
        if isinstance(permit, dict) and permit.get("kind") == "DD"
    ]
    unfinished = [permit["permit_id"] for permit in dd_permits if permit.get("status") != "COMPLETE"]
    if unfinished:
        fail(f"DD permits are unfinished: {unfinished}")
    plan_path = resolve_repo_path(root, plan_path, "inquiry plan")
    plan = read_json(plan_path, "inquiry plan")
    if plan.get("schema_version") != INQUIRY_PLAN_SCHEMA:
        fail(f"inquiry plan schema must be {INQUIRY_PLAN_SCHEMA}")
    for field in ("run_key", "run_instance_id", "input_revision"):
        if plan.get(field) != state.get(field):
            fail(f"inquiry plan {field} mismatch")
    created = parse_bj(plan.get("created_at_bj"), "inquiry plan.created_at_bj")
    accepted_times = [
        parse_bj(permit["results"][-1]["accepted_at_bj"], "DD accepted_at_bj")
        for permit in dd_permits
    ]
    plan_authorized = parse_bj(state["dd_plan"]["authorized_at_bj"], "DD plan authorized_at_bj")
    if created <= max([plan_authorized, *accepted_times]):
        fail("inquiry plan must be created after all DD results are accepted")
    selected_symbols = {item["symbol"] for item in state["dd_plan"]["entries"]}
    decisions = plan.get("decisions")
    if not isinstance(decisions, list):
        fail("inquiry plan.decisions must be an array")
    decision_symbols: set[str] = set()
    seen_task_refs: set[str] = set()
    permits = dict(state.get("permits", {}))
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(decisions):
        context = f"inquiry plan.decisions[{index}]"
        if not isinstance(item, dict):
            fail(f"{context} must be an object")
        symbol = str(item.get("symbol", "")).upper()
        if symbol in decision_symbols:
            fail(f"duplicate inquiry decision symbol: {symbol}")
        decision_symbols.add(symbol)
        required = item.get("required")
        if not isinstance(required, bool):
            fail(f"{context}.required must be boolean")
        reason = item.get("reason")
        if not isinstance(reason, str) or len(reason.strip()) < 12:
            fail(f"{context}.reason is not substantive")
        normalized_item = {"symbol": symbol, "required": required, "reason": reason.strip()}
        if required:
            task = artifact_binding(root, item.get("task_ref"), f"{context}.task_ref")
            if task["ref"] in seen_task_refs:
                fail("two inquiry symbols cannot share a task artifact")
            seen_task_refs.add(task["ref"])
            task_text = resolve_repo_path(root, task["ref"], "inquiry task").read_text(
                encoding="utf-8"
            )
            if symbol not in task_text.upper():
                fail(f"{context}.task_ref does not name its target symbol")
            permit_id = f"inquiry-{uuid.uuid4()}"
            permits[permit_id] = {
                "permit_id": permit_id,
                "kind": "INQUIRY",
                "role": "inquiry-team",
                "symbol": symbol,
                "input_revision": state["input_revision"],
                "screening_credential_id": state["screening_credential"]["credential_id"],
                "task": task,
                "status": "AUTHORIZED",
                "issued_at_bj": (at_bj or now_bj()).isoformat(),
                "target": None,
                "results": [],
            }
            normalized_item.update({"permit_id": permit_id, "task": task})
        normalized.append(normalized_item)
    if decision_symbols != selected_symbols:
        fail(
            "inquiry plan must explicitly decide every DD/reuse symbol: "
            f"missing={sorted(selected_symbols - decision_symbols)} "
            f"unexpected={sorted(decision_symbols - selected_symbols)}"
        )
    at = at_bj or now_bj()
    if at < created:
        fail("inquiry plan acceptance cannot be backdated")
    state["inquiry_plan"] = {
        "plan": artifact_binding(root, plan_path, "inquiry plan"),
        "authorized_at_bj": at.isoformat(),
        "decisions": normalized,
    }
    state["permits"] = permits
    state["current_phase"] = (
        "INQUIRY_RESEARCH" if any(item["required"] for item in normalized) else "CAPITAL_COMPARISON"
    )
    state["history"].append(
        _history_event(
            state,
            "DD_CLOSED_INQUIRY_PLAN_AUTHORIZED",
            at,
            {
                "inquiry_required_count": sum(item["required"] for item in normalized),
                "next_phase": state["current_phase"],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def close_inquiry(
    state_path: Path,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state["current_phase"] != "INQUIRY_RESEARCH":
        fail("inquiry can only be closed from INQUIRY_RESEARCH")
    inquiry_permits = [
        permit
        for permit in state.get("permits", {}).values()
        if isinstance(permit, dict) and permit.get("kind") == "INQUIRY"
    ]
    unfinished = [
        permit["permit_id"] for permit in inquiry_permits if permit.get("status") != "COMPLETE"
    ]
    if unfinished:
        fail(f"inquiry permits are unfinished: {unfinished}")
    at = at_bj or now_bj()
    state["current_phase"] = "CAPITAL_COMPARISON"
    state["history"].append(
        _history_event(
            state,
            "INQUIRY_CLOSED",
            at,
            {"inquiry_count": len(inquiry_permits)},
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def _latest_candidate_versions(funnel: dict[str, Any]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for candidate in funnel.get("candidates", []):
        if isinstance(candidate, dict) and isinstance(candidate.get("versions"), list) and candidate["versions"]:
            latest[str(candidate.get("symbol", "")).upper()] = candidate["versions"][-1]
    return latest


def _light_identity(data: dict[str, Any], state: dict[str, Any], schema: str, context: str) -> None:
    if data.get("schema_version") != schema:
        fail(f"{context}.schema_version must be {schema}")
    for field in (
        "run_key",
        "run_instance_id",
        "input_revision",
        "market_date",
        "fact_cutoff_bj",
    ):
        if data.get(field) != state.get(field):
            fail(f"{context}.{field} mismatch")


def _append_light_binding(state: dict[str, Any], binding: dict[str, str]) -> None:
    bindings = state.setdefault("light_bindings", [])
    if binding not in bindings:
        bindings.append(binding)


def complete_light_dd(
    state_path: Path,
    round_path: Path,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Accept one compact DD round; no permit, acknowledgement, or re-signing."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state.get("schema_version") != LIGHT_SCHEMA:
        fail("complete-light-dd requires a research-phase-run-v2 state")
    if state.get("current_phase") != "DD_RESEARCH":
        fail("light DD can only complete from DD_RESEARCH")
    round_path = resolve_repo_path(root, round_path, "light DD round")
    payload = read_json(round_path, "light DD round")
    _light_identity(payload, state, LIGHT_DD_ROUND_SCHEMA, "light DD round")
    completed_at = parse_bj(payload.get("completed_at_bj"), "light DD round.completed_at_bj")
    screen_at = parse_bj(
        state["screening_credential"]["accepted_at_bj"],
        "screening accepted_at_bj",
    )
    if completed_at < screen_at:
        fail("light DD round predates screening acceptance")
    screening_report = state["screening_credential"]["report"]
    expected_symbols = set(
        screening_report.get(
            "dd_required_symbols",
            screening_report.get("promoted_symbols", {}).get("formal_selection", []),
        )
    )
    expected_routes = {
        route: set(symbols)
        for route, symbols in screening_report.get("qualification_routes", {}).items()
    }
    entries = payload.get("entries")
    if not isinstance(entries, list) or len(entries) != len(expected_symbols):
        fail("light DD round must contain exactly the formal_selection symbols")
    seen: set[str] = set()
    dd_artifacts: set[str] = set()
    for index, entry in enumerate(entries):
        context = f"light DD round.entries[{index}]"
        if not isinstance(entry, dict):
            fail(f"{context} must be an object")
        symbol = str(entry.get("symbol", "")).strip().upper()
        if symbol not in expected_symbols or symbol in seen:
            fail(f"{context}.symbol is duplicate or not selected: {symbol!r}")
        seen.add(symbol)
        route = entry.get("route")
        if route not in {"NEW_DD", "REUSE_MODEL"}:
            fail(f"{context}.route must be NEW_DD or REUSE_MODEL")
        if expected_routes and symbol not in expected_routes.get(route, set()):
            fail(f"{context}.route differs from the accepted dynamic DD qualification")
        dd = entry.get("dd")
        if not isinstance(dd, dict) or dd.get("status") != "COMPLETE":
            fail(f"{context}.dd.status must be COMPLETE")
        artifact_path = _light_binding(root, dd.get("artifact"), f"{context}.dd.artifact")
        identity = repo_ref(root, artifact_path).casefold()
        if identity in dd_artifacts:
            fail("light DD artifacts cannot be shared across securities")
        dd_artifacts.add(identity)
        if dd.get("artifact_scope_symbols") != [symbol]:
            fail(f"{context}.dd.artifact_scope_symbols must contain exactly {symbol}")
        expected_return = dd.get("expected_return_pct")
        if isinstance(expected_return, bool) or not isinstance(expected_return, (int, float)):
            fail(f"{context}.dd.expected_return_pct must be numeric")
        dd_completed = parse_bj(dd.get("completed_at_bj"), f"{context}.dd.completed_at_bj")
        if dd_completed < screen_at or dd_completed > completed_at:
            fail(f"{context}.dd completion is outside the DD round")
        if route == "NEW_DD":
            dispatch = _light_dispatch(
                root,
                dd.get("dispatch"),
                f"{context}.dd.dispatch",
                symbol=symbol,
                role="analyst",
            )
            if dispatch["dispatched_at_bj"] < screen_at or dispatch["dispatched_at_bj"] > dd_completed:
                fail(f"{context}.dd dispatch is outside the authorized DD phase")
            _append_light_binding(state, dd["dispatch"]["task"])
        elif dd.get("dispatch") not in (None, {}):
            fail(f"{context}.dd.dispatch is not used for REUSE_MODEL")
        _append_light_binding(state, dd["artifact"])
    if seen != expected_symbols:
        fail("light DD round symbol coverage mismatch")
    at = at_bj or now_bj()
    if at < completed_at:
        fail("light DD acceptance cannot be backdated")
    round_binding = artifact_binding(root, round_path, "light DD round")
    _append_light_binding(state, round_binding)
    state["light_dd_round"] = {
        "accepted_at_bj": at.isoformat(),
        "round": round_binding,
        "completed_at_bj": completed_at.isoformat(),
        "entries": deepcopy(entries),
    }
    state["current_phase"] = "INQUIRY_RESEARCH"
    state["history"].append(
        _history_event(
            state,
            "LIGHT_DD_ROUND_ACCEPTED",
            at,
            {"security_count": len(entries), "round_sha256": round_binding["sha256"]},
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def complete_light_inquiry(
    state_path: Path,
    round_path: Path,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Accept the per-security inquiry decisions and any single required round."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state.get("schema_version") != LIGHT_SCHEMA:
        fail("complete-light-inquiry requires a research-phase-run-v2 state")
    if state.get("current_phase") != "INQUIRY_RESEARCH":
        fail("light inquiry can only complete from INQUIRY_RESEARCH")
    round_path = resolve_repo_path(root, round_path, "light inquiry round")
    payload = read_json(round_path, "light inquiry round")
    _light_identity(payload, state, LIGHT_INQUIRY_ROUND_SCHEMA, "light inquiry round")
    completed_at = parse_bj(
        payload.get("completed_at_bj"), "light inquiry round.completed_at_bj"
    )
    dd_completed_at = parse_bj(
        state["light_dd_round"]["completed_at_bj"], "light DD completed_at_bj"
    )
    if completed_at < dd_completed_at:
        fail("light inquiry round predates DD completion")
    dd_by_symbol = {
        entry["symbol"]: entry
        for entry in state["light_dd_round"]["entries"]
    }
    entries = payload.get("entries")
    if not isinstance(entries, list) or len(entries) != len(dd_by_symbol):
        fail("light inquiry round must cover every completed DD symbol")
    seen: set[str] = set()
    inquiry_artifacts: set[str] = set()
    for index, entry in enumerate(entries):
        context = f"light inquiry round.entries[{index}]"
        if not isinstance(entry, dict):
            fail(f"{context} must be an object")
        symbol = str(entry.get("symbol", "")).strip().upper()
        if symbol not in dd_by_symbol or symbol in seen:
            fail(f"{context}.symbol is duplicate or absent from DD: {symbol!r}")
        seen.add(symbol)
        inquiry = entry.get("inquiry")
        if not isinstance(inquiry, dict) or not isinstance(inquiry.get("required"), bool):
            fail(f"{context}.inquiry.required must be boolean")
        dd_return = dd_by_symbol[symbol]["dd"]["expected_return_pct"]
        if inquiry["required"]:
            if dd_return <= 0:
                fail(f"{context} cannot require inquiry for non-positive DD return")
            if inquiry.get("status") != "COMPLETE" or inquiry.get("rounds") != 1:
                fail(f"{context} required inquiry must complete exactly one round")
            artifact_path = _light_binding(
                root, inquiry.get("artifact"), f"{context}.inquiry.artifact"
            )
            identity = repo_ref(root, artifact_path).casefold()
            if identity in inquiry_artifacts:
                fail("light inquiry artifacts cannot be shared across securities")
            inquiry_artifacts.add(identity)
            if inquiry.get("artifact_scope_symbols") != [symbol]:
                fail(f"{context}.inquiry.artifact_scope_symbols must contain exactly {symbol}")
            dispatch = _light_dispatch(
                root,
                inquiry.get("dispatch"),
                f"{context}.inquiry.dispatch",
                symbol=symbol,
                role="inquiry-team",
            )
            inquiry_completed = parse_bj(
                inquiry.get("completed_at_bj"), f"{context}.inquiry.completed_at_bj"
            )
            if dispatch["dispatched_at_bj"] < dd_completed_at or dispatch["dispatched_at_bj"] > inquiry_completed:
                fail(f"{context}.inquiry dispatch is outside the inquiry phase")
            if inquiry_completed > completed_at:
                fail(f"{context}.inquiry completion is after the round completion")
            post_return = inquiry.get("post_inquiry_expected_return_pct")
            if isinstance(post_return, bool) or not isinstance(post_return, (int, float)):
                fail(f"{context}.inquiry.post_inquiry_expected_return_pct must be numeric")
            _append_light_binding(state, inquiry["dispatch"]["task"])
            _append_light_binding(state, inquiry["artifact"])
        else:
            if inquiry.get("status") not in {"NOT_REQUIRED", "VALID_PRIOR_INQUIRY_REUSED"}:
                fail(f"{context}.inquiry.status is invalid for required=false")
            reason = inquiry.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                fail(f"{context}.inquiry.reason must be non-empty")
            if inquiry.get("status") == "VALID_PRIOR_INQUIRY_REUSED":
                _light_binding(root, inquiry.get("artifact"), f"{context}.inquiry.artifact")
                _append_light_binding(state, inquiry["artifact"])
    if seen != set(dd_by_symbol):
        fail("light inquiry round symbol coverage mismatch")
    at = at_bj or now_bj()
    if at < completed_at:
        fail("light inquiry acceptance cannot be backdated")
    round_binding = artifact_binding(root, round_path, "light inquiry round")
    _append_light_binding(state, round_binding)
    state["light_inquiry_round"] = {
        "accepted_at_bj": at.isoformat(),
        "round": round_binding,
        "completed_at_bj": completed_at.isoformat(),
        "entries": deepcopy(entries),
    }
    state["current_phase"] = "CAPITAL_COMPARISON"
    state["history"].append(
        _history_event(
            state,
            "LIGHT_INQUIRY_ROUND_ACCEPTED",
            at,
            {
                "required_count": sum(
                    1 for entry in entries if entry["inquiry"]["required"]
                ),
                "round_sha256": round_binding["sha256"],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def accept_light_capital(
    state_path: Path,
    funnel_path: Path,
    competition_path: Path,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Close a lightweight run after final funnel and capital validation."""

    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state.get("schema_version") != LIGHT_SCHEMA:
        fail("accept-light-capital requires a research-phase-run-v2 state")
    if state.get("current_phase") != "CAPITAL_COMPARISON":
        fail("light capital comparison can only be accepted from CAPITAL_COMPARISON")
    funnel_path = resolve_repo_path(root, funnel_path, "light final funnel")
    funnel = read_json(funnel_path, "light final funnel")
    report = validate_funnel(funnel_path, root=root)
    if report.get("schema_version") != FUNNEL_LIGHT_SCHEMA_VERSION:
        fail("light capital acceptance requires research-funnel-v3")
    expected_qualification_schema = state.get("qualification_schema_version")
    if expected_qualification_schema is not None:
        if funnel.get("qualification_schema_version") != expected_qualification_schema:
            fail("light final funnel lacks the active dynamic DD qualification schema")
        if report.get("qualification_schema_version") != expected_qualification_schema:
            fail("light final funnel did not independently validate the dynamic DD universe")
    for field in (
        "run_key",
        "run_instance_id",
        "input_revision",
        "market_date",
        "fact_cutoff_bj",
    ):
        if funnel.get(field) != state.get(field):
            fail(f"light final funnel {field} mismatch")
    if _funnel_input_manifest(root, funnel) != state["input_manifest"]:
        fail("light final funnel input manifest differs from locked inputs")
    final_records = {
        item["symbol"]: item for item in funnel.get("research_records", [])
    }
    dd_entries = {item["symbol"]: item for item in state["light_dd_round"]["entries"]}
    inquiry_entries = {
        item["symbol"]: item for item in state["light_inquiry_round"]["entries"]
    }
    if set(final_records) != set(dd_entries) or set(final_records) != set(inquiry_entries):
        fail("light final funnel symbols differ from completed DD/inquiry rounds")
    for symbol, record in final_records.items():
        if record.get("route") != dd_entries[symbol].get("route"):
            fail(f"{symbol} final route differs from the DD round")
        if canonical_hash(record.get("dd")) != canonical_hash(dd_entries[symbol].get("dd")):
            fail(f"{symbol} final DD differs from the accepted DD round")
        if canonical_hash(record.get("inquiry")) != canonical_hash(
            inquiry_entries[symbol].get("inquiry")
        ):
            fail(f"{symbol} final inquiry differs from the accepted inquiry round")
    competition_path = resolve_repo_path(root, competition_path, "light capital competition")
    competition = read_json(competition_path, "light capital competition")
    competition_report = validate_competition(competition_path, root=root)
    if competition_report.get("status") != "PASS":
        fail("light capital competition validator failed")
    if competition.get("run_key") != state["run_key"]:
        fail("light capital competition run_key mismatch")
    decision_date = competition_report.get("decision_date") or competition.get(
        "decision_date", competition.get("market_date")
    )
    if decision_date != state["market_date"]:
        fail("light capital competition decision_date mismatch")
    declared_competition = funnel["capital_comparison"]["artifact"]
    actual_competition = artifact_binding(root, competition_path, "light capital competition")
    if declared_competition != actual_competition:
        fail("light final funnel capital comparison binding mismatch")
    at = at_bj or now_bj()
    if at < parse_bj(funnel.get("as_of_bj"), "light final funnel.as_of_bj"):
        fail("light capital acceptance cannot be backdated")
    funnel_binding = artifact_binding(root, funnel_path, "light final funnel")
    _append_light_binding(state, funnel_binding)
    _append_light_binding(state, actual_competition)
    state["capital_acceptance"] = {
        "accepted_at_bj": at.isoformat(),
        "funnel": funnel_binding,
        "competition": actual_competition,
        "funnel_report": report,
        "competition_report": competition_report,
    }
    state["current_phase"] = "FINAL_RELEASE_READY"
    state["history"].append(
        _history_event(
            state,
            "LIGHT_CAPITAL_COMPARISON_ACCEPTED",
            at,
            {
                "funnel_sha256": funnel_binding["sha256"],
                "competition_sha256": actual_competition["sha256"],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def accept_capital(
    state_path: Path,
    funnel_path: Path,
    competition_path: Path,
    *,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state["current_phase"] != "CAPITAL_COMPARISON":
        fail("capital comparison can only be accepted from CAPITAL_COMPARISON")
    funnel_path = resolve_repo_path(root, funnel_path, "final funnel")
    funnel = read_json(funnel_path, "final funnel")
    funnel_report = validate_funnel(funnel_path, root=root)
    if funnel_report.get("schema_version") != FUNNEL_SUBSTANCE_SCHEMA_VERSION:
        fail("final capital acceptance requires research-funnel-v2")
    for field, expected in (
        ("run_key", state["run_key"]),
        ("run_instance_id", state["run_instance_id"]),
        ("input_revision", state["input_revision"]),
        ("market_date", state["market_date"]),
        ("fact_cutoff_bj", state["fact_cutoff_bj"]),
    ):
        if funnel.get(field) != expected:
            fail(f"final funnel {field} mismatch")
    if _funnel_input_manifest(root, funnel) != state["input_manifest"]:
        fail("final funnel input manifest differs from the active locked input version")
    if funnel_report.get("routed_symbols", {}).get("RECOVERY_PREEXISTING_DD"):
        fail(
            "new compliant run cannot migrate RECOVERY_PREEXISTING_DD; "
            "explicitly recheck as REUSE_MODEL or run a fresh permitted DD"
        )
    planned_new = {
        item["symbol"] for item in state["dd_plan"]["entries"] if item["route"] == "NEW_DD"
    }
    planned_reuse = {
        item["symbol"] for item in state["dd_plan"]["entries"] if item["route"] == "REUSE_MODEL"
    }
    planned_holding_reunderwrites = {
        item["symbol"]
        for item in state["dd_plan"]["entries"]
        if item["route"] == "HOLDING_REUNDERWRITE"
    }
    routed = funnel_report.get("routed_symbols", {})
    if set(routed.get("NEW_DD", [])) != planned_new:
        fail("final funnel NEW_DD symbols differ from the authorized DD plan")
    if set(routed.get("REUSE_MODEL", [])) != planned_reuse:
        fail("final funnel REUSE_MODEL symbols differ from the authorized DD plan")
    latest = _latest_candidate_versions(funnel)
    dd_authorized_at = parse_bj(
        state["dd_plan"]["authorized_at_bj"], "DD plan authorized_at_bj"
    )
    capital_phase_at = max(
        parse_bj(event["at_bj"], "phase history at_bj")
        for event in state["history"]
        if event["event_type"] in {"DD_CLOSED_INQUIRY_PLAN_AUTHORIZED", "INQUIRY_CLOSED"}
    )
    dd_plan_by_permit = {
        item.get("permit_id"): item
        for item in state["dd_plan"]["entries"]
        if isinstance(item, dict) and isinstance(item.get("permit_id"), str)
    }
    for symbol in planned_new | planned_reuse:
        version = latest.get(symbol)
        if not isinstance(version, dict):
            fail(f"planned symbol is absent from final funnel: {symbol}")
        selection = version.get("research_selection", {})
        if parse_bj(selection.get("at_bj"), f"{symbol} research_selection.at_bj") < dd_authorized_at:
            fail(f"{symbol} final research selection predates DD authorization")
        if parse_bj(
            version.get("capital_decision", {}).get("at_bj"),
            f"{symbol} capital_decision.at_bj",
        ) < capital_phase_at:
            fail(f"{symbol} capital decision predates CAPITAL_COMPARISON")
    for permit in state.get("permits", {}).values():
        if not isinstance(permit, dict) or permit.get("kind") != "DD":
            continue
        if permit.get("status") != "COMPLETE":
            fail("final funnel cannot use an unfinished DD permit")
        plan_entry = dd_plan_by_permit.get(permit.get("permit_id"))
        route = plan_entry.get("route") if isinstance(plan_entry, dict) else None
        if route == "HOLDING_REUNDERWRITE":
            continue
        version = latest.get(permit["symbol"])
        if not isinstance(version, dict):
            fail(f"permitted DD symbol is absent from final funnel: {permit['symbol']}")
        ref = version.get("formal_research", {}).get("dd_artifact")
        binding = artifact_binding(root, ref, "final funnel DD artifact")
        if binding != permit["results"][-1]["artifact"]:
            fail(f"final funnel DD artifact differs from accepted result: {permit['symbol']}")
        formal = version.get("formal_research", {})
        if parse_bj(formal.get("dd_dispatched_at_bj"), "formal DD dispatched_at_bj") < parse_bj(
            permit["dispatched_at_bj"], "permit.dispatched_at_bj"
        ):
            fail(f"{permit['symbol']} final DD dispatch predates the permitted dispatch")
        if parse_bj(formal.get("at_bj"), "formal DD at_bj") < parse_bj(
            permit["results"][-1]["accepted_at_bj"], "accepted DD at_bj"
        ):
            fail(f"{permit['symbol']} final DD completion predates accepted DD evidence")
    competition_path = resolve_repo_path(root, competition_path, "capital competition")
    competition = read_json(competition_path, "capital competition")
    competition_report = validate_competition(competition_path, root=root)
    if competition_report.get("status") != "PASS":
        fail(f"capital competition validator failed: {competition_report.get('errors')}")
    if competition.get("run_key") != state["run_key"]:
        fail("capital competition run_key mismatch")
    competition_decision_date = competition_report.get("decision_date")
    if not isinstance(competition_decision_date, str):
        competition_decision_date = competition.get(
            "decision_date", competition.get("market_date")
        )
    if competition_decision_date != state["market_date"]:
        fail("capital competition decision_date differs from phase market attribution date")
    if parse_bj(competition.get("as_of_bj"), "capital competition.as_of_bj") < capital_phase_at:
        fail("capital competition predates CAPITAL_COMPARISON")
    alternatives = competition.get("alternatives")
    if not isinstance(alternatives, list):
        fail("capital competition alternatives must be an array")
    for symbol in planned_holding_reunderwrites:
        matches = [
            item
            for item in alternatives
            if isinstance(item, dict)
            and str(item.get("symbol", "")).upper() == symbol
            and item.get("asset_class") == "EXISTING_POSITION"
        ]
        if len(matches) != 1:
            fail(
                "HOLDING_REUNDERWRITE must map to exactly one EXISTING_POSITION "
                f"capital alternative: {symbol}"
            )
        permit_matches = [
            permit
            for permit in state.get("permits", {}).values()
            if isinstance(permit, dict)
            and permit.get("kind") == "DD"
            and permit.get("symbol") == symbol
            and permit.get("route") == "HOLDING_REUNDERWRITE"
        ]
        if len(permit_matches) != 1:
            fail(f"HOLDING_REUNDERWRITE has no unique completed DD permit: {symbol}")
        dd_ref = permit_matches[0]["results"][-1]["artifact"]["ref"]
        evidence_refs = matches[0].get("evidence_refs")
        if not isinstance(evidence_refs, list) or dd_ref not in evidence_refs:
            fail(
                "HOLDING_REUNDERWRITE capital alternative must bind the accepted "
                f"DD artifact: {symbol}"
            )
    at = at_bj or now_bj()
    funnel_as_of = parse_bj(funnel.get("as_of_bj"), "final funnel.as_of_bj")
    if at < funnel_as_of:
        fail("capital acceptance cannot be backdated")
    state["capital_acceptance"] = {
        "accepted_at_bj": at.isoformat(),
        "funnel": artifact_binding(root, funnel_path, "final funnel"),
        "competition": artifact_binding(root, competition_path, "capital competition"),
        "funnel_report": funnel_report,
        "competition_report": competition_report,
    }
    state["current_phase"] = "FINAL_RELEASE_READY"
    state["history"].append(
        _history_event(
            state,
            "CAPITAL_COMPARISON_ACCEPTED",
            at,
            {
                "funnel_sha256": state["capital_acceptance"]["funnel"]["sha256"],
                "competition_sha256": state["capital_acceptance"]["competition"]["sha256"],
                "holding_reunderwrite_count": len(planned_holding_reunderwrites),
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def _light_binding_observations(
    root: Path, bindings: list[Any]
) -> list[dict[str, Any]]:
    """Return an audit-safe snapshot of current v2 binding integrity."""

    observations: list[dict[str, Any]] = []
    for index, binding in enumerate(bindings):
        observation: dict[str, Any] = {
            "index": index,
            "binding": deepcopy(binding),
            "observed_sha256_at_reopen": None,
            "status": "INVALID_BINDING",
        }
        if isinstance(binding, dict):
            ref = binding.get("ref")
            expected = binding.get("sha256")
            try:
                artifact = resolve_repo_path(
                    root,
                    ref,
                    f"superseded light_bindings[{index}]",
                    must_exist=False,
                )
            except ValueError:
                observation["status"] = "INVALID_REF"
            else:
                if artifact.is_file():
                    observed = sha256(artifact)
                    observation["observed_sha256_at_reopen"] = observed
                    observation["status"] = (
                        "MATCHED" if observed == expected else "HASH_CHANGED"
                    )
                else:
                    observation["status"] = "MISSING"
        observations.append(observation)
    return observations


def _archive_and_clear_light_cycle(
    root: Path,
    state: dict[str, Any],
    superseded_cycle: dict[str, Any],
) -> None:
    """Preserve v2 lineage while removing obsolete live dependency bindings."""

    if state.get("schema_version") != LIGHT_SCHEMA:
        return
    bindings = deepcopy(state.get("light_bindings", []))
    observations = _light_binding_observations(root, bindings)
    superseded_cycle["light_cycle_archive"] = {
        "light_bindings": bindings,
        "binding_observations": observations,
        "light_dd_round": deepcopy(state.get("light_dd_round")),
        "light_inquiry_round": deepcopy(state.get("light_inquiry_round")),
        "capital_acceptance": deepcopy(state.get("capital_acceptance")),
    }
    superseded_cycle["light_binding_count"] = len(bindings)
    superseded_cycle["changed_light_binding_count"] = sum(
        item["status"] == "HASH_CHANGED" for item in observations
    )
    state["light_bindings"] = []
    state.pop("light_dd_round", None)
    state.pop("light_inquiry_round", None)


def record_late_evidence(
    state_path: Path,
    evidence_path: Path,
    *,
    published_at_bj: str,
    impact: str,
    reason: str,
    affected_symbols: list[str],
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root)
    if state.get("current_phase") in TERMINAL_PHASES:
        fail("structurally terminated research runs are immutable")
    published = parse_bj(published_at_bj, "published_at_bj")
    cutoff = parse_bj(state["fact_cutoff_bj"], "state.fact_cutoff_bj")
    if published > cutoff:
        fail("evidence published after the fixed fact cutoff belongs to a new fact window")
    if impact not in {"LOCAL_NO_SCOPE_CHANGE", "RESCREEN_SCOPE_OR_PRIORITY"}:
        fail("impact must be LOCAL_NO_SCOPE_CHANGE or RESCREEN_SCOPE_OR_PRIORITY")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("late-evidence reason is not substantive")
    symbols = sorted({symbol.upper() for symbol in affected_symbols})
    if not symbols or any(not SYMBOL.fullmatch(symbol) for symbol in symbols):
        fail("affected_symbols must contain valid, explicit security codes")
    binding = artifact_binding(root, evidence_path, "late evidence")
    if binding["ref"] in {item["ref"] for item in state.get("evidence_manifest", [])}:
        fail("late evidence artifact was already registered")
    at = at_bj or now_bj()
    item = {
        **binding,
        "published_at_bj": published.isoformat(),
        "registered_at_bj": at.isoformat(),
        "impact": impact,
        "reason": reason.strip(),
        "affected_symbols": symbols,
    }
    state.setdefault("evidence_manifest", []).append(item)
    if impact == "RESCREEN_SCOPE_OR_PRIORITY":
        superseded_cycle = {
            "superseded_at_bj": at.isoformat(),
            "input_revision": state["input_revision"],
            "prior_phase": state["current_phase"],
            "screening_credential_id": (state.get("screening_credential") or {}).get("credential_id"),
            "reason": reason.strip(),
            "evidence": binding,
        }
        _archive_and_clear_light_cycle(root, state, superseded_cycle)
        state.setdefault("superseded_cycles", []).append(superseded_cycle)
        state["input_revision"] += 1
        state["input_manifest"] = sorted(
            [*state["input_manifest"], {"ref": binding["ref"], "sha256": binding["sha256"]}],
            key=lambda entry: entry["ref"],
        )
        state["input_manifest_hash"] = canonical_hash(state["input_manifest"])
        for key in ("screening_credential", "dd_plan", "inquiry_plan", "capital_acceptance"):
            state.pop(key, None)
        state["permits"] = {}
        state["agent_registry"] = {}
        state["current_phase"] = "ECONOMIC_SCREEN"
    state["history"].append(
        _history_event(
            state,
            "LATE_EVIDENCE_REGISTERED",
            at,
            {
                "impact": impact,
                "evidence_sha256": binding["sha256"],
                "affected_symbols": symbols,
                "current_phase": state["current_phase"],
                "input_revision": state["input_revision"],
            },
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def reopen_inputs(
    state_path: Path,
    input_refs: list[str | Path],
    *,
    reason: str,
    affected_symbols: list[str],
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state = load_state(state_path, root=root, verify_dependencies=False)
    if state.get("current_phase") in TERMINAL_PHASES:
        fail("structurally terminated research runs are immutable")
    if not isinstance(reason, str) or len(reason.strip()) < 12:
        fail("input reopen reason is not substantive")
    symbols = sorted({symbol.upper() for symbol in affected_symbols})
    if not symbols or any(not SYMBOL.fullmatch(symbol) for symbol in symbols):
        fail("input reopen requires explicit affected_symbols")
    manifest = artifact_manifest(root, input_refs, "reopened input")
    if manifest == state["input_manifest"]:
        stale_light_bindings = (
            state.get("schema_version") == LIGHT_SCHEMA
            and any(
                item["status"] != "MATCHED"
                for item in _light_binding_observations(
                    root, deepcopy(state.get("light_bindings", []))
                )
            )
        )
        if not stale_light_bindings:
            fail("input reopen did not change the locked manifest")
    at = at_bj or now_bj()
    superseded_cycle = {
        "superseded_at_bj": at.isoformat(),
        "input_revision": state["input_revision"],
        "prior_phase": state["current_phase"],
        "screening_credential_id": (state.get("screening_credential") or {}).get("credential_id"),
        "reason": reason.strip(),
        "affected_symbols": symbols,
        "prior_input_manifest_hash": state["input_manifest_hash"],
    }
    _archive_and_clear_light_cycle(root, state, superseded_cycle)
    state.setdefault("superseded_cycles", []).append(superseded_cycle)
    state["input_revision"] += 1
    state["input_manifest"] = manifest
    state["input_manifest_hash"] = canonical_hash(manifest)
    if state.get("schema_version") == LIGHT_SCHEMA:
        # V2 keeps a role-indexed contract in addition to the ordered manifest.
        # Both describe the same locked Scout/ETF artifacts and therefore must
        # move in the same sealed state revision.  Leaving the old contract in
        # place writes an internally inconsistent state before read-back fails.
        state["input_contract"] = _light_input_contract(root, manifest)
    for key in ("screening_credential", "dd_plan", "inquiry_plan", "capital_acceptance"):
        state.pop(key, None)
    state["permits"] = {}
    state["agent_registry"] = {}
    state["current_phase"] = "ECONOMIC_SCREEN"
    event_details = {
        "input_revision": state["input_revision"],
        "input_manifest_hash": state["input_manifest_hash"],
        "affected_symbols": symbols,
        "reason": reason.strip(),
    }
    if state.get("schema_version") == LIGHT_SCHEMA:
        event_details["input_contract"] = state["input_contract"]
    state["history"].append(
        _history_event(
            state,
            "INPUT_VERSION_REOPENED",
            at,
            event_details,
        )
    )
    return _write_state(resolve_repo_path(root, state_path, "phase state"), state, root)


def repair_reopen_input_contract(
    state_path: Path,
    *,
    reason: str,
    operator: str,
    root: Path | None = None,
    at_bj: datetime | None = None,
) -> dict[str, Any]:
    """Repair only the historical partial-write shape from a V2 input reopen.

    The old reopen implementation sealed the new manifest before discovering
    that the role-indexed input contract still described the previous inputs.
    This recovery path is deliberately narrower than a general state repair:
    the reopened input revision and its audit event must already be complete,
    all locked input hashes must match disk, and no live research work may be
    present in the reopened cycle.
    """

    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "phase state")
    state = load_state(
        state_path,
        root=root,
        verify_dependencies=False,
        verify_input_contract=False,
    )
    if state.get("schema_version") != LIGHT_SCHEMA:
        fail("input contract repair is only supported for research-phase-run-v2")
    if state.get("current_phase") != "ECONOMIC_SCREEN":
        fail("input contract repair requires the reopened ECONOMIC_SCREEN phase")
    if not isinstance(reason, str) or len(reason.strip()) < 20:
        fail("input contract repair reason is not substantive")
    if not isinstance(operator, str) or not operator.strip():
        fail("input contract repair operator must be non-empty")
    if state.get("light_bindings"):
        fail("input contract repair cannot discard accepted research bindings")
    for key in (
        "screening_credential",
        "light_dd_round",
        "light_inquiry_round",
        "capital_acceptance",
    ):
        if key in state:
            fail(f"input contract repair found unexpected live research field: {key}")
    history = state.get("history", [])
    if not history or history[-1].get("event_type") != "INPUT_VERSION_REOPENED":
        fail("input contract repair requires a trailing INPUT_VERSION_REOPENED event")
    reopen_details = history[-1].get("details")
    if not isinstance(reopen_details, dict):
        fail("input contract repair reopen event details are invalid")
    if reopen_details.get("input_revision") != state.get("input_revision"):
        fail("input contract repair input_revision differs from the reopen event")
    if reopen_details.get("input_manifest_hash") != state.get("input_manifest_hash"):
        fail("input contract repair manifest hash differs from the reopen event")
    manifest = state.get("input_manifest")
    if not isinstance(manifest, list):
        fail("input contract repair manifest is invalid")
    for index, binding in enumerate(manifest):
        if not isinstance(binding, dict):
            fail(f"input contract repair manifest[{index}] is invalid")
        artifact = resolve_repo_path(
            root, binding.get("ref"), f"input contract repair manifest[{index}]"
        )
        if sha256(artifact) != binding.get("sha256"):
            fail(f"input contract repair manifest[{index}] hash is not current")
    expected_contract = _light_input_contract(root, manifest)
    prior_contract = state.get("input_contract")
    if prior_contract == expected_contract:
        fail("input contract already matches the reopened manifest")
    at = at_bj or now_bj()
    if at.tzinfo is None or at.utcoffset() != timedelta(hours=8):
        fail("input contract repair time must use Beijing UTC+08:00")
    if at < parse_bj(state["updated_at_bj"], "state.updated_at_bj"):
        fail("input contract repair cannot be backdated")
    state["input_contract"] = expected_contract
    state["history"].append(
        _history_event(
            state,
            "INPUT_CONTRACT_SYNC_REPAIRED",
            at,
            {
                "operator": operator.strip(),
                "reason": reason.strip(),
                "input_revision": state["input_revision"],
                "input_manifest_hash": state["input_manifest_hash"],
                "prior_input_contract_hash": canonical_hash(prior_contract),
                "repaired_input_contract": expected_contract,
                "prior_work_migrated": False,
                "reopen_event_id": history[-1].get("event_id"),
            },
        )
    )
    return _write_state(state_path, state, root)


def verify_release_ready(
    state_path: Path,
    *,
    closure: dict[str, Any],
    root: Path | None = None,
) -> dict[str, Any]:
    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "phase state")
    state = load_state(state_path, root=root)
    if state["current_phase"] != "FINAL_RELEASE_READY":
        fail(f"research phase is {state['current_phase']}, not FINAL_RELEASE_READY")
    for field in ("run_key", "market_date"):
        closure_value = closure.get(field) or (closure.get("date") if field == "market_date" else None)
        if closure_value != state[field]:
            fail(f"closure {field} differs from phase state")
    if closure.get("phase_run_instance_id") != state["run_instance_id"]:
        fail("closure phase_run_instance_id mismatch")
    if closure.get("phase_input_revision") != state["input_revision"]:
        fail("closure phase_input_revision mismatch")
    expected_funnel = state["capital_acceptance"]["funnel"]["ref"]
    expected_competition = state["capital_acceptance"]["competition"]["ref"]
    closure_funnel = repo_ref(
        root, resolve_repo_path(root, closure.get("funnel_ref"), "closure funnel")
    )
    if closure_funnel != expected_funnel:
        fail("closure funnel_ref differs from phase-accepted funnel")
    capital_gate = closure.get("capital_competition_gate")
    if not isinstance(capital_gate, dict):
        fail("closure capital competition differs from phase-accepted artifact")
    closure_competition = repo_ref(
        root,
        resolve_repo_path(root, capital_gate.get("artifact"), "closure capital competition"),
    )
    if closure_competition != expected_competition:
        fail("closure capital competition differs from phase-accepted artifact")
    return {
        "status": "PASS",
        "state_ref": repo_ref(root, state_path),
        "state_sha256": sha256(state_path),
        "state_digest": state["state_digest"],
        "run_instance_id": state["run_instance_id"],
        "run_key": state["run_key"],
        "market_date": state["market_date"],
        "input_revision": state["input_revision"],
        "current_phase": state["current_phase"],
    }


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _context(message: str, event: str = "SessionStart") -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": message,
        }
    }


def _permit_from_message(message: Any) -> str | None:
    if not isinstance(message, str):
        return None
    match = PERMIT_TOKEN.search(message)
    return match.group(1) if match else None


def _task_hash_from_message(message: Any) -> str | None:
    if not isinstance(message, str):
        return None
    match = TASK_HASH_TOKEN.search(message)
    return match.group(1).lower() if match else None


def _scope_from_message(message: Any) -> str | None:
    if not isinstance(message, str):
        return None
    match = SCOPE_TOKEN.search(message)
    return match.group(1).upper() if match else None


def formal_dispatch_message(permit: dict[str, Any], task_text: str) -> str:
    """Return the formal message delivered unchanged through Desktop encryption."""

    task = permit.get("correction_task") or permit.get("revision_task") or permit.get("task")
    task_name = formal_task_name(permit)
    return (
        f"RESEARCH_PHASE_PERMIT={permit['permit_id']}\n"
        f"RESEARCH_PHASE_TASK_SHA256={task['sha256']}\n"
        f"RESEARCH_PHASE_SCOPE_SYMBOLS={permit['symbol']}\n\n"
        f"{task_text.rstrip()}\n\n"
        "[阶段开工签名核验]\n"
        "无需在可见回复中重复或摘要复述任务单；在运行 boot 或任何其他工具前，"
        "必须先执行内部permit签名核验：\n"
        "python -X utf8 scripts/research_phase.py acknowledge-task "
        f"--permit {permit['permit_id']} --task-name {task_name}\n"
        "该命令未通过时不得开展研究，也不得提交产出。\n"
    )


def _tool_basename(name: Any) -> str:
    value = str(name or "")
    # Desktop 26.903 emits concatenated namespace/function names to hooks.
    # These are observed wire aliases, not fuzzy suffix matching.
    desktop_aliases = {
        "collaborationspawn_agent": "spawn_agent",
        "collaborationfollowup_task": "followup_task",
    }
    if value in desktop_aliases:
        return desktop_aliases[value]
    for separator in (".", "__"):
        if separator in value:
            value = value.rsplit(separator, 1)[-1]
    return value


def _employee_phase_mutation(command: Any) -> str | None:
    """Identify a phase-state CLI mutation in an employee Bash command."""

    if not isinstance(command, str):
        return None
    lowered = command.lower().replace("\\", "/")
    invocation = re.search(
        r"(?:^|[;&|]\s*)\s*(?:&\s*)?python(?:\.exe)?\b([^;&|]*)",
        lowered,
    )
    if not invocation:
        return None
    segment = invocation.group(0)
    if "research_phase.py" not in segment:
        return None
    for name in EMPLOYEE_FORBIDDEN_PHASE_COMMANDS:
        if re.search(rf"(?<![a-z0-9_-]){re.escape(name)}(?![a-z0-9_-])", segment):
            return name
    return None


def _extract_agent_target(value: Any) -> str | None:
    """Extract a spawned agent identifier from structured PostToolUse output."""

    if isinstance(value, dict):
        for key in ("agent_id", "agentId", "target", "canonical_task_name", "task_name"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        for item in value.values():
            found = _extract_agent_target(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _extract_agent_target(item)
            if found:
                return found
    elif isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            decoded = None
        if decoded is not None:
            found = _extract_agent_target(decoded)
            if found:
                return found
        match = re.search(r"(?:agent_id|agentId|target)\s*[:=]\s*[\"']?([^\s\"',}]+)", value)
        if match:
            return match.group(1)
    return None


def _check_permit(
    state: dict[str, Any],
    permit_id: str | None,
    *,
    role: str,
    message: Any,
    task_name: str,
    target: str | None,
    for_spawn: bool,
    root: Path,
) -> str | None:
    if not permit_id:
        return "missing or invalid explicit task_name phase permit"
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict):
        return "unknown or superseded phase permit"
    if permit.get("role") != role:
        return "phase permit role mismatch"
    if task_name != formal_task_name(permit) or permit_id_from_task_name(task_name) != permit_id:
        return "task_name does not exactly encode the phase permit"
    if permit.get("input_revision") != state.get("input_revision"):
        return "phase permit belongs to an old input revision"
    linkage_error = _permit_plan_error(state, permit)
    if linkage_error:
        return linkage_error
    expected_phase = "DD_RESEARCH" if permit.get("kind") == "DD" else "INQUIRY_RESEARCH"
    if state.get("current_phase") != expected_phase:
        return f"phase permit is not usable in {state.get('current_phase')}"
    if for_spawn:
        if permit.get("status") != "AUTHORIZED" or permit.get("target") is not None:
            return "phase permit is already consumed, dispatched, or closed"
        task = permit.get("task")
    else:
        if permit.get("kind") != "DD" or permit.get("status") not in {
            "REVISION_AUTHORIZED",
            "CORRECTION_AUTHORIZED",
        }:
            return "follow-up requires an explicit unconsumed DD revision/correction authorization"
        task = (
            permit.get("correction_task")
            if permit.get("status") == "CORRECTION_AUTHORIZED"
            else permit.get("revision_task")
        )
    if not isinstance(task, dict):
        return "permit has no active task binding"
    if target is not None and permit.get("target") not in (None, target):
        return "follow-up target differs from the permit-bound agent"
    task_path = resolve_repo_path(root, task.get("ref"), "permit-bound task")
    try:
        task_text = task_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return f"permit-bound task is not UTF-8: {exc}"
    if _is_desktop_encrypted_message(message):
        # Desktop owns encryption/decryption.  Never replace this value with plaintext.
        return None
    if not isinstance(message, str):
        return "formal task message must be Desktop encrypted or canonical UTF-8 plaintext"
    if _permit_from_message(message) != permit_id:
        return "message permit token differs from task_name permit"
    if _task_hash_from_message(message) != task.get("sha256"):
        return "task hash token does not match the permit-bound task artifact"
    if _scope_from_message(message) != permit.get("symbol"):
        return "scope token must exactly match the single permitted symbol"
    if message != formal_dispatch_message(permit, task_text):
        return "tool message must exactly equal the canonical permit envelope, task body and start contract"
    return None


def evaluate_restore_hook(
    payload: dict[str, Any], *, root: Path | None = None
) -> dict[str, Any] | None:
    """Build read-only lifecycle recovery context for the active research run."""

    root = repo_root(root)
    event = str(payload.get("hook_event_name", ""))
    if event not in {"SessionStart", "PostCompact"}:
        return None
    try:
        _, state = load_active_state(root)
        return _context(
            "[研究阶段恢复] 当前唯一权威运行 "
            f"run_instance_id={state['run_instance_id']}，run_key={state['run_key']}，"
            f"input_revision={state['input_revision']}，current_phase={state['current_phase']}。"
            "只从该未完成阶段继续；旧成交、旧暂停、旧完成消息和被撤回研究不得改变阶段。"
            "本恢复Hook只读，不拦截正常工具调用。"
            "Colin最新指令仍具有最高优先级。",
            event,
        )
    except (OSError, ValueError) as exc:
        return _context(
            f"[研究阶段恢复] 无有效活动阶段：{exc}。正式scout/DD/质询派工保持fail-closed；"
            "先运行research_phase.py begin。本恢复Hook只读，不拦截正常工具调用。"
            "Colin最新指令仍优先。",
            event,
        )


def evaluate_hook(payload: dict[str, Any], *, root: Path | None = None) -> dict[str, Any] | None:
    root = repo_root(root)
    event = str(payload.get("hook_event_name", ""))
    if event in {"SessionStart", "PostCompact"}:
        return evaluate_restore_hook(payload, root=root)
    tool_name = _tool_basename(payload.get("tool_name", ""))
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    if event == "PreToolUse" and tool_name == "Bash" and payload.get("agent_id"):
        forbidden = _employee_phase_mutation(tool_input.get("command"))
        if forbidden:
            return _deny(
                f"employee agent cannot execute CIO phase action {forbidden}; "
                "acknowledge-task is the only employee phase-state mutation"
            )
    is_spawn = tool_name in {"Agent", "spawn_agent"}
    is_followup = tool_name == "followup_task"
    if event == "PostToolUse" and is_spawn:
        role = str(tool_input.get("agent_type", ""))
        try:
            state_path, state = load_active_state(root)
        except (OSError, ValueError):
            # A non-research agent may be used before a research run exists.
            # Formal research was already denied by PreToolUse.
            return None
        target = _extract_agent_target(
            payload.get("tool_response", payload.get("tool_output", payload.get("result")))
        )
        if not target:
            return None
        if role in {"analyst", "inquiry-team"}:
            permit_id = permit_id_from_task_name(tool_input.get("task_name"))
            permit = state.get("permits", {}).get(permit_id)
            if not isinstance(permit, dict) or permit.get("status") != "DISPATCH_RESERVED":
                return None
            record_dispatch(state_path, permit_id, target, root=root)
        else:
            at = now_bj()
            state.setdefault("agent_registry", {})[target] = {
                "role": role or "default",
                "permit_id": None,
                "registered_at_bj": at.isoformat(),
            }
            state["history"].append(
                _history_event(
                    state,
                    "AGENT_TARGET_REGISTERED",
                    at,
                    {"target": target, "role": role or "default"},
                )
            )
            _write_state(state_path, state, root)
        return None
    if event != "PreToolUse":
        return None
    if not is_spawn and not is_followup:
        return None
    try:
        state_path, state = load_active_state(root)
    except (OSError, ValueError) as exc:
        if is_spawn and tool_input.get("agent_type") in {
            "scout",
            "sector-scout",
            "analyst",
            "inquiry-team",
        }:
            return _deny(f"formal research blocked without a valid active phase: {exc}")
        if is_followup:
            return _deny(f"agent follow-up blocked without a valid active phase registry: {exc}")
        return None
    if is_spawn:
        role = str(tool_input.get("agent_type", ""))
        message = str(tool_input.get("message", ""))
        if role in {"scout", "sector-scout"}:
            if state["current_phase"] != "ECONOMIC_SCREEN":
                return _deny(
                    "scout supplementation is only allowed inside ECONOMIC_SCREEN; "
                    "register decision-relevant new evidence and reopen explicitly"
                )
            return None
        if role not in {"analyst", "inquiry-team"}:
            return None
        if tool_input.get("fork_turns") != "none":
            return _deny("formal DD/inquiry must use fork_turns=none")
        task_name = str(tool_input.get("task_name", ""))
        permit_id = permit_id_from_task_name(task_name)
        error = _check_permit(
            state,
            permit_id,
            role=role,
            message=message,
            task_name=task_name,
            target=None,
            for_spawn=True,
            root=root,
        )
        if error:
            return _deny(error)
        reservation_id = str(payload.get("tool_use_id") or payload.get("tool_call_id") or uuid.uuid4())
        reserve_dispatch(state_path, permit_id, tool_call_id=reservation_id, root=root)
        return None
    target = str(tool_input.get("target", ""))
    message = str(tool_input.get("message", ""))
    if target in state.get("quarantined_targets", []):
        return _deny("pre-reset agent target is quarantined and cannot be resumed")
    registration = state.get("agent_registry", {}).get(target)
    if isinstance(registration, dict) and registration.get("permit_id"):
        permit = state.get("permits", {}).get(registration["permit_id"])
        if not isinstance(permit, dict):
            return _deny("registered formal research target has no current permit")
        permit_id = registration["permit_id"]
        role = str(permit.get("role"))
        error = _check_permit(
            state,
            permit_id,
            role=role,
            message=message,
            task_name=formal_task_name(permit),
            target=target,
            for_spawn=False,
            root=root,
        )
        if error:
            return _deny(error)
        is_correction = permit.get("status") == "CORRECTION_AUTHORIZED"
        permit["status"] = "CORRECTION_DISPATCHED" if is_correction else "REVISION_DISPATCHED"
        dispatch_field = (
            "correction_dispatched_at_bj" if is_correction else "revision_dispatched_at_bj"
        )
        permit[dispatch_field] = now_bj().isoformat()
        state["history"].append(
            _history_event(
                state,
                "DD_CORRECTION_DISPATCHED" if is_correction else "DD_REVISION_DISPATCHED",
                now_bj(),
                {"permit_id": permit_id, "target": target, "symbol": permit["symbol"]},
            )
        )
        _write_state(state_path, state, root)
        return None
    if isinstance(registration, dict) and registration.get("role") in {"scout", "sector-scout"}:
        if state["current_phase"] != "ECONOMIC_SCREEN":
            return _deny("registered scout follow-up is only allowed inside ECONOMIC_SCREEN")
        return None
    if isinstance(registration, dict):
        return None
    return _deny("unregistered agent target cannot receive follow-up inside a controlled run")


def build_dispatch_spec(
    state_path: Path,
    permit_id: str,
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    """Build, but do not consume, the exact native collaboration call fields."""

    root = repo_root(root)
    state_path = resolve_repo_path(root, state_path, "phase state")
    state = load_state(state_path, root=root)
    active_path, active_state = load_active_state(root)
    if active_path != state_path or active_state.get("run_instance_id") != state.get("run_instance_id"):
        fail("dispatch spec state is not the current active research run")
    permit = state.get("permits", {}).get(permit_id)
    if not isinstance(permit, dict):
        fail("unknown or invalidated phase permit")
    linkage_error = _permit_plan_error(state, permit)
    if linkage_error:
        fail(linkage_error)
    expected_phase = "DD_RESEARCH" if permit.get("kind") == "DD" else "INQUIRY_RESEARCH"
    if state.get("current_phase") != expected_phase:
        fail(f"formal dispatch is not allowed in {state.get('current_phase')}")
    if permit.get("status") == "AUTHORIZED" and permit.get("target") is None:
        operation = "spawn_agent"
        task = permit.get("task")
        fields: dict[str, Any] = {
            "agent_type": permit["role"],
            "fork_turns": "none",
            "task_name": formal_task_name(permit),
        }
    elif permit.get("kind") == "DD" and permit.get("status") in {
        "REVISION_AUTHORIZED",
        "CORRECTION_AUTHORIZED",
    }:
        operation = "followup_task"
        task = (
            permit.get("correction_task")
            if permit.get("status") == "CORRECTION_AUTHORIZED"
            else permit.get("revision_task")
        )
        fields = {"target": permit.get("target")}
    else:
        fail("permit is already consumed, dispatched, invalidated, or closed")
    if not isinstance(task, dict):
        fail("permit has no active task binding")
    task_path = resolve_repo_path(root, task.get("ref"), "permit-bound task")
    if sha256(task_path) != task.get("sha256"):
        fail("permit-bound task hash changed")
    task_text = task_path.read_text(encoding="utf-8")
    if permit.get("symbol") not in task_text.upper():
        fail("permit-bound task does not name its single security")
    fields["message"] = formal_dispatch_message(permit, task_text)
    return {
        "status": "PASS",
        "operation": operation,
        "run_instance_id": state["run_instance_id"],
        "input_revision": state["input_revision"],
        "current_phase": state["current_phase"],
        "screening_credential_id": state["screening_credential"]["credential_id"],
        "permit_id": permit_id,
        "symbol": permit["symbol"],
        "task": task,
        "fields": fields,
    }


def phase_status(root: Path | None = None) -> dict[str, Any]:
    root = repo_root(root)
    state_path, state = load_active_state(root)
    return {
        "status": "PASS",
        "state_ref": repo_ref(root, state_path),
        "run_instance_id": state["run_instance_id"],
        "run_key": state["run_key"],
        "market_date": state["market_date"],
        "fact_cutoff_bj": state["fact_cutoff_bj"],
        "input_revision": state["input_revision"],
        "current_phase": state["current_phase"],
        "revision": state["revision"],
        "prior_work_migrated": state["prior_work_migrated"],
    }


def _print_state(state: dict[str, Any]) -> None:
    print("[RESEARCH_PHASE] PASS")
    print(json.dumps(state, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    begin = sub.add_parser("begin")
    begin.add_argument("--state", type=Path, required=True)
    begin.add_argument("--run-key", required=True)
    begin.add_argument("--market-date", required=True)
    begin.add_argument("--fact-cutoff-bj", required=True)
    begin.add_argument("--input-ref", action="append", default=[], required=True)
    begin.add_argument("--authority-ref")
    begin.add_argument("--quarantine-target", action="append", default=[])
    begin_light = sub.add_parser("begin-light")
    begin_light.add_argument("--state", type=Path, required=True)
    begin_light.add_argument("--run-key", required=True)
    begin_light.add_argument("--market-date", required=True)
    begin_light.add_argument("--fact-cutoff-bj", required=True)
    begin_light.add_argument("--input-ref", action="append", default=[], required=True)
    begin_light.add_argument("--terminated-predecessor", type=Path)
    terminate = sub.add_parser("terminate-structural")
    terminate.add_argument("--state", type=Path, required=True)
    terminate.add_argument("--reason", required=True)
    terminate.add_argument("--operator", required=True)
    terminate.add_argument("--successor-state", type=Path, required=True)
    terminate.add_argument("--successor-run-key", required=True)
    terminate.add_argument("--successor-market-date", required=True)
    terminate.add_argument("--successor-fact-cutoff-bj", required=True)
    terminate.add_argument(
        "--successor-input-ref", action="append", default=[], required=True
    )
    activate_successor = sub.add_parser("activate-successor")
    activate_successor.add_argument("--state", type=Path, required=True)
    activate_successor.add_argument("--terminated-predecessor", type=Path, required=True)
    status = sub.add_parser("status")
    status.add_argument("--state", type=Path)
    screen = sub.add_parser("accept-screen")
    screen.add_argument("--state", type=Path, required=True)
    screen.add_argument("--checkpoint", type=Path, required=True)
    dd = sub.add_parser("authorize-dd")
    dd.add_argument("--state", type=Path, required=True)
    dd.add_argument("--plan", type=Path, required=True)
    dispatch = sub.add_parser("record-dispatch")
    dispatch.add_argument("--state", type=Path, required=True)
    dispatch.add_argument("--permit", required=True)
    dispatch.add_argument("--target", required=True)
    prompt = sub.add_parser("dispatch-prompt")
    prompt.add_argument("--state", type=Path, required=True)
    prompt.add_argument("--permit", required=True)
    dispatch_spec = sub.add_parser("dispatch-spec")
    dispatch_spec.add_argument("--state", type=Path, required=True)
    dispatch_spec.add_argument("--permit", required=True)
    acknowledge = sub.add_parser("acknowledge-task")
    acknowledge.add_argument("--state", type=Path)
    acknowledge.add_argument("--permit", required=True)
    acknowledge.add_argument("--task-name", required=True)
    resign = sub.add_parser("resign-failed-dispatch")
    resign.add_argument("--state", type=Path, required=True)
    resign.add_argument("--permit", required=True)
    resign.add_argument("--target", required=True)
    resign.add_argument("--outcome", choices=("ERRORED", "INTERRUPTED"), required=True)
    resign.add_argument("--reason", required=True)
    resign.add_argument("--evidence", type=Path, required=True)
    withdraw = sub.add_parser("withdraw-reuse")
    withdraw.add_argument("--state", type=Path, required=True)
    withdraw.add_argument("--symbol", required=True)
    withdraw.add_argument("--reason", required=True)
    withdraw.add_argument("--evidence", type=Path, required=True)
    revision = sub.add_parser("authorize-revision")
    revision.add_argument("--state", type=Path, required=True)
    revision.add_argument("--permit", required=True)
    revision.add_argument("--task", type=Path, required=True)
    revision.add_argument("--reason", required=True)
    correction = sub.add_parser("return-for-correction")
    correction.add_argument("--state", type=Path, required=True)
    correction.add_argument("--permit", required=True)
    correction.add_argument("--target", required=True)
    correction.add_argument("--task", type=Path, required=True)
    correction.add_argument("--rejected-artifact", type=Path, required=True)
    correction.add_argument("--reason", required=True)
    migrate_rejected = sub.add_parser("migrate-rejected-draft")
    migrate_rejected.add_argument("--state", type=Path, required=True)
    migrate_rejected.add_argument("--permit", action="append", required=True)
    migrate_rejected.add_argument("--target", action="append", required=True)
    migrate_rejected.add_argument("--evidence", type=Path, action="append", required=True)
    migrate_rejected.add_argument("--reason", required=True)
    revoke_result = sub.add_parser("revoke-unreviewed-result")
    revoke_result.add_argument("--state", type=Path, required=True)
    revoke_result.add_argument("--permit", required=True)
    revoke_result.add_argument("--target", required=True)
    revoke_result.add_argument("--task", type=Path, required=True)
    revoke_result.add_argument("--result-sha256", required=True)
    revoke_result.add_argument("--reason", required=True)
    rearm_correction = sub.add_parser("rearm-correction")
    rearm_correction.add_argument("--state", type=Path, required=True)
    rearm_correction.add_argument("--permit", required=True)
    rearm_correction.add_argument("--target", required=True)
    rearm_correction.add_argument("--reason", required=True)
    result = sub.add_parser("accept-result")
    result.add_argument("--state", type=Path, required=True)
    result.add_argument("--permit", required=True)
    result.add_argument("--artifact", type=Path, required=True)
    result.add_argument("--revision-reason")
    close_dd = sub.add_parser("close-dd")
    close_dd.add_argument("--state", type=Path, required=True)
    close_dd.add_argument("--inquiry-plan", type=Path, required=True)
    close_inq = sub.add_parser("close-inquiry")
    close_inq.add_argument("--state", type=Path, required=True)
    light_dd = sub.add_parser("complete-light-dd")
    light_dd.add_argument("--state", type=Path, required=True)
    light_dd.add_argument("--round", type=Path, required=True)
    light_inquiry = sub.add_parser("complete-light-inquiry")
    light_inquiry.add_argument("--state", type=Path, required=True)
    light_inquiry.add_argument("--round", type=Path, required=True)
    capital = sub.add_parser("accept-capital")
    capital.add_argument("--state", type=Path, required=True)
    capital.add_argument("--funnel", type=Path, required=True)
    capital.add_argument("--competition", type=Path, required=True)
    light_capital = sub.add_parser("accept-light-capital")
    light_capital.add_argument("--state", type=Path, required=True)
    light_capital.add_argument("--funnel", type=Path, required=True)
    light_capital.add_argument("--competition", type=Path, required=True)
    evidence = sub.add_parser("record-evidence")
    evidence.add_argument("--state", type=Path, required=True)
    evidence.add_argument("--artifact", type=Path, required=True)
    evidence.add_argument("--published-at-bj", required=True)
    evidence.add_argument(
        "--impact",
        choices=("LOCAL_NO_SCOPE_CHANGE", "RESCREEN_SCOPE_OR_PRIORITY"),
        required=True,
    )
    evidence.add_argument("--reason", required=True)
    evidence.add_argument("--affected-symbol", action="append", default=[], required=True)
    reopen = sub.add_parser("reopen-input")
    reopen.add_argument("--state", type=Path, required=True)
    reopen.add_argument("--input-ref", action="append", default=[], required=True)
    reopen.add_argument("--reason", required=True)
    reopen.add_argument("--affected-symbol", action="append", default=[], required=True)
    repair_contract = sub.add_parser("repair-reopen-contract")
    repair_contract.add_argument("--state", type=Path, required=True)
    repair_contract.add_argument("--reason", required=True)
    repair_contract.add_argument("--operator", required=True)
    args = parser.parse_args(argv)
    root = repo_root(args.root)
    try:
        if args.command == "begin":
            payload = begin_run(
                args.state,
                run_key=args.run_key,
                market_date=args.market_date,
                fact_cutoff_bj=args.fact_cutoff_bj,
                input_refs=args.input_ref,
                authority_ref=args.authority_ref,
                quarantine_targets=args.quarantine_target,
                root=root,
            )
        elif args.command == "begin-light":
            payload = begin_light_run(
                args.state,
                run_key=args.run_key,
                market_date=args.market_date,
                fact_cutoff_bj=args.fact_cutoff_bj,
                input_refs=args.input_ref,
                root=root,
                terminated_predecessor=args.terminated_predecessor,
            )
        elif args.command == "terminate-structural":
            payload = terminate_structural_run(
                args.state,
                reason=args.reason,
                operator=args.operator,
                successor_state_path=args.successor_state,
                successor_run_key=args.successor_run_key,
                successor_market_date=args.successor_market_date,
                successor_fact_cutoff_bj=args.successor_fact_cutoff_bj,
                successor_input_refs=args.successor_input_ref,
                root=root,
            )
        elif args.command == "activate-successor":
            payload = activate_bound_successor(
                args.state,
                args.terminated_predecessor,
                root=root,
            )
        elif args.command == "status":
            payload = (
                load_state(args.state, root=root) if args.state is not None else phase_status(root)
            )
        elif args.command == "accept-screen":
            payload = accept_screen(args.state, args.checkpoint, root=root)
        elif args.command == "authorize-dd":
            payload = authorize_dd_plan(args.state, args.plan, root=root)
        elif args.command == "record-dispatch":
            payload = record_dispatch(args.state, args.permit, args.target, root=root)
        elif args.command == "dispatch-prompt":
            spec = build_dispatch_spec(args.state, args.permit, root=root)
            print(spec["fields"]["message"], end="")
            return 0
        elif args.command == "dispatch-spec":
            print(
                json.dumps(build_dispatch_spec(args.state, args.permit, root=root), ensure_ascii=False, indent=2)
            )
            return 0
        elif args.command == "acknowledge-task":
            state_path = args.state
            if state_path is None:
                state_path, _ = load_active_state(root)
            payload = acknowledge_task(
                state_path,
                args.permit,
                args.task_name,
                root=root,
            )
        elif args.command == "resign-failed-dispatch":
            payload = resign_failed_dispatch(
                args.state,
                args.permit,
                args.target,
                outcome=args.outcome,
                reason=args.reason,
                evidence_path=args.evidence,
                root=root,
            )
        elif args.command == "withdraw-reuse":
            payload = withdraw_reuse(
                args.state,
                args.symbol,
                reason=args.reason,
                evidence_path=args.evidence,
                root=root,
            )
        elif args.command == "authorize-revision":
            payload = authorize_dd_revision(
                args.state,
                args.permit,
                args.task,
                reason=args.reason,
                root=root,
            )
        elif args.command == "return-for-correction":
            payload = return_dd_for_correction(
                args.state,
                args.permit,
                args.target,
                args.task,
                args.rejected_artifact,
                reason=args.reason,
                root=root,
            )
        elif args.command == "migrate-rejected-draft":
            if not (len(args.permit) == len(args.target) == len(args.evidence)):
                fail("migrate-rejected-draft requires equal permit/target/evidence counts")
            payload = migrate_legacy_rejected_draft_bindings(
                args.state,
                list(zip(args.permit, args.target, args.evidence)),
                reason=args.reason,
                root=root,
            )
        elif args.command == "revoke-unreviewed-result":
            payload = revoke_unreviewed_result_for_correction(
                args.state,
                args.permit,
                args.target,
                args.task,
                result_sha256=args.result_sha256,
                reason=args.reason,
                root=root,
            )
        elif args.command == "rearm-correction":
            payload = rearm_undelivered_correction(
                args.state,
                args.permit,
                args.target,
                reason=args.reason,
                root=root,
            )
        elif args.command == "accept-result":
            payload = accept_agent_result(
                args.state,
                args.permit,
                args.artifact,
                revision_reason=args.revision_reason,
                root=root,
            )
        elif args.command == "close-dd":
            payload = close_dd_and_authorize_inquiry(
                args.state, args.inquiry_plan, root=root
            )
        elif args.command == "close-inquiry":
            payload = close_inquiry(args.state, root=root)
        elif args.command == "complete-light-dd":
            payload = complete_light_dd(args.state, args.round, root=root)
        elif args.command == "complete-light-inquiry":
            payload = complete_light_inquiry(args.state, args.round, root=root)
        elif args.command == "accept-capital":
            payload = accept_capital(
                args.state, args.funnel, args.competition, root=root
            )
        elif args.command == "accept-light-capital":
            payload = accept_light_capital(
                args.state, args.funnel, args.competition, root=root
            )
        elif args.command == "record-evidence":
            payload = record_late_evidence(
                args.state,
                args.artifact,
                published_at_bj=args.published_at_bj,
                impact=args.impact,
                reason=args.reason,
                affected_symbols=args.affected_symbol,
                root=root,
            )
        elif args.command == "reopen-input":
            payload = reopen_inputs(
                args.state,
                args.input_ref,
                reason=args.reason,
                affected_symbols=args.affected_symbol,
                root=root,
            )
        else:
            payload = repair_reopen_input_contract(
                args.state,
                reason=args.reason,
                operator=args.operator,
                root=root,
            )
        _print_state(payload)
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[RESEARCH_PHASE] BLOCKED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
