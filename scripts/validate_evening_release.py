#!/usr/bin/env python3
"""Issue and verify fail-closed evening research/publication receipts.

The research-substance receipt is created before order-level risk_gate and is
safe for risk_gate to consume.  The final-publication receipt is created only
after every declared order has a matching APPROVED audit row.  Neither receipt
submits an order or claims that machine validation proves investment quality.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Iterable

from validate_research_closure import validate as validate_closure
from research_phase import verify_release_ready
from inbox_terminal import build_terminal_gate, validate_recorded_gate


RESEARCH_RECEIPT_SCHEMA = "evening-research-substance-receipt-v1"
LEGACY_FINAL_RECEIPT_SCHEMA = "evening-final-publication-receipt-v1"
FINAL_RECEIPT_SCHEMA = "evening-final-publication-receipt-v2"
BJ = timezone(timedelta(hours=8))

# Publication receipts are historical evidence.  They bind immutable research
# artifacts, not live account/execution state or validator source files that
# legitimately change after publication.  The dated state prefixes below are
# append-only research outputs by contract; mutable aliases such as
# state/account.json, state/positions.json, and */latest.json are excluded.
IMMUTABLE_RESEARCH_REF_PREFIXES = (
    "research/notes/",
    "research/artifacts/",
    "journal/decisions/",
    "state/research_closure/",
    "state/research_phase/",
    "state/cio_capital_competition/",
    "state/market_state/",
    "state/holdings_daily_review/",
    "state/worker_logs/",
    "state/etf_market_snapshots/",
)
FINAL_PUBLICATION_REF_PREFIXES = (
    "state/research_publications/",
    "research/orders/",
    "journal/orders/",
)


def fail(message: str) -> None:
    raise ValueError(message)


def _repo_root(root: Path | None = None) -> Path:
    return (root or Path(__file__).resolve().parent.parent).resolve()


def _resolve_repo_path(root: Path, value: Any, context: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        fail(f"{context} must be a non-empty repository-relative path")
    path = Path(value.strip())
    if path.is_absolute():
        path = path.resolve()
    else:
        path = (root / path).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        fail(f"{context} escapes repository root: {value}")
    if not path.is_file():
        fail(f"{context} does not exist: {value}")
    return path


def _repo_ref(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root).as_posix()


def _read_json(path: Path, context: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        fail(f"{context} is not valid UTF-8 JSON: {exc}")
    if not isinstance(value, dict):
        fail(f"{context} root must be an object")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _looks_like_artifact_key(key: str) -> bool:
    key = key.casefold()
    return (
        key == "artifact"
        or key.endswith("_artifact")
        or key.endswith("_ref")
        or key.endswith("_artifacts")
        or key.endswith("_refs")
    )


def _collect_declared_paths(value: Any, root: Path) -> set[Path]:
    """Collect existing repository artifacts recursively from structured refs."""

    found: set[Path] = set()

    def visit(node: Any, parent_key: str = "") -> None:
        if isinstance(node, dict):
            for key, item in node.items():
                if _looks_like_artifact_key(str(key)):
                    if isinstance(item, str):
                        try:
                            found.add(_resolve_repo_path(root, item, str(key)))
                        except ValueError:
                            # URL/source labels and optional historical refs are
                            # not dependencies unless they resolve in-repo.  The
                            # domain validators remain responsible for required
                            # artifact existence.
                            pass
                    elif isinstance(item, list):
                        for entry in item:
                            if isinstance(entry, str):
                                try:
                                    found.add(_resolve_repo_path(root, entry, str(key)))
                                except ValueError:
                                    pass
                visit(item, str(key))
        elif isinstance(node, list):
            for item in node:
                visit(item, parent_key)

    visit(value)
    return found


def _manifest(root: Path, paths: Iterable[Path]) -> list[dict[str, str]]:
    unique = sorted({path.resolve() for path in paths}, key=lambda path: _repo_ref(root, path))
    return [
        {"ref": _repo_ref(root, path), "sha256": _sha256(path)}
        for path in unique
    ]


def _is_immutable_research_ref(ref: Any) -> bool:
    if not isinstance(ref, str):
        return False
    normalized = ref.strip().replace("\\", "/")
    return any(normalized.startswith(prefix) for prefix in IMMUTABLE_RESEARCH_REF_PREFIXES)


def _immutable_research_paths(root: Path, paths: Iterable[Path]) -> set[Path]:
    return {
        path.resolve()
        for path in paths
        if _is_immutable_research_ref(_repo_ref(root, path))
    }


def _manifest_view(value: Any, *, final: bool = False) -> Any:
    """Normalize legacy manifests to the immutable publication boundary.

    Older receipts may contain account, positions, mutable ``latest`` aliases,
    or validator source hashes.  Ignoring only those non-research dependencies
    preserves historical verification while every immutable research body and
    exact final order remains byte-bound.
    """

    if not isinstance(value, list):
        return value
    prefixes = IMMUTABLE_RESEARCH_REF_PREFIXES + (
        FINAL_PUBLICATION_REF_PREFIXES if final else ()
    )
    filtered = [
        item
        for item in value
        if isinstance(item, dict)
        and isinstance(item.get("ref"), str)
        and item["ref"].strip().replace("\\", "/").startswith(prefixes)
    ]
    return sorted(filtered, key=lambda item: str(item.get("ref", "")))


def canonical_order_sha256(order: dict[str, Any]) -> str:
    """Hash the complete parsed ticket payload, independent of JSON formatting."""

    try:
        payload = json.dumps(
            order,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        fail(f"order payload is not canonical finite JSON: {exc}")
    return hashlib.sha256(payload).hexdigest()


def _require_non_negative_int(mapping: dict[str, Any], key: str, context: str) -> int:
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        fail(f"{context}.{key} must be a non-negative integer")
    return value


def build_research_receipt(
    closure_path: Path,
    *,
    root: Path | None = None,
    validated_at_bj: datetime | None = None,
) -> dict[str, Any]:
    root = _repo_root(root)
    closure_path = closure_path.resolve()
    try:
        closure_path.relative_to(root)
    except ValueError:
        fail("closure must stay inside repository root")
    closure = _read_json(closure_path, "closure")
    report = validate_closure(closure_path, repo_root=root)

    phase_state_path = _resolve_repo_path(
        root, closure.get("phase_state_ref"), "closure.phase_state_ref"
    )
    phase_report = verify_release_ready(phase_state_path, closure=closure, root=root)

    run_key = closure.get("run_key")
    if not isinstance(run_key, str) or not run_key.strip():
        fail("closure.run_key must be a non-empty string")
    market_date = report.get("market_date") or closure.get("market_date") or closure.get("date")
    if not isinstance(market_date, str) or not market_date.strip():
        fail("closure market_date is missing")
    funnel_path = _resolve_repo_path(root, closure.get("funnel_ref"), "closure.funnel_ref")
    final_decision_path = _resolve_repo_path(
        root, closure.get("final_decision_ref"), "closure.final_decision_ref"
    )
    capital_gate = closure.get("capital_competition_gate")
    if not isinstance(capital_gate, dict):
        fail("closure.capital_competition_gate must be an object")
    capital_path = _resolve_repo_path(
        root, capital_gate.get("artifact"), "closure.capital_competition_gate.artifact"
    )
    execution = closure.get("execution")
    if not isinstance(execution, dict):
        fail("closure.execution must be an object")
    new_orders = _require_non_negative_int(execution, "new_orders", "closure.execution")
    new_authorizations = _require_non_negative_int(
        execution, "new_authorizations", "closure.execution"
    )

    funnel = _read_json(funnel_path, "research funnel")
    capital = _read_json(capital_path, "capital competition")
    dependencies = {
        closure_path,
        funnel_path,
        final_decision_path,
        capital_path,
        phase_state_path,
    }
    declared_dependencies = set()
    declared_dependencies.update(_collect_declared_paths(closure, root))
    declared_dependencies.update(_collect_declared_paths(funnel, root))
    declared_dependencies.update(_collect_declared_paths(capital, root))
    dependencies.update(_immutable_research_paths(root, declared_dependencies))
    now = validated_at_bj or datetime.now(BJ)
    if now.tzinfo is None or now.utcoffset() != timedelta(hours=8):
        fail("validated_at_bj must use Beijing UTC+08:00")

    return {
        "schema_version": RESEARCH_RECEIPT_SCHEMA,
        "receipt_kind": "RESEARCH_SUBSTANCE",
        "status": "PASS",
        "run_key": run_key.strip(),
        "market_date": market_date.strip(),
        "phase_state_ref": phase_report["state_ref"],
        "phase_state_sha256": phase_report["state_sha256"],
        "phase_state_digest": phase_report["state_digest"],
        "phase_run_instance_id": phase_report["run_instance_id"],
        "phase_input_revision": phase_report["input_revision"],
        "validated_at_bj": now.isoformat(),
        "closure_ref": _repo_ref(root, closure_path),
        "funnel_ref": _repo_ref(root, funnel_path),
        "capital_competition_ref": _repo_ref(root, capital_path),
        "final_decision_ref": _repo_ref(root, final_decision_path),
        "declared_new_orders": new_orders,
        "declared_new_authorizations": new_authorizations,
        "validation": {
            "closure": "PASS",
            "funnel": report.get("research_funnel_gate", {}).get("status"),
            "capital_competition": report.get("capital_competition_gate", {}).get("status"),
            "research_phase": phase_report["status"],
        },
        "dependency_manifest": _manifest(root, dependencies),
        "claim_boundary": (
            "仅证明所列当前文件通过结构化研究、closure和资本竞争门禁；"
            "不证明投资判断正确，不构成订单APPROVED或提交授权。"
        ),
    }


def _compare_research_receipt(
    receipt: dict[str, Any],
    current: dict[str, Any],
    *,
    expected_market_date: str | None,
    expected_run_key: str | None,
) -> None:
    for field in (
        "schema_version",
        "receipt_kind",
        "status",
        "run_key",
        "market_date",
        "phase_state_ref",
        "phase_state_sha256",
        "phase_state_digest",
        "phase_run_instance_id",
        "phase_input_revision",
        "closure_ref",
        "funnel_ref",
        "capital_competition_ref",
        "final_decision_ref",
        "declared_new_orders",
        "declared_new_authorizations",
        "validation",
    ):
        if receipt.get(field) != current.get(field):
            fail(f"research receipt is stale or tampered: field {field} changed")
    if _manifest_view(receipt.get("dependency_manifest")) != _manifest_view(
        current.get("dependency_manifest")
    ):
        fail("research receipt is stale or tampered: field dependency_manifest changed")
    if expected_market_date is not None and receipt.get("market_date") != expected_market_date:
        fail(
            "research receipt market_date mismatch: "
            f"expected={expected_market_date!r} actual={receipt.get('market_date')!r}"
        )
    if expected_run_key is not None and receipt.get("run_key") != expected_run_key:
        fail(
            "research receipt run_key mismatch: "
            f"expected={expected_run_key!r} actual={receipt.get('run_key')!r}"
        )


def verify_research_receipt(
    receipt_path: Path,
    *,
    root: Path | None = None,
    expected_market_date: str | None = None,
    expected_run_key: str | None = None,
) -> dict[str, Any]:
    root = _repo_root(root)
    receipt_path = receipt_path.resolve()
    try:
        receipt_path.relative_to(root)
    except ValueError:
        fail("research receipt must stay inside repository root")
    receipt = _read_json(receipt_path, "research receipt")
    if receipt.get("schema_version") != RESEARCH_RECEIPT_SCHEMA:
        fail(f"research receipt schema must be {RESEARCH_RECEIPT_SCHEMA}")
    closure_path = _resolve_repo_path(root, receipt.get("closure_ref"), "receipt.closure_ref")
    current = build_research_receipt(
        closure_path,
        root=root,
        validated_at_bj=datetime.now(BJ),
    )
    _compare_research_receipt(
        receipt,
        current,
        expected_market_date=expected_market_date,
        expected_run_key=expected_run_key,
    )
    return {
        "status": "PASS",
        "schema_version": RESEARCH_RECEIPT_SCHEMA,
        "market_date": receipt["market_date"],
        "run_key": receipt["run_key"],
        "receipt_ref": _repo_ref(root, receipt_path),
        "declared_new_orders": receipt["declared_new_orders"],
        "declared_new_authorizations": receipt["declared_new_authorizations"],
    }


def _decimal_equal(left: Any, right: Any) -> bool:
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except (InvalidOperation, ValueError, TypeError):
        return False


def _parse_bj_timestamp(value: Any, context: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        fail(f"{context} is missing")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        # Historical audit rows use ``YYYY-mm-dd HH:MM`` and are interpreted as BJ.
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJ)
        except ValueError:
            fail(f"{context} is not a valid timestamp: {value!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BJ)
    return parsed.astimezone(BJ)


def _approved_audit_binding(
    order: dict[str, Any],
    audit_path: Path,
    *,
    research_receipt: dict[str, Any] | None = None,
    research_receipt_ref: str | None = None,
    research_receipt_sha256: str | None = None,
    publication_at_bj: datetime | None = None,
) -> dict[str, str]:
    if not audit_path.is_file():
        fail(f"risk gate audit log does not exist: {audit_path}")
    with audit_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    metadata = order.get("metadata")
    if not isinstance(metadata, dict):
        fail("order metadata must bind the current research receipt")
    expected_ref = research_receipt_ref or metadata.get("research_release_ref")
    expected_market_date = (
        research_receipt.get("market_date") if research_receipt else metadata.get("research_market_date")
    )
    expected_run_key = (
        research_receipt.get("run_key") if research_receipt else metadata.get("research_run_key")
    )
    expected_order_hash = canonical_order_sha256(order)
    expected_receipt_hash = research_receipt_sha256
    receipt_at = (
        _parse_bj_timestamp(research_receipt.get("validated_at_bj"), "research receipt validated_at_bj")
        if research_receipt is not None
        else None
    )
    publication_at = publication_at_bj or datetime.now(BJ)
    if publication_at.tzinfo is None:
        fail("publication_at_bj must be timezone-aware")

    matches: list[dict[str, str]] = []
    for row in rows:
        if row.get("verdict") != "APPROVED" or row.get("exit_code") != "0":
            continue
        if row.get("failed_checks") not in (None, ""):
            continue
        if row.get("venue") != str(order.get("venue", "")):
            continue
        if row.get("symbol") != str(order.get("symbol", "")):
            continue
        if row.get("side") != str(order.get("side", "")).upper():
            continue
        if not _decimal_equal(row.get("shares"), order.get("shares")):
            continue
        if not _decimal_equal(row.get("fill"), order.get("estimated_fill_price")):
            continue
        if not _decimal_equal(row.get("stop") or 0, order.get("stop_price") or 0):
            continue
        if row.get("thesis_ref") != str(order.get("thesis_ref", "")):
            continue
        if row.get("tag", "") != str(order.get("tag", "")):
            continue
        # Legacy rows intentionally remain readable history, but they cannot
        # authorize a new final publication because these exact bindings are
        # absent or stale.
        if row.get("order_sha256") != expected_order_hash:
            continue
        if row.get("research_receipt_ref") != str(expected_ref or ""):
            continue
        if row.get("research_market_date") != str(expected_market_date or ""):
            continue
        if row.get("research_run_key") != str(expected_run_key or ""):
            continue
        if expected_receipt_hash is not None and row.get("research_receipt_sha256") != expected_receipt_hash:
            continue
        try:
            approved_at = _parse_bj_timestamp(
                row.get("approval_time_bj_iso"),
                "risk-gate approval timestamp",
            )
        except ValueError:
            continue
        if receipt_at is not None and approved_at < receipt_at:
            continue
        if approved_at > publication_at.astimezone(BJ):
            continue
        matches.append(row)
    if not matches:
        fail(
            f"order {order.get('symbol')} has no exact matching APPROVED risk-gate audit row"
        )
    row = matches[-1]
    return {
        key: str(row.get(key, ""))
        for key in (
            "timestamp_utc",
            "timestamp_bj",
            "verdict",
            "exit_code",
            "venue",
            "symbol",
            "side",
            "shares",
            "fill",
            "stop",
            "failed_checks",
            "thesis_ref",
            "tag",
            "approval_time_bj_iso",
            "order_sha256",
            "research_receipt_ref",
            "research_receipt_sha256",
            "research_market_date",
            "research_run_key",
        )
    }


def build_final_publication_receipt(
    research_receipt_path: Path,
    order_paths: list[Path],
    *,
    audit_path: Path,
    root: Path | None = None,
    validated_at_bj: datetime | None = None,
    inbox_path: Path | None = None,
    _recorded_inbox_gate: dict[str, Any] | None = None,
    _schema_version: str = FINAL_RECEIPT_SCHEMA,
) -> dict[str, Any]:
    root = _repo_root(root)
    research_report = verify_research_receipt(research_receipt_path, root=root)
    research_receipt = _read_json(research_receipt_path, "research receipt")
    declared_orders = research_receipt["declared_new_orders"]
    declared_authorizations = research_receipt["declared_new_authorizations"]
    if len(order_paths) != declared_orders:
        fail(
            "final publication order count mismatch: "
            f"closure={declared_orders} provided={len(order_paths)}"
        )
    if declared_authorizations != declared_orders:
        fail(
            "final publication requires one declared authorization per new order; "
            f"orders={declared_orders} authorizations={declared_authorizations}"
        )

    now = validated_at_bj or datetime.now(BJ)
    if now.tzinfo is None:
        fail("validated_at_bj must be timezone-aware")
    if _schema_version == FINAL_RECEIPT_SCHEMA:
        if _recorded_inbox_gate is None:
            inbox_gate = build_terminal_gate(
                (inbox_path or (root / "state/INBOX.md")).resolve(),
                root=root,
                evaluated_at_bj=now.astimezone(BJ),
            )
        else:
            inbox_gate = validate_recorded_gate(_recorded_inbox_gate)
    elif _schema_version == LEGACY_FINAL_RECEIPT_SCHEMA:
        inbox_gate = None
    else:
        fail(f"unsupported final receipt schema: {_schema_version}")
    order_bindings: list[dict[str, Any]] = []
    dependency_paths = {
        _resolve_repo_path(root, item["ref"], "research dependency")
        for item in _manifest_view(research_receipt["dependency_manifest"])
    }
    dependency_paths.add(research_receipt_path.resolve())
    for index, order_path in enumerate(order_paths):
        order_path = order_path.resolve()
        try:
            order_path.relative_to(root)
        except ValueError:
            fail(f"order[{index}] must stay inside repository root")
        order = _read_json(order_path, f"order[{index}]")
        metadata = order.get("metadata")
        if not isinstance(metadata, dict):
            fail(f"order[{index}].metadata must be an object")
        if metadata.get("emergency_derisk") is True:
            fail(
                f"order[{index}] is a local emergency derisk action and cannot "
                "be published as COMPLETE_EVENING_DECISION"
            )
        expected_ref = _repo_ref(root, research_receipt_path)
        if metadata.get("research_release_ref") != expected_ref:
            fail(f"order[{index}] is not bound to this research receipt")
        if metadata.get("research_market_date") != research_report["market_date"]:
            fail(f"order[{index}] research_market_date mismatch")
        if metadata.get("research_run_key") != research_report["run_key"]:
            fail(f"order[{index}] research_run_key mismatch")
        audit_binding = _approved_audit_binding(
            order,
            audit_path,
            research_receipt=research_receipt,
            research_receipt_ref=expected_ref,
            research_receipt_sha256=_sha256(research_receipt_path),
            publication_at_bj=now,
        )
        dependency_paths.add(order_path)
        order_bindings.append(
            {
                "order_ref": _repo_ref(root, order_path),
                "order_sha256": _sha256(order_path),
                "risk_gate_audit": audit_binding,
            }
        )
    payload = {
        "schema_version": _schema_version,
        "receipt_kind": "FINAL_PUBLICATION",
        "status": "PASS",
        "run_key": research_report["run_key"],
        "market_date": research_report["market_date"],
        "validated_at_bj": now.isoformat(),
        "research_receipt_ref": _repo_ref(root, research_receipt_path),
        "order_count": len(order_bindings),
        "order_bindings": order_bindings,
        "dependency_manifest": _manifest(root, dependency_paths),
        "publication_scope": "COMPLETE_EVENING_DECISION",
        "claim_boundary": (
            "证明当前研究凭据、声明订单和匹配APPROVED审计一致；"
            "Phase 1仍需独立ARMED/MATCHED，凭据本身不提交订单。"
        ),
    }
    if inbox_gate is not None:
        payload["inbox_terminal_gate"] = inbox_gate
        payload["claim_boundary"] = (
            "证明当前研究凭据、发布时INBOX终态、声明订单和匹配APPROVED审计一致；"
            "Phase 1仍需独立ARMED/MATCHED，凭据本身不提交订单，"
            "INBOX业务分类仍由CIO负责。"
        )
    return payload


def verify_final_publication_receipt(
    receipt_path: Path,
    *,
    audit_path: Path,
    root: Path | None = None,
) -> dict[str, Any]:
    root = _repo_root(root)
    receipt = _read_json(receipt_path, "final publication receipt")
    schema_version = receipt.get("schema_version")
    if schema_version not in {FINAL_RECEIPT_SCHEMA, LEGACY_FINAL_RECEIPT_SCHEMA}:
        fail(
            "final publication receipt schema must be "
            f"{FINAL_RECEIPT_SCHEMA} or {LEGACY_FINAL_RECEIPT_SCHEMA}"
        )
    research_path = _resolve_repo_path(
        root, receipt.get("research_receipt_ref"), "final receipt research_receipt_ref"
    )
    order_bindings = receipt.get("order_bindings")
    if not isinstance(order_bindings, list):
        fail("final receipt.order_bindings must be an array")
    order_paths = [
        _resolve_repo_path(root, item.get("order_ref"), f"order_bindings[{index}]")
        for index, item in enumerate(order_bindings)
        if isinstance(item, dict)
    ]
    if len(order_paths) != len(order_bindings):
        fail("final receipt.order_bindings entries must be objects")
    current = build_final_publication_receipt(
        research_path,
        order_paths,
        audit_path=audit_path,
        root=root,
        validated_at_bj=datetime.now(BJ),
        _recorded_inbox_gate=(
            validate_recorded_gate(receipt.get("inbox_terminal_gate"))
            if schema_version == FINAL_RECEIPT_SCHEMA else None
        ),
        _schema_version=schema_version,
    )
    for field in (
        "schema_version",
        "receipt_kind",
        "status",
        "run_key",
        "market_date",
        "research_receipt_ref",
        "order_count",
        "order_bindings",
        "publication_scope",
    ):
        if receipt.get(field) != current.get(field):
            fail(f"final publication receipt is stale or tampered: field {field} changed")
    if _manifest_view(receipt.get("dependency_manifest"), final=True) != _manifest_view(
        current.get("dependency_manifest"), final=True
    ):
        fail("final publication receipt is stale or tampered: field dependency_manifest changed")
    if schema_version == FINAL_RECEIPT_SCHEMA:
        if receipt.get("inbox_terminal_gate") != current.get("inbox_terminal_gate"):
            fail("final publication receipt is stale or tampered: field inbox_terminal_gate changed")
    return {
        "status": "PASS",
        "schema_version": schema_version,
        "market_date": receipt["market_date"],
        "run_key": receipt["run_key"],
        "order_count": receipt["order_count"],
        "receipt_ref": _repo_ref(root, receipt_path.resolve()),
    }


def write_receipt(path: Path, payload: dict[str, Any], *, root: Path | None = None) -> None:
    root = _repo_root(root)
    path = path.resolve()
    try:
        path.relative_to(root)
    except ValueError:
        fail("receipt output must stay inside repository root")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    _read_json(temp, "written receipt verification")
    temp.replace(path)
    reread = _read_json(path, "written receipt read-back")
    if reread != payload:
        fail("receipt read-back differs from the validated payload")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--closure", type=Path)
    action.add_argument("--verify-receipt", type=Path)
    action.add_argument("--finalize-publication", type=Path, metavar="RESEARCH_RECEIPT")
    parser.add_argument("--order", type=Path, action="append", default=[])
    parser.add_argument("--audit-log", type=Path)
    parser.add_argument("--inbox", type=Path)
    parser.add_argument("--write-receipt", type=Path)
    parser.add_argument("--root", type=Path)
    args = parser.parse_args(argv)
    root = _repo_root(args.root)
    audit_path = (args.audit_log or (root / "ledger/risk_gate_audit.csv")).resolve()
    try:
        if args.verify_receipt is not None and args.write_receipt is not None:
            fail("--write-receipt cannot be combined with --verify-receipt")
        if args.closure is not None:
            payload = build_research_receipt(args.closure.resolve(), root=root)
            label = "RESEARCH_SUBSTANCE"
        elif args.finalize_publication is not None:
            payload = build_final_publication_receipt(
                args.finalize_publication.resolve(),
                [path.resolve() for path in args.order],
                audit_path=audit_path,
                root=root,
                inbox_path=(args.inbox.resolve() if args.inbox is not None else None),
            )
            label = "FINAL_PUBLICATION"
        else:
            receipt = _read_json(args.verify_receipt.resolve(), "receipt")
            if receipt.get("schema_version") == RESEARCH_RECEIPT_SCHEMA:
                payload = verify_research_receipt(args.verify_receipt.resolve(), root=root)
                label = "RESEARCH_SUBSTANCE"
            elif receipt.get("schema_version") in {
                FINAL_RECEIPT_SCHEMA,
                LEGACY_FINAL_RECEIPT_SCHEMA,
            }:
                payload = verify_final_publication_receipt(
                    args.verify_receipt.resolve(), audit_path=audit_path, root=root
                )
                label = "FINAL_PUBLICATION"
            else:
                fail("unsupported receipt schema")
        if args.write_receipt is not None:
            write_receipt(args.write_receipt, payload, root=root)
        print(f"[EVENING_RELEASE_GATE] PASS {label}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[EVENING_RELEASE_GATE] BLOCKED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
