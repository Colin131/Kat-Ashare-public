"""Receive, validate, archive and sync the full-QMT built-in read-only feed."""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import math
import os
import traceback
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

try:
    from .account_truth import internal_ledger_enabled, policy_for_state_dir
    from .qmt_builtin_canonical_sync import sync_paths, validate_for_canonical_sync
    from .qmt_builtin_snapshot_accept import (
        accept_snapshot,
        build_post_fill_reconciliation_evidence,
    )
except ImportError:  # Direct script execution from repository root.
    from account_truth import internal_ledger_enabled, policy_for_state_dir
    from qmt_builtin_canonical_sync import sync_paths, validate_for_canonical_sync
    from qmt_builtin_snapshot_accept import (
        accept_snapshot,
        build_post_fill_reconciliation_evidence,
    )


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HEALTH = ROOT / "state/qmt_bridge/health.json"
DEFAULT_CLOSE_MARKS = ROOT / "ledger/marks.csv"
DEFAULT_POSITION_PULSE_HEALTH = ROOT / "state/worker_health/ashare_position_pulse.json"
HEALTH_SCHEMA = "kat_ashare.qmt_builtin_bridge_health.v2"
BJ = timezone(timedelta(hours=8))


def _read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _path_ref(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path.resolve())


def _parse_snapshot_time(snapshot: dict) -> datetime:
    value = datetime.fromisoformat(str(snapshot.get("queried_at_bj") or ""))
    if value.tzinfo is None:
        raise ValueError("queried_at_bj must include timezone")
    return value


def _snapshot_fingerprint(snapshot: dict) -> str:
    payload = dict(snapshot)
    payload.pop("acceptance", None)
    payload.pop("repository_post_fill_reconciliation", None)
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _has_intraday_post_fill_candidate(snapshot: dict) -> bool:
    """Return whether repository baseline evidence is required for this input."""

    try:
        queried = _parse_snapshot_time(snapshot).astimezone(BJ)
        asset = snapshot["asset"]
        gap = (
            float(asset["cash"])
            + float(asset["frozen_cash"])
            + sum(
                float(row.get("market_value") or 0.0)
                for row in snapshot.get("positions") or []
            )
            - float(asset["total_asset"])
        )
    except (KeyError, TypeError, ValueError):
        return False
    clock = queried.time().replace(tzinfo=None)
    if (
        queried.weekday() >= 5
        or not time(9, 15) <= clock <= time(15, 0)
        or abs(gap) <= 0.01
    ):
        return False
    has_buy_trade = any(
        isinstance(row, dict)
        and row.get("offset_flag") == 48
        and float(row.get("volume") or 0.0) > 0.0
        for row in snapshot.get("trades") or []
    )
    has_on_road = any(
        isinstance(row, dict) and float(row.get("on_road_volume") or 0.0) > 0.0
        for row in snapshot.get("positions") or []
    )
    return has_buy_trade and has_on_road


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _build_post_close_reconciliation(
    snapshot: dict,
    marks_path: Path,
    pulse_health_path: Path,
) -> dict | None:
    """Build strict same-day formal-close evidence for a post-close snapshot."""

    queried = _parse_snapshot_time(snapshot).astimezone(BJ)
    if queried.weekday() >= 5 or queried.time().replace(tzinfo=None) <= time(15, 0):
        return None
    asset = snapshot.get("asset") or {}
    try:
        component = (
            float(asset["cash"])
            + float(asset["frozen_cash"])
            + float(asset["market_value"])
        )
        reported_total = float(asset["total_asset"])
    except (KeyError, TypeError, ValueError):
        return None
    if abs(component - reported_total) <= 0.01:
        return None
    if not marks_path.exists() or not pulse_health_path.exists():
        raise ValueError("post-close formal mark artifacts are missing")

    health = _read_json(pulse_health_path)
    health_at = datetime.fromisoformat(str(health.get("as_of_bj") or ""))
    if health_at.tzinfo is None:
        raise ValueError("position-pulse health timestamp has no timezone")
    health_bj = health_at.astimezone(BJ)
    route = health.get("route") or {}
    if (
        health.get("worker") != "ashare-position-pulse"
        or health.get("status") != "OK"
        or health_bj.date() != queried.date()
        or not time(15, 0) <= health_bj.time().replace(tzinfo=None) <= time(15, 30)
        or route.get("missing_symbols") != []
    ):
        raise ValueError("position-pulse health is not a complete same-day close run")

    positions: dict[str, float] = {}
    for index, row in enumerate(snapshot.get("positions") or []):
        code = str(row.get("stock_code") or "").strip().upper()
        volume = float(row.get("volume") or 0)
        if volume == 0.0:
            continue
        if not code or code in positions:
            raise ValueError("post-close snapshot position codes are invalid")
        positions[code] = volume
    if not positions or health.get("positions_checked") != len(positions):
        raise ValueError("position-pulse close run does not cover snapshot positions")
    requested = {str(value).upper() for value in route.get("requested_symbols") or []}
    if not set(positions).issubset(requested):
        raise ValueError("position-pulse requested set does not cover snapshot positions")
    source_counts = route.get("source_counts") or {}
    if int(source_counts.get("tencent") or 0) < len(positions):
        raise ValueError("position-pulse close run lacks complete Tencent coverage")

    batches: dict[datetime, dict[str, dict]] = {}
    duplicates: set[tuple[datetime, str]] = set()
    with marks_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            code = str(row.get("symbol") or "").strip().upper()
            if code not in positions or row.get("source") != "tencent_realtime":
                continue
            parsed = datetime.fromisoformat(str(row.get("ts") or ""))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=BJ)
            mark_at = parsed.astimezone(BJ)
            if (
                mark_at.date() != queried.date()
                or not time(15, 0) <= mark_at.time().replace(tzinfo=None) <= time(15, 30)
            ):
                continue
            key = (mark_at, code)
            if key in duplicates or code in batches.setdefault(mark_at, {}):
                duplicates.add(key)
                continue
            try:
                price = float(row.get("price") or "")
            except ValueError:
                continue
            if not math.isfinite(price) or price <= 0.0:
                continue
            batches[mark_at][code] = {
                "stock_code": code,
                "volume": positions[code],
                "price": price,
                "market_value": round(price * positions[code], 2),
                "source": "tencent_realtime",
            }

    candidates = [
        (stamp, rows)
        for stamp, rows in batches.items()
        if set(rows) == set(positions)
        and not any(key[0] == stamp for key in duplicates)
        and stamp.replace(second=0, microsecond=0)
        == health_bj.replace(second=0, microsecond=0)
    ]
    if not candidates:
        raise ValueError("no complete trusted formal-close mark batch matches position-pulse health")
    mark_at, rows = max(candidates, key=lambda item: item[0])
    marks = [rows[code] for code in sorted(rows)]
    return {
        "schema": "kat_ashare.qmt_post_close_reconciliation.v1",
        "trade_date": queried.date().isoformat(),
        "mark_as_of_bj": mark_at.isoformat(timespec="seconds"),
        "marks_ref": "ledger/marks.csv",
        "health_ref": "state/worker_health/ashare_position_pulse.json",
        "marks_sha256": _file_sha256(marks_path),
        "health_sha256": _file_sha256(pulse_health_path),
        "marks": marks,
    }


def _freshness(snapshot: dict, now: datetime, max_age_seconds: int) -> dict:
    queried = _parse_snapshot_time(snapshot)
    now_utc = now.astimezone(timezone.utc)
    queried_utc = queried.astimezone(timezone.utc)
    age_seconds = max(0, int((now_utc - queried_utc).total_seconds()))
    transport_status = "FRESH" if age_seconds <= max_age_seconds else "STALE"
    now_bj = now.astimezone(BJ)
    queried_bj = queried.astimezone(BJ)
    weekday = now_bj.weekday() < 5
    clock = now_bj.time().replace(tzinfo=None)
    same_trade_date = queried_bj.date() == now_bj.date()
    active_session = weekday and (
        time(9, 15) <= clock <= time(11, 30)
        or time(13, 0) <= clock <= time(15, 0)
    )

    if transport_status == "FRESH":
        fact_status = "FRESH"
        requires_new_snapshot = False
    elif active_session:
        fact_status = "STALE_DURING_TRADING"
        requires_new_snapshot = True
    elif (
        weekday
        and same_trade_date
        and time(11, 30) <= clock < time(13, 0)
        and queried_bj.time().replace(tzinfo=None) >= time(11, 30)
    ):
        fact_status = "CURRENT_SAME_DAY_MIDDAY_BREAK"
        requires_new_snapshot = False
    elif (
        weekday
        and same_trade_date
        and clock > time(15, 0)
        and queried_bj.time().replace(tzinfo=None) >= time(15, 0)
    ):
        fact_status = "CURRENT_SAME_DAY_CLOSE"
        requires_new_snapshot = False
    else:
        fact_status = "STALE_NO_CURRENT_SESSION_ANCHOR"
        requires_new_snapshot = True

    return {
        "checked_at_bj": now_bj.isoformat(timespec="seconds"),
        "queried_at_bj": queried_bj.isoformat(timespec="seconds"),
        "age_seconds": age_seconds,
        "max_age_seconds": max_age_seconds,
        "transport_status": transport_status,
        "broker_fact_status": fact_status,
        "market_session": "TRADING" if active_session else "CLOSED",
        "requires_new_snapshot": requires_new_snapshot,
    }


def _last_success_from_health(health: dict) -> dict | None:
    value = health.get("last_success")
    if isinstance(value, dict):
        return value
    if health.get("status") == "OK" and health.get("queried_at_bj"):
        return {
            "processed_at_bj": health.get("as_of_bj"),
            "queried_at_bj": health.get("queried_at_bj"),
            "exporter_version": health.get("exporter_version"),
            "account_id_masked": health.get("account_id_masked"),
            "archive_ref": health.get("archive_ref"),
            "latest_ref": health.get("latest_ref"),
            "canonical_sync": health.get("canonical_sync"),
        }
    return None


def _replay_facts(
    accepted: dict,
    account_path: Path,
    positions_path: Path,
    *,
    now: datetime,
    max_age_seconds: int,
) -> dict:
    queried = _parse_snapshot_time(accepted)
    replay_age = max(
        max_age_seconds,
        int((now.astimezone(timezone.utc) - queried.astimezone(timezone.utc)).total_seconds())
        + 1,
    )
    account = _read_json(account_path)
    positions = _read_json(positions_path)
    facts = validate_for_canonical_sync(
        accepted,
        account,
        positions,
        now=now,
        max_age_seconds=replay_age,
    )
    expected_query = queried.astimezone(BJ).strftime("%Y-%m-%d %H:%M:%S BJ")
    broker_fact = account.get("broker_fact_source") or {}
    if not isinstance(broker_fact, dict) or not broker_fact:
        raise ValueError("canonical has no retained broker fact for accepted replay")
    if broker_fact.get("queried_at_bj") != expected_query:
        raise ValueError("accepted replay does not match canonical broker fact time")

    def require_number(actual: object, expected: float, label: str) -> None:
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            raise ValueError(f"accepted replay {label} is missing from canonical broker fact")
        value = float(actual)
        if not math.isfinite(value) or abs(value - float(expected)) > 0.01:
            raise ValueError(f"accepted replay {label} does not match canonical broker fact")

    if broker_fact.get("source") != accepted.get("source"):
        raise ValueError("accepted replay source does not match canonical broker fact")
    if broker_fact.get("exporter_version") != accepted.get("exporter_version"):
        raise ValueError("accepted replay exporter version does not match canonical broker fact")
    if broker_fact.get("account_id_masked") != accepted.get("account_id_masked"):
        raise ValueError("accepted replay account mask does not match canonical broker fact")
    for key, expected in (
        ("cash_cny", facts["cash"]),
        ("frozen_cash_cny", facts["frozen_cash"]),
        ("account_market_value_cny", facts["account_market_value"]),
        ("position_market_value_sum_cny", facts["position_market_value_sum"]),
        ("equity_cny", facts["equity"]),
        ("component_marked_equity_cny", facts["component_marked_equity"]),
        ("reported_total_asset_cny", facts["reported_total_asset"]),
        (
            "reported_total_asset_residual_cny",
            facts["reported_total_asset_residual"],
        ),
    ):
        require_number(broker_fact.get(key), expected, key)
    if broker_fact.get("asset_identity_status") != facts["asset_identity_status"]:
        raise ValueError(
            "accepted replay asset identity status does not match canonical broker fact"
        )
    if broker_fact.get("nonzero_positions") != len(facts["broker_positions"]):
        raise ValueError(
            "accepted replay position count does not match canonical broker fact"
        )

    canonical_rows = {
        str(row.get("symbol") or "").strip().upper(): row
        for row in positions.get("positions") or []
        if isinstance(row, dict) and float(row.get("shares") or 0.0) != 0.0
    }
    broker_field_map = (
        ("can_use_volume", "broker_can_use_shares"),
        ("frozen_volume", "broker_frozen_shares"),
        ("on_road_volume", "broker_on_road_shares"),
        ("open_price", "broker_open_price"),
        ("last_price", "broker_last_price"),
        ("market_value", "broker_market_value_cny"),
        ("position_profit", "broker_position_profit_cny"),
    )
    for code, snapshot_row in facts["broker_positions"].items():
        canonical_row = canonical_rows[code]
        if canonical_row.get("broker_fact_source") != accepted.get("source"):
            raise ValueError(
                f"accepted replay broker source for {code} does not match canonical"
            )
        if canonical_row.get("broker_fact_as_of_bj") != expected_query:
            raise ValueError(
                f"accepted replay broker fact time for {code} does not match canonical"
            )
        for snapshot_field, canonical_field in broker_field_map:
            require_number(
                canonical_row.get(canonical_field),
                float(snapshot_row.get(snapshot_field) or 0.0),
                f"{code}.{canonical_field}",
            )
    return facts


def _success_record(
    accepted: dict,
    canonical_sync: dict,
    input_sha256: str,
    archive_ref: str,
    latest_ref: str,
    processed_at: datetime,
) -> dict:
    return {
        "processed_at_bj": processed_at.astimezone(BJ).isoformat(timespec="seconds"),
        "queried_at_bj": accepted.get("queried_at_bj"),
        "exporter_version": accepted.get("exporter_version"),
        "account_id_masked": accepted.get("account_id_masked"),
        "input_sha256": input_sha256,
        "archive_ref": archive_ref,
        "latest_ref": latest_ref,
        "canonical_sync": canonical_sync,
    }


def _recover_last_success(
    latest_path: Path,
    archive_dir: Path,
    account_path: Path,
    positions_path: Path,
    *,
    now: datetime,
    max_age_seconds: int,
) -> dict | None:
    try:
        accepted = _read_json(latest_path)
        acceptance = accepted.get("acceptance") or {}
        if acceptance.get("status") != "ACCEPTED":
            return None
        facts = _replay_facts(
            accepted,
            account_path,
            positions_path,
            now=now,
            max_age_seconds=max_age_seconds,
        )
        canonical_sync = {
            "status": "FULL_QMT_CANONICAL_SYNC_ALREADY_APPLIED",
            "queried_at_bj": _parse_snapshot_time(accepted)
            .astimezone(BJ)
            .strftime("%Y-%m-%d %H:%M:%S BJ"),
            "cash_cny": facts["cash"],
            "account_market_value_cny": facts["account_market_value"],
            "equity_cny": facts["equity"],
            "component_marked_equity_cny": facts["component_marked_equity"],
            "positions": len(facts["broker_positions"]),
            "current_client_ordinary_orders": facts["current_client_orders"],
            "current_client_trade_cache": facts["current_client_trades"],
        }
        accepted_at = datetime.fromisoformat(str(acceptance.get("accepted_at_bj")))
        archive_name = _parse_snapshot_time(accepted).strftime(
            "%Y-%m-%d_%H%M%S_qmt_builtin.json"
        )
        return _success_record(
            accepted,
            canonical_sync,
            _snapshot_fingerprint(accepted),
            _path_ref(archive_dir / archive_name),
            _path_ref(latest_path),
            accepted_at,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)
    json.loads(path.read_text(encoding="utf-8"))


def run(
    input_path: Path,
    archive_dir: Path,
    latest_path: Path,
    account_path: Path,
    positions_path: Path,
    health_path: Path,
    *,
    max_age_seconds: int = 300,
    now: datetime | None = None,
    close_marks_path: Path = DEFAULT_CLOSE_MARKS,
    position_pulse_health_path: Path = DEFAULT_POSITION_PULSE_HEALTH,
) -> dict:
    started = now or datetime.now().astimezone()
    policy = policy_for_state_dir(account_path.parent)
    if internal_ledger_enabled(policy):
        health = {
            "schema": HEALTH_SCHEMA,
            "as_of_bj": started.astimezone(BJ).isoformat(timespec="seconds"),
            "status": "DISABLED_BY_ACCOUNT_TRUTH_POLICY",
            "source": "Colin-confirmed internal ledger",
            "processing_status": "NO_QMT_READ_OR_CANONICAL_WRITE",
            "qmt_required": False,
            "qmt_sync_enabled": False,
            "policy_ref": "state/account_truth_policy.json",
            "canonical_sync": {"status": "DISABLED_BY_ACCOUNT_TRUTH_POLICY"},
            "failure": None,
        }
        _write_json_atomic(health_path, health)
        return health
    previous_health = {}
    if health_path.exists():
        try:
            previous_health = _read_json(health_path)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            previous_health = {}
    last_success = _last_success_from_health(previous_health)
    if last_success is None:
        last_success = _recover_last_success(
            latest_path,
            archive_dir,
            account_path,
            positions_path,
            now=started,
            max_age_seconds=max_age_seconds,
        )
    incoming = None
    current_freshness = None
    try:
        incoming = _read_json(input_path)
        if "repository_post_fill_reconciliation" in incoming:
            raise ValueError(
                "incoming QMT payload must not provide repository post-fill evidence"
            )
        close_reconciliation = _build_post_close_reconciliation(
            incoming,
            close_marks_path,
            position_pulse_health_path,
        )
        if close_reconciliation is not None:
            incoming = copy.deepcopy(incoming)
            incoming["repository_close_reconciliation"] = close_reconciliation
        accepted_latest = _read_json(latest_path) if latest_path.exists() else None
        if _has_intraday_post_fill_candidate(incoming):
            if (
                not isinstance(accepted_latest, dict)
                or (accepted_latest.get("acceptance") or {}).get("status")
                != "ACCEPTED"
            ):
                raise ValueError(
                    "post-fill input has no previously accepted broker baseline"
                )
            # Prove that latest is still the canonical broker baseline before
            # using any of its fields as transition evidence.
            _replay_facts(
                accepted_latest,
                account_path,
                positions_path,
                now=started,
                max_age_seconds=max_age_seconds,
            )
            baseline = accepted_latest
            retained = accepted_latest.get("repository_post_fill_reconciliation")
            if isinstance(retained, dict) and isinstance(
                retained.get("previous_snapshot"), dict
            ):
                baseline = copy.deepcopy(retained["previous_snapshot"])
                baseline["acceptance"] = {"status": "ACCEPTED"}
            incoming = copy.deepcopy(incoming)
            incoming["repository_post_fill_reconciliation"] = (
                build_post_fill_reconciliation_evidence(incoming, baseline)
            )
        input_sha256 = _snapshot_fingerprint(incoming)
        current_freshness = _freshness(incoming, started, max_age_seconds)

        if (
            isinstance(accepted_latest, dict)
            and (accepted_latest.get("acceptance") or {}).get("status") == "ACCEPTED"
            and _snapshot_fingerprint(accepted_latest) == input_sha256
        ):
            facts = _replay_facts(
                accepted_latest,
                account_path,
                positions_path,
                now=started,
                max_age_seconds=max_age_seconds,
            )
            archive_name = _parse_snapshot_time(accepted_latest).strftime(
                "%Y-%m-%d_%H%M%S_qmt_builtin.json"
            )
            archive = archive_dir / archive_name
            canonical_sync = {
                "status": "FULL_QMT_CANONICAL_SYNC_ALREADY_APPLIED",
                "queried_at_bj": _parse_snapshot_time(accepted_latest)
                .astimezone(BJ)
                .strftime("%Y-%m-%d %H:%M:%S BJ"),
                "cash_cny": facts["cash"],
                "account_market_value_cny": facts["account_market_value"],
                "equity_cny": facts["equity"],
                "component_marked_equity_cny": facts["component_marked_equity"],
                "positions": len(facts["broker_positions"]),
                "current_client_ordinary_orders": facts["current_client_orders"],
                "current_client_trade_cache": facts["current_client_trades"],
            }
            if (
                last_success is None
                or last_success.get("queried_at_bj")
                != accepted_latest.get("queried_at_bj")
                or (
                    last_success.get("input_sha256") is not None
                    and last_success.get("input_sha256") != input_sha256
                )
            ):
                accepted_at = datetime.fromisoformat(
                    str((accepted_latest.get("acceptance") or {}).get("accepted_at_bj"))
                )
                last_success = _success_record(
                    accepted_latest,
                    canonical_sync,
                    input_sha256,
                    _path_ref(archive),
                    _path_ref(latest_path),
                    accepted_at,
                )
            status = (
                "OK"
                if not current_freshness["requires_new_snapshot"]
                else "STALE_DATA"
            )
            health = {
                "schema": HEALTH_SCHEMA,
                "as_of_bj": started.astimezone(BJ).isoformat(timespec="seconds"),
                "status": status,
                "source": "full QMT built-in query-only API",
                "processing_status": "IDEMPOTENT_ACCEPTED_REPLAY",
                "current_freshness": current_freshness,
                "last_attempt": {
                    "status": "IDEMPOTENT_ACCEPTED_REPLAY",
                    "observed_at_bj": started.astimezone(BJ).isoformat(
                        timespec="seconds"
                    ),
                    "input_sha256": input_sha256,
                    "queried_at_bj": incoming.get("queried_at_bj"),
                },
                "last_success": last_success,
                "exporter_version": accepted_latest.get("exporter_version"),
                "queried_at_bj": accepted_latest.get("queried_at_bj"),
                "account_id_masked": accepted_latest.get("account_id_masked"),
                "archive_ref": _path_ref(archive),
                "latest_ref": _path_ref(latest_path),
                "canonical_sync": canonical_sync,
                "failure": None,
            }
            _write_json_atomic(health_path, health)
            return health

        # Preflight the exact incoming payload against canonical account and
        # position guards before accept_snapshot promotes it to archive/latest.
        # A broker-valid snapshot can still be canonically unverified (for
        # example, a newly zeroed position awaiting authoritative position
        # reconciliation).  Such an input must not poison the accepted replay
        # pointer when sync correctly fails closed.
        preflight = copy.deepcopy(incoming)
        preflight["acceptance"] = {
            "status": "ACCEPTED",
            "accepted_at_bj": started.astimezone(BJ).isoformat(timespec="seconds"),
            "warnings": [],
        }
        validate_for_canonical_sync(
            preflight,
            _read_json(account_path),
            _read_json(positions_path),
            now=started,
            max_age_seconds=max_age_seconds,
        )

        accepted, archive = accept_snapshot(
            input_path,
            archive_dir,
            latest_path,
            now=started,
            max_age_seconds=max_age_seconds,
            snapshot_override=incoming,
        )
        result = sync_paths(
            latest_path,
            account_path,
            positions_path,
            now=started,
            max_age_seconds=max_age_seconds,
            snapshot_ref=_path_ref(latest_path),
        )
        current_freshness = _freshness(accepted, started, max_age_seconds)
        last_success = _success_record(
            accepted,
            result,
            input_sha256,
            _path_ref(archive),
            _path_ref(latest_path),
            started,
        )
        health = {
            "schema": HEALTH_SCHEMA,
            "as_of_bj": started.astimezone(BJ).isoformat(timespec="seconds"),
            "status": "OK",
            "source": "full QMT built-in query-only API",
            "processing_status": "NEW_INPUT_ACCEPTED_AND_SYNCED",
            "current_freshness": current_freshness,
            "last_attempt": {
                "status": "NEW_INPUT_ACCEPTED_AND_SYNCED",
                "observed_at_bj": started.astimezone(BJ).isoformat(
                    timespec="seconds"
                ),
                "input_sha256": input_sha256,
                "queried_at_bj": accepted.get("queried_at_bj"),
            },
            "last_success": last_success,
            "exporter_version": accepted.get("exporter_version"),
            "queried_at_bj": accepted.get("queried_at_bj"),
            "account_id_masked": accepted.get("account_id_masked"),
            "archive_ref": _path_ref(archive),
            "latest_ref": _path_ref(latest_path),
            "canonical_sync": result,
            "failure": None,
        }
        _write_json_atomic(health_path, health)
        return health
    except BaseException as exc:
        if current_freshness is None and isinstance(incoming, dict):
            try:
                current_freshness = _freshness(
                    incoming, started, max_age_seconds
                )
            except (TypeError, ValueError):
                current_freshness = None
        health = {
            "schema": HEALTH_SCHEMA,
            "as_of_bj": started.astimezone(BJ).isoformat(timespec="seconds"),
            "status": "FAIL_CLOSED",
            "source": "full QMT built-in query-only API",
            "processing_status": "NEW_OR_UNVERIFIED_INPUT_REJECTED",
            "current_freshness": current_freshness,
            "last_attempt": {
                "status": "FAILED",
                "observed_at_bj": started.astimezone(BJ).isoformat(
                    timespec="seconds"
                ),
                "queried_at_bj": (
                    incoming.get("queried_at_bj")
                    if isinstance(incoming, dict)
                    else None
                ),
            },
            "last_success": last_success,
            "failure": {
                "type": type(exc).__name__,
                "message": str(exc)[:1000],
                "traceback_tail": traceback.format_exc().splitlines()[-8:],
            },
        }
        _write_json_atomic(health_path, health)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        default=str(ROOT / "state/qmt_bridge/incoming/qmt_builtin_snapshot.json"),
    )
    parser.add_argument(
        "--archive-dir", default=str(ROOT / "state/qmt_readonly_snapshots")
    )
    parser.add_argument(
        "--latest", default=str(ROOT / "state/qmt_builtin_readonly_latest.json")
    )
    parser.add_argument("--account", default=str(ROOT / "state/account.json"))
    parser.add_argument("--positions", default=str(ROOT / "state/positions.json"))
    parser.add_argument("--health", default=str(DEFAULT_HEALTH))
    parser.add_argument("--max-age-seconds", type=int, default=300)
    args = parser.parse_args()
    health = run(
        Path(args.input).resolve(),
        Path(args.archive_dir).resolve(),
        Path(args.latest).resolve(),
        Path(args.account).resolve(),
        Path(args.positions).resolve(),
        Path(args.health).resolve(),
        max_age_seconds=args.max_age_seconds,
    )
    print(json.dumps(health, ensure_ascii=False, sort_keys=True))
    return 0 if health.get("status") in {
        "OK", "DISABLED_BY_ACCOUNT_TRUTH_POLICY"
    } else 2


if __name__ == "__main__":
    raise SystemExit(main())
