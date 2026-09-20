"""
risk_gate.py — Coded Risk Gate v1
Source-of-truth: scripts/risk_gate_SPEC.md
CHARTER references: §2 (hard floor) / §3 (max MDD / CPPI)

Usage:
    python scripts/risk_gate.py --order <path_to_order.json>
    python scripts/risk_gate.py --order <path> --state-dir <dir> --verbose --dry-run
    python scripts/risk_gate.py --order <path> --audit-log <csv_path>

Exit codes:
    0  APPROVED
    1  BLOCKED (risk check failed)
    2  INVALID ORDER (schema / field error)
    3  STATE READ ERROR (missing / corrupt state file)
"""

import argparse
import csv
import io
import json
import re
import sys
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

# ---------------------------------------------------------------------------
# Backward-compatible defaults.  The live knobs are loaded from account.json.
# ---------------------------------------------------------------------------
HARD_FLOOR_CNY = Decimal("50000")       # CHARTER §3
SOFT_FLOOR_CNY = Decimal("50000")       # CHARTER §3, merged with hard floor
MAX_DD_BRAKE = Decimal("0.50")          # CHARTER §3 max acceptable MDD
CPPI_M = Decimal("3")                   # CHARTER §3 multiplier
DEFAULT_GROSS_CAP: Decimal | None = None  # No fixed account gross cap unless explicitly configured.
MAX_CONFIGURED_GROSS_CAP = Decimal("3.0")  # Sanity rail; leverage is account/CIO controlled.
PER_TRADE_RISK_EQUITY = Decimal("0.10") # CHARTER §3 max loss ≤ 10% equity
PER_TRADE_RISK_CUSHION = Decimal("0.15")# CHARTER §3 max loss ≤ 15% cushion

AUDIT_HEADER = (
    "timestamp_utc,timestamp_bj,verdict,exit_code,venue,symbol,side,"
    "shares,fill,stop,notional_cny,worst_case_cny,failed_checks,thesis_ref,tag,"
    "approval_time_bj_iso,order_sha256,research_receipt_ref,research_receipt_sha256,"
    "research_market_date,research_run_key"
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _d(val) -> Decimal:
    """Convert numeric to Decimal; None → Decimal('0')."""
    if val is None:
        return Decimal("0")
    return Decimal(str(val))


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _bj_str(dt_utc: datetime) -> str:
    """Beijing = UTC+8, fixed offset (no zoneinfo dep needed)."""
    bj = dt_utc + timedelta(hours=8)
    return bj.strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# State loading
# ---------------------------------------------------------------------------

def load_state(state_dir: Path) -> tuple[dict, dict]:
    """
    Returns (account, positions_root).
    Exits with code 3 on any IO / JSON error.
    """
    account_path = state_dir / "account.json"
    positions_path = state_dir / "positions.json"

    for p in (account_path, positions_path):
        if not p.exists():
            print(f"STATE READ ERROR: file not found: {p}", file=sys.stderr)
            sys.exit(3)

    try:
        with open(account_path, encoding="utf-8") as f:
            account = json.load(f)
    except json.JSONDecodeError as e:
        print(f"STATE READ ERROR: invalid JSON in {account_path}: {e}", file=sys.stderr)
        sys.exit(3)

    try:
        with open(positions_path, encoding="utf-8") as f:
            positions_root = json.load(f)
    except json.JSONDecodeError as e:
        print(f"STATE READ ERROR: invalid JSON in {positions_path}: {e}", file=sys.stderr)
        sys.exit(3)

    return account, positions_root


def load_futures_sleeve(state_dir: Path) -> dict:
    """Load futures sleeve policy for futures orders only."""
    futures_sleeve_path = state_dir / "futures_sleeve.json"
    if not futures_sleeve_path.exists():
        print(
            f"STATE READ ERROR: file not found for futures order: {futures_sleeve_path}",
            file=sys.stderr,
        )
        sys.exit(3)

    try:
        with open(futures_sleeve_path, encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        print(
            f"STATE READ ERROR: invalid JSON in {futures_sleeve_path}: {e}",
            file=sys.stderr,
        )
        sys.exit(3)


def extract_account_fields(account: dict) -> tuple[Decimal, Decimal]:
    """
    Returns (equity_cny, hwm_cny).
    Supports both naming conventions in account.json:
      equity: equity_cny (preferred) or equity (fallback)
      hwm:    hwm_cny (preferred) or HWM (fallback)
    """
    if "equity_cny" in account:
        equity = _d(account["equity_cny"])
    elif "equity" in account:
        equity = _d(account["equity"])
    else:
        print("STATE READ ERROR: account.json missing 'equity_cny' or 'equity'", file=sys.stderr)
        sys.exit(3)

    if "hwm_cny" in account:
        hwm = _d(account["hwm_cny"])
    elif "HWM" in account:
        hwm = _d(account["HWM"])
    elif "hwm" in account:
        hwm = _d(account["hwm"])
    else:
        print("STATE READ ERROR: account.json missing 'hwm_cny', 'HWM', or 'hwm'", file=sys.stderr)
        sys.exit(3)

    return equity, hwm


def extract_risk_parameters(
    account: dict,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal | None]:
    """Return validated account-scoped risk knobs with legacy defaults.

    The tuple is ``(hard_floor_cny, soft_floor_cny, dd_brake,
    cppi_multiplier, phase1_gross_cap)``.  ``phase1_gross_cap`` is a legacy,
    optional account-level exposure cap: missing or null means no fixed gross
    cap.  Present-but-invalid values fail closed as a state read error before
    any risk calculation or audit write.
    """
    def parse_account_decimal(field: str, raw_value) -> Decimal:
        if raw_value is None:
            print(
                f"STATE READ ERROR: account.json field '{field}' must be numeric, got null",
                file=sys.stderr,
            )
            sys.exit(3)

        try:
            value = Decimal(str(raw_value))
        except (InvalidOperation, ValueError):
            print(
                f"STATE READ ERROR: account.json field '{field}' must be numeric, "
                f"got {raw_value!r}",
                file=sys.stderr,
            )
            sys.exit(3)

        if not value.is_finite():
            print(
                f"STATE READ ERROR: account.json field '{field}' must be finite, "
                f"got {raw_value!r}",
                file=sys.stderr,
            )
            sys.exit(3)
        return value

    def account_decimal(field: str, default: Decimal) -> Decimal:
        if field not in account:
            return default
        return parse_account_decimal(field, account[field])

    def optional_account_decimal(field: str) -> Decimal | None:
        if field not in account:
            return DEFAULT_GROSS_CAP
        if account[field] is None:
            return None
        return parse_account_decimal(field, account[field])

    hard_floor = account_decimal("hard_floor_cny", HARD_FLOOR_CNY)
    soft_floor = account_decimal("soft_floor_cny", SOFT_FLOOR_CNY)
    dd_brake = account_decimal("dd_brake", MAX_DD_BRAKE)
    cppi_multiplier = account_decimal("cppi_multiplier", CPPI_M)
    phase1_gross_cap = optional_account_decimal("phase1_gross_cap")

    validation_error: str | None = None
    if hard_floor < Decimal("0"):
        validation_error = "hard_floor_cny must be >= 0"
    elif soft_floor < hard_floor:
        validation_error = "soft_floor_cny must be >= hard_floor_cny"
    elif dd_brake < Decimal("0") or dd_brake >= Decimal("1"):
        validation_error = "dd_brake must satisfy 0 <= dd_brake < 1"
    elif cppi_multiplier < Decimal("0"):
        validation_error = "cppi_multiplier must be >= 0"
    elif (
        phase1_gross_cap is not None
        and (phase1_gross_cap < Decimal("0") or phase1_gross_cap > MAX_CONFIGURED_GROSS_CAP)
    ):
        validation_error = (
            f"phase1_gross_cap must satisfy 0 <= phase1_gross_cap <= {MAX_CONFIGURED_GROSS_CAP}"
        )

    if validation_error is not None:
        print(f"STATE READ ERROR: account.json {validation_error}", file=sys.stderr)
        sys.exit(3)

    return hard_floor, soft_floor, dd_brake, cppi_multiplier, phase1_gross_cap


# ---------------------------------------------------------------------------
# Order loading / validation
# ---------------------------------------------------------------------------

REQUIRED_FIELDS = ["venue", "symbol", "side", "shares", "estimated_fill_price", "fill_currency"]
VALID_SIDES = {"BUY", "SELL", "SHORT", "COVER"}
VALID_CURRENCIES = {"USD", "CNY"}
OPENING_SIDES = {"BUY", "SHORT"}
FUTURES_VENUES = {"futures", "ctp", "qmt_futures", "sim_futures"}
INTRADAY_HOLDING_PERIODS = {"intraday", "day_trade", "day-trade", "day", "日内"}
NIGHTLY_MONITORING_PLANS = {"nightly", "nightly_eod", "eod", "daily_eod", "夜间复盘"}
POINT_IN_TIME_MONITORING_PLANS = {
    "summoned_intraday",
    "point_in_time",
    "point_in_time_manual",
    "cio_summoned",
    "盘中点状决策",
}
CONTINUOUS_INTRADAY_MONITORING_PLANS = {
    "continuous_intraday",
    "intraday_manual",
    "manual_intraday",
    "discretionary_intraday",
    "盘中连续盯盘",
    "盘中人工盯盘",
}
AUTOMATED_MONITORING_PLANS = {"automated_worker", "worker", "systematic_monitor"}
KNOWN_MONITORING_PLANS = (
    NIGHTLY_MONITORING_PLANS
    | POINT_IN_TIME_MONITORING_PLANS
    | CONTINUOUS_INTRADAY_MONITORING_PLANS
    | AUTOMATED_MONITORING_PLANS
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BJ_TZ = timezone(timedelta(hours=8))
EXACT_INQUIRY_EFFECTIVE_BJ = datetime(2026, 8, 29, 0, 0, tzinfo=BJ_TZ)
RISK_ENVELOPE_EFFECTIVE_BJ = datetime(2026, 9, 14, 0, 0, tzinfo=BJ_TZ)
EVENING_SUBSTANCE_EFFECTIVE_BJ = datetime(2026, 9, 10, 18, 0, tzinfo=BJ_TZ)
EXACT_INQUIRY_CONTRACT_SCHEMA = "kat-ashare.exact-ticket-inquiry/v1"
EXACT_INQUIRY_CONTRACT_BEGIN = (
    "<!-- KAT-ASHARE-EXACT-TICKET-INQUIRY-CONTRACT-V1:BEGIN -->"
)
EXACT_INQUIRY_CONTRACT_END = (
    "<!-- KAT-ASHARE-EXACT-TICKET-INQUIRY-CONTRACT-V1:END -->"
)
EXACT_INQUIRY_CONTRACT_FIELDS = {
    "schema",
    "role",
    "symbol",
    "side",
    "shares",
    "limit_price",
    "stop_price",
    "targets",
    "order_ref",
    "fact_as_of",
}
RISK_ENVELOPE_CONTRACT_SCHEMA = "kat-ashare.inquiry-risk-envelope/v2"
RISK_ENVELOPE_CONTRACT_BEGIN = (
    "<!-- KAT-ASHARE-INQUIRY-RISK-ENVELOPE-V2:BEGIN -->"
)
RISK_ENVELOPE_CONTRACT_END = (
    "<!-- KAT-ASHARE-INQUIRY-RISK-ENVELOPE-V2:END -->"
)
RISK_ENVELOPE_CONTRACT_FIELDS = {
    "schema",
    "role",
    "symbol",
    "side",
    "price_range",
    "max_shares",
    "stop_plan",
    "target_plan",
    "fact_as_of",
}
PROTECTIVE_STOP_MECHANISMS = {
    "broker_server_stop",
    "broker_server_oco",
    "exchange_stop",
    "broker_server_condition",
}
def is_futures_order(order: dict) -> bool:
    """Return True for China futures orders handled by the futures sleeve."""
    venue = str(order.get("venue", "")).lower()
    asset_class = str(order.get("asset_class", "")).lower()
    return venue in FUTURES_VENUES or asset_class == "futures"


def load_order(order_path: Path) -> dict:
    """Load and schema-validate order JSON. Exits 2 on any error."""
    if not order_path.exists():
        print(f"INVALID ORDER: order file not found: {order_path}", file=sys.stderr)
        sys.exit(2)

    try:
        with open(order_path, encoding="utf-8") as f:
            order = json.load(f)
    except json.JSONDecodeError as e:
        print(f"INVALID ORDER: JSON parse error in {order_path}: {e}", file=sys.stderr)
        sys.exit(2)

    # Required fields
    for field in REQUIRED_FIELDS:
        if field not in order:
            print(f"INVALID ORDER: missing required field '{field}'", file=sys.stderr)
            sys.exit(2)

    side = str(order["side"]).upper()
    if side not in VALID_SIDES:
        print(f"INVALID ORDER: side must be one of {VALID_SIDES}, got '{side}'", file=sys.stderr)
        sys.exit(2)

    currency = str(order["fill_currency"]).upper()
    if currency not in VALID_CURRENCIES:
        print(f"INVALID ORDER: fill_currency must be USD or CNY, got '{currency}'", file=sys.stderr)
        sys.exit(2)

    # USD orders require fx_usdcny
    if currency == "USD" and "fx_usdcny" not in order:
        print("INVALID ORDER: fill_currency=USD requires 'fx_usdcny'", file=sys.stderr)
        sys.exit(2)

    # A-share odd-lot check: venue=qmt → shares must be multiple of 100
    venue = str(order.get("venue", "")).lower()
    shares_raw = order["shares"]
    try:
        shares_int = int(shares_raw)
    except (TypeError, ValueError):
        shares_int = -1

    if venue == "qmt" and (shares_int != shares_raw or shares_int % 100 != 0):
        print(
            f"INVALID ORDER: A-share (venue=qmt) shares must be a multiple of 100, got {shares_raw}",
            file=sys.stderr,
        )
        sys.exit(2)

    # China futures orders use ``shares`` as contract count.  The futures path
    # needs enough contract data to calculate notional, initial margin, and
    # one-limit adverse pressure before any order can pass the gate.
    if is_futures_order(order):
        if currency != "CNY":
            print("INVALID ORDER: futures orders must use fill_currency=CNY", file=sys.stderr)
            sys.exit(2)

        if shares_int != shares_raw or shares_int <= 0:
            print(
                f"INVALID ORDER: futures shares/contracts must be a positive integer, got {shares_raw}",
                file=sys.stderr,
            )
            sys.exit(2)

        if side in OPENING_SIDES:
            if "contract_multiplier" not in order:
                print(
                    "INVALID ORDER: futures opening orders require contract_multiplier",
                    file=sys.stderr,
                )
                sys.exit(2)

            if "initial_margin_cny" not in order and "margin_rate" not in order:
                print(
                    "INVALID ORDER: futures opening orders require initial_margin_cny or margin_rate",
                    file=sys.stderr,
                )
                sys.exit(2)

            if "adverse_limit_price" not in order and "limit_move_pct" not in order:
                print(
                    "INVALID ORDER: futures opening orders require adverse_limit_price or limit_move_pct",
                    file=sys.stderr,
                )
                sys.exit(2)

    # Normalise side to upper
    order["side"] = side
    order["fill_currency"] = currency

    return order


# ---------------------------------------------------------------------------
# Check results container
# ---------------------------------------------------------------------------

class CheckResult:
    def __init__(self, n: int, name: str):
        self.n = n
        self.name = name
        self.passed: bool | None = None   # None = skipped
        self.detail: str = ""

    def passed_str(self) -> str:
        if self.passed is None:
            return "SKIP"
        return "PASS" if self.passed else "FAIL"


# ---------------------------------------------------------------------------
# Core check functions
# ---------------------------------------------------------------------------

def check1_stop(order: dict) -> CheckResult:
    r = CheckResult(1, "stop in correct direction")
    side = order["side"]
    stop = order.get("stop_price")
    fill = _d(order["estimated_fill_price"])

    if side not in OPENING_SIDES:
        r.passed = None  # SELL/COVER skip
        r.detail = "SELL/COVER — no stop required"
        return r

    if stop is None:
        r.passed = False
        r.detail = f"stop_price required for {side} orders"
        return r

    stop_d = _d(stop)
    if side == "BUY" and stop_d >= fill:
        r.passed = False
        r.detail = f"stop ${stop_d} >= fill ${fill}: would trigger immediately"
        return r

    if side == "SHORT" and stop_d <= fill:
        r.passed = False
        r.detail = f"stop ${stop_d} <= fill ${fill}: would trigger immediately"
        return r

    r.passed = True
    r.detail = f"stop ${stop_d} {'<' if side == 'BUY' else '>'} fill ${fill}"
    return r


def check2_hard_floor(
    order: dict,
    equity: Decimal,
    worst_case_loss_cny: Decimal,
    hard_floor_cny: Decimal = HARD_FLOOR_CNY,
) -> CheckResult:
    r = CheckResult(2, "hard floor protection")
    side = order["side"]

    if side not in OPENING_SIDES:
        r.passed = None
        r.detail = "SELL/COVER — closes reduce exposure, skip"
        return r

    equity_after = equity - worst_case_loss_cny
    if equity_after < hard_floor_cny:
        r.passed = False
        r.detail = (
            f"worst-case loss ¥{worst_case_loss_cny:.2f} → "
            f"equity ¥{equity_after:.2f} < hard floor ¥{hard_floor_cny}"
        )
        return r

    r.passed = True
    r.detail = f"equity_after ¥{equity_after:.2f} >= floor ¥{hard_floor_cny}"
    return r


def check3_dd_brake(
    order: dict,
    equity: Decimal,
    hwm: Decimal,
    soft_floor_cny: Decimal = SOFT_FLOOR_CNY,
    dd_brake: Decimal = MAX_DD_BRAKE,
) -> tuple[CheckResult, Decimal]:
    """Returns (result, cushion) — cushion needed by later checks."""
    r = CheckResult(3, "DD brake / soft floor ref")
    side = order["side"]

    ref = max(soft_floor_cny, hwm * (Decimal("1") - dd_brake))
    cushion = equity - ref

    if side in OPENING_SIDES and cushion < Decimal("0"):
        r.passed = False
        r.detail = (
            f"equity ¥{equity:.2f} below ref ¥{ref:.2f}: "
            f"de-risk only, no new exposure (cushion ¥{cushion:.2f})"
        )
        return r, cushion

    r.passed = True
    r.detail = f"cushion ¥{cushion:.2f} = equity ¥{equity:.2f} - ref ¥{ref:.2f}"
    return r, cushion


def check4_per_trade_loss(
    order: dict,
    equity: Decimal,
    cushion: Decimal,
    worst_case_loss_cny: Decimal,
) -> CheckResult:
    r = CheckResult(4, "per-trade max loss")
    side = order["side"]

    if side not in OPENING_SIDES:
        r.passed = None
        r.detail = "SELL/COVER — skip"
        return r

    cap_equity = equity * PER_TRADE_RISK_EQUITY
    cap_cushion = max(Decimal("0"), cushion) * PER_TRADE_RISK_CUSHION
    max_allowed = min(cap_equity, cap_cushion)

    if worst_case_loss_cny > max_allowed:
        r.passed = False
        r.detail = (
            f"per-trade max loss ¥{worst_case_loss_cny:.2f} > cap ¥{max_allowed:.2f} "
            f"(10% equity=¥{cap_equity:.2f}, 15% cushion=¥{cap_cushion:.2f})"
        )
        return r

    r.passed = True
    r.detail = (
        f"¥{worst_case_loss_cny:.2f} < cap ¥{max_allowed:.2f} "
        f"(10% equity=¥{cap_equity:.2f}, 15% cushion=¥{cap_cushion:.2f})"
    )
    return r


def check5_cppi_gross(
    order: dict,
    equity: Decimal,
    cushion: Decimal,
    new_notional_cny: Decimal,
    positions: list[dict],
    cppi_multiplier: Decimal = CPPI_M,
    phase1_gross_cap: Decimal | None = DEFAULT_GROSS_CAP,
) -> CheckResult:
    r = CheckResult(5, "gross exposure cap")
    side = order["side"]

    if side not in OPENING_SIDES:
        r.passed = None
        r.detail = "SELL/COVER — reduces exposure, opening gross caps do not apply"
        return r

    # Current gross = sum of cost_basis_cny of all open positions
    current_gross = sum(
        _d(p.get("cost_basis_cny", 0))
        for p in positions
    )

    projected_gross = current_gross + new_notional_cny

    # Opening gross is constrained by CPPI and, only when configured, a legacy
    # account-scoped gross cap.  Missing/null phase1_gross_cap means Colin has
    # removed the fixed gross cap as a hard blocker.
    safe_cushion = max(Decimal("0"), cushion)
    cppi_cap_pct = cppi_multiplier * safe_cushion / equity if equity > 0 else Decimal("0")
    max_gross_pct = (
        cppi_cap_pct
        if phase1_gross_cap is None
        else min(cppi_cap_pct, phase1_gross_cap)
    )
    max_gross_cny = equity * max_gross_pct
    account_gross_detail = (
        "account gross removed"
        if phase1_gross_cap is None
        else f"account gross {phase1_gross_cap * 100:.1f}%"
    )

    if projected_gross > max_gross_cny:
        r.passed = False
        r.detail = (
            f"projected gross ¥{projected_gross:.2f} > gross cap ¥{max_gross_cny:.2f} "
            f"(max {max_gross_pct * 100:.1f}% of equity; "
            f"CPPI {cppi_cap_pct * 100:.1f}%, {account_gross_detail})"
        )
        return r

    r.passed = True
    r.detail = (
        f"projected ¥{projected_gross:.2f} <= cap ¥{max_gross_cny:.2f} "
        f"(max {max_gross_pct * 100:.1f}% of equity; "
        f"CPPI {cppi_cap_pct * 100:.1f}%, {account_gross_detail})"
    )
    return r


def check6_portfolio_caps(
    order: dict,
    equity: Decimal,
    new_notional_cny: Decimal,
    positions: list[dict],
    portfolio_caps: list[dict],
) -> CheckResult:
    """
    Check 6 — portfolio caps enforcement.

    Two sub-checks, both reported together if either fails:

    6a) add_on_price_ceiling (per-symbol fill price cap from positions.json).

    6b) Multi-cap membership enforcement. A single symbol may belong to MULTIPLE
        overlapping caps (for example one A-share belongs to both a sector cap and a theme cap).
        We iterate ALL applicable caps where the order symbol is in cap.members,
        sum each cap's notional via cap.members membership (canonical truth source
        — NOT via position.pair_id tag which is only a hint), and BLOCK if ANY
        cap is exceeded. All failures are reported, not just the first.
    """
    r = CheckResult(6, "portfolio caps")
    symbol = order["symbol"]
    side = order["side"]
    fill = _d(order["estimated_fill_price"])

    failures: list[str] = []
    pass_details: list[str] = []

    # 6a: add_on_price_ceiling check
    pos_match = next((p for p in positions if p.get("symbol") == symbol), None)
    if pos_match:
        ceiling = pos_match.get("add_on_price_ceiling")
        if ceiling is not None and side == "BUY":
            ceiling_d = _d(ceiling)
            if fill > ceiling_d:
                failures.append(
                    f"fill price ${fill:.2f} > add-on ceiling ${ceiling_d:.2f} for {symbol}\n"
                    f"    source: positions.json[{symbol}].add_on_price_ceiling"
                )
            else:
                pass_details.append(
                    f"fill ${fill:.2f} ≤ add-on ceiling ${ceiling_d:.2f}"
                )

    # 6b: multi-cap membership enforcement
    # Find ALL caps where the order symbol appears in cap.members (NOT first-match).
    # Cap.members is the canonical truth source — position.pair_id is only a hint
    # and a single position may belong to multiple overlapping caps.
    applicable_caps = [
        cap for cap in portfolio_caps
        if symbol in cap.get("members", [])
    ]

    for cap in applicable_caps:
        cap_id = cap.get("pair_id", "<unknown>")
        members = cap.get("members", [])
        max_pct = _d(cap.get("max_pct_equity", 100)) / Decimal("100")

        # Sum notional for ALL positions whose symbol is in this cap's members list.
        # This is membership-canonical: a position tagged to one cap still
        # contributes to every cap whose members include its symbol.
        cap_current = sum(
            (_d(p.get("cost_basis_cny", 0)) for p in positions if p.get("symbol") in members),
            Decimal("0"),
        )
        if side in OPENING_SIDES:
            cap_projected = cap_current + new_notional_cny
        else:
            cap_projected = max(Decimal("0"), cap_current - new_notional_cny)

        if equity > 0 and cap_projected / equity > max_pct:
            actual_pct = (cap_projected / equity * 100).quantize(Decimal("0.1"))
            cap_pct = (max_pct * 100).quantize(Decimal("0.1"))
            failures.append(
                f"cap '{cap_id}' notional {actual_pct}% > cap {cap_pct}% "
                f"(members={members}, cap_projected ¥{cap_projected:.0f} / equity ¥{equity:.0f})"
            )
        else:
            actual_pct = (cap_projected / equity * 100).quantize(Decimal("0.1")) if equity > 0 else Decimal("0")
            cap_pct = (max_pct * 100).quantize(Decimal("0.1"))
            pass_details.append(
                f"cap '{cap_id}' notional {actual_pct}% ≤ {cap_pct}%"
            )

    if failures:
        r.passed = False
        r.detail = "\n    ".join(failures)
        return r

    r.passed = True
    if not pass_details:
        pass_details.append("no applicable caps")
    r.detail = "; ".join(pass_details)
    return r


def check7_thesis_ref(order: dict) -> CheckResult:
    r = CheckResult(7, "thesis ref")
    side = order["side"]
    thesis_ref = order.get("thesis_ref")

    if side not in OPENING_SIDES:
        r.passed = None
        r.detail = "SELL/COVER — thesis not required"
        return r

    if not thesis_ref:
        r.passed = False
        r.detail = f"{side} requires thesis_ref pointing to journal/decisions/*.md"
        return r

    # Path is relative to cwd (repo root)
    ref_path = Path(thesis_ref)
    if not ref_path.is_absolute():
        ref_path = Path.cwd() / thesis_ref

    if not ref_path.exists():
        r.passed = False
        r.detail = f"thesis_ref file does not exist: {thesis_ref}"
        return r

    r.passed = True
    r.detail = f"{thesis_ref} exists"
    return r


def compute_futures_metrics(order: dict) -> dict:
    """Return futures-specific exposure, margin, and adverse-limit metrics."""
    if not is_futures_order(order) or order["side"] not in OPENING_SIDES:
        return {
            "notional_cny": Decimal("0"),
            "initial_margin_cny": Decimal("0"),
            "planned_loss_cny": Decimal("0"),
            "one_limit_loss_cny": Decimal("0"),
        }

    side = order["side"]
    contracts = _d(order["shares"])
    fill = _d(order["estimated_fill_price"])
    multiplier = _d(order["contract_multiplier"])
    notional_cny = contracts * fill * multiplier

    if "initial_margin_cny" in order:
        initial_margin_cny = _d(order["initial_margin_cny"])
    else:
        initial_margin_cny = notional_cny * _d(order["margin_rate"])

    stop = order.get("stop_price")
    planned_loss_cny = Decimal("0")
    if stop is not None:
        planned_loss_cny = abs(fill - _d(stop)) * contracts * multiplier

    if "adverse_limit_price" in order:
        adverse_limit_price = _d(order["adverse_limit_price"])
    else:
        limit_move_pct = _d(order["limit_move_pct"])
        adverse_limit_price = (
            fill * (Decimal("1") - limit_move_pct)
            if side == "BUY"
            else fill * (Decimal("1") + limit_move_pct)
        )

    one_limit_loss_cny = abs(fill - adverse_limit_price) * contracts * multiplier

    return {
        "notional_cny": notional_cny,
        "initial_margin_cny": initial_margin_cny,
        "planned_loss_cny": planned_loss_cny,
        "one_limit_loss_cny": one_limit_loss_cny,
    }


def _futures_policy_decimal(
    futures_sleeve: dict,
    field: str,
    default: Decimal,
) -> Decimal:
    raw_value = futures_sleeve.get("policy", {}).get(field, default)
    try:
        value = Decimal(str(raw_value))
    except (InvalidOperation, ValueError):
        print(
            f"STATE READ ERROR: futures_sleeve.json policy field '{field}' must be numeric, "
            f"got {raw_value!r}",
            file=sys.stderr,
        )
        sys.exit(3)

    if not value.is_finite() or value < Decimal("0"):
        print(
            f"STATE READ ERROR: futures_sleeve.json policy field '{field}' must be finite and >= 0",
            file=sys.stderr,
        )
        sys.exit(3)
    return value


def _current_futures_margin(futures_sleeve: dict) -> Decimal:
    total = Decimal("0")
    for position in futures_sleeve.get("positions", []):
        total += _d(
            position.get(
                "initial_margin_cny",
                position.get("margin_cny", position.get("margin_used_cny", 0)),
            )
        )
    return total


def check8_futures_trade_plan(order: dict, futures_sleeve: dict | None = None) -> CheckResult:
    r = CheckResult(8, "futures holding / monitoring / TP-SL plan")

    if not is_futures_order(order):
        r.passed = None
        r.detail = "non-futures order — skip"
        return r

    if order["side"] not in OPENING_SIDES:
        r.passed = None
        r.detail = "SELL/COVER — reduces futures exposure, skip"
        return r

    policy = (futures_sleeve or {}).get("policy", {})
    if not bool(policy.get("new_orders_enabled", True)):
        r.passed = False
        r.detail = "new futures opening orders are disabled by futures_sleeve.json; futures remain signal-only"
        return r

    holding_period = str(order.get("holding_period", "")).strip().lower()
    if not holding_period:
        r.passed = False
        r.detail = "futures opening orders require holding_period; default mandate prefers swing/medium-to-long holding"
        return r

    monitoring_plan = str(order.get("monitoring_plan", "")).strip().lower()
    if not monitoring_plan:
        r.passed = False
        r.detail = "futures opening orders require monitoring_plan"
        return r

    continuous_intraday_available = bool(
        policy.get(
            "continuous_intraday_monitoring_available",
            policy.get("manual_intraday_monitoring_available", True),
        )
    )
    point_in_time_allowed = bool(policy.get("point_in_time_intraday_decision_allowed", True))
    worker_monitor_enabled = bool(policy.get("futures_intraday_worker_enabled", False))
    broker_protective_verified = bool(policy.get("broker_protective_orders_verified", False))

    if monitoring_plan not in KNOWN_MONITORING_PLANS:
        r.passed = False
        r.detail = f"unknown futures monitoring_plan={monitoring_plan}"
        return r

    if monitoring_plan in POINT_IN_TIME_MONITORING_PLANS and not point_in_time_allowed:
        r.passed = False
        r.detail = "point-in-time intraday CIO decision is disabled in futures_sleeve.json"
        return r

    if monitoring_plan in CONTINUOUS_INTRADAY_MONITORING_PLANS and not continuous_intraday_available:
        r.passed = False
        r.detail = "continuous intraday manual monitoring is unavailable; futures order cannot rely on discretionary intraday watching"
        return r

    if monitoring_plan in AUTOMATED_MONITORING_PLANS and not worker_monitor_enabled:
        r.passed = False
        r.detail = "futures automated intraday worker is not enabled"
        return r

    if monitoring_plan in NIGHTLY_MONITORING_PLANS:
        protective_mechanism = str(order.get("protective_stop_mechanism", "")).strip().lower()
        if protective_mechanism not in PROTECTIVE_STOP_MECHANISMS:
            r.passed = False
            r.detail = (
                "nightly futures monitoring requires protective_stop_mechanism "
                f"in {sorted(PROTECTIVE_STOP_MECHANISMS)}"
            )
            return r
        if not broker_protective_verified:
            r.passed = False
            r.detail = "nightly futures monitoring requires broker_protective_orders_verified=true in futures_sleeve.json"
            return r

    if holding_period in INTRADAY_HOLDING_PERIODS:
        stop_price = order.get("stop_price")
        if stop_price is None:
            r.passed = False
            r.detail = "intraday futures orders require explicit stop_price and take_profit_price"
            return r

        take_profit = order.get("take_profit_price")
        if take_profit is None:
            r.passed = False
            r.detail = "intraday futures orders require explicit stop_price and take_profit_price"
            return r

        fill = _d(order["estimated_fill_price"])
        stop_d = _d(stop_price)
        take_profit_d = _d(take_profit)
        if order["side"] == "BUY" and take_profit_d <= fill:
            r.passed = False
            r.detail = f"long intraday take_profit_price {take_profit_d} must be above fill {fill}"
            return r
        if order["side"] == "BUY" and stop_d >= fill:
            r.passed = False
            r.detail = f"long intraday stop_price {stop_d} must be below fill {fill}"
            return r
        if order["side"] == "SHORT" and take_profit_d >= fill:
            r.passed = False
            r.detail = f"short intraday take_profit_price {take_profit_d} must be below fill {fill}"
            return r
        if order["side"] == "SHORT" and stop_d <= fill:
            r.passed = False
            r.detail = f"short intraday stop_price {stop_d} must be above fill {fill}"
            return r

        r.passed = True
        r.detail = (
            f"holding_period={holding_period}; monitoring_plan={monitoring_plan}; "
            f"intraday order has explicit take-profit {take_profit_d} "
            f"and stop {stop_d}"
        )
        return r

    r.passed = True
    r.detail = f"holding_period={holding_period}; monitoring_plan={monitoring_plan}; not an intraday trade"
    return r


def check9_futures_margin_pool(
    order: dict,
    futures_sleeve: dict | None,
    metrics: dict,
    equity: Decimal,
) -> CheckResult:
    r = CheckResult(9, "futures margin pool / liquidation buffer")

    if not is_futures_order(order):
        r.passed = None
        r.detail = "non-futures order — skip"
        return r

    if order["side"] not in OPENING_SIDES:
        r.passed = None
        r.detail = "SELL/COVER — reduces futures exposure, skip"
        return r

    if futures_sleeve is None:
        r.passed = False
        r.detail = "futures_sleeve.json was not loaded"
        return r

    policy = futures_sleeve.get("policy", {})
    default_pool = equity * _d(policy.get("futures_risk_resource_pct_nav", "0.2"))
    futures_pool_cny = _futures_policy_decimal(
        futures_sleeve,
        "futures_pool_cny",
        _d(policy.get("futures_risk_resource_cny", default_pool)),
    )
    initial_margin_cap_cny = _futures_policy_decimal(
        futures_sleeve,
        "initial_margin_cap_cny",
        equity * _d(policy.get("initial_margin_cap_pct_nav", "0.08")),
    )
    per_trade_planned_loss_cap_cny = _futures_policy_decimal(
        futures_sleeve,
        "per_trade_planned_loss_cap_cny",
        equity * _d(policy.get("per_trade_planned_loss_cap_pct_nav", "0.01")),
    )

    current_margin_cny = _current_futures_margin(futures_sleeve)
    initial_margin_cny = metrics["initial_margin_cny"]
    planned_loss_cny = metrics["planned_loss_cny"]
    one_limit_loss_cny = metrics["one_limit_loss_cny"]
    projected_margin_cny = current_margin_cny + initial_margin_cny

    failures: list[str] = []
    if initial_margin_cny > initial_margin_cap_cny:
        failures.append(
            f"initial margin ¥{initial_margin_cny:.2f} > cap ¥{initial_margin_cap_cny:.2f}"
        )
    if projected_margin_cny > futures_pool_cny:
        failures.append(
            f"projected futures margin ¥{projected_margin_cny:.2f} > pool ¥{futures_pool_cny:.2f}"
        )
    if planned_loss_cny > per_trade_planned_loss_cap_cny:
        failures.append(
            f"planned stop loss ¥{planned_loss_cny:.2f} > per-trade cap ¥{per_trade_planned_loss_cap_cny:.2f}"
        )
    if projected_margin_cny + planned_loss_cny > futures_pool_cny:
        failures.append(
            f"margin + planned loss ¥{projected_margin_cny + planned_loss_cny:.2f} > pool ¥{futures_pool_cny:.2f}"
        )
    if projected_margin_cny + one_limit_loss_cny > futures_pool_cny:
        failures.append(
            f"margin + one-limit adverse loss ¥{projected_margin_cny + one_limit_loss_cny:.2f} > pool ¥{futures_pool_cny:.2f}"
        )

    if failures:
        r.passed = False
        r.detail = "\n    ".join(failures)
        return r

    r.passed = True
    r.detail = (
        f"pool ¥{futures_pool_cny:.2f}; projected margin ¥{projected_margin_cny:.2f}; "
        f"planned loss ¥{planned_loss_cny:.2f}; one-limit loss ¥{one_limit_loss_cny:.2f}"
    )
    return r


def _ashare_board_key(order: dict) -> str | None:
    """Map a QMT A-share symbol to the account permission key."""
    if str(order.get("venue", "")).lower() != "qmt" or is_futures_order(order):
        return None
    if str(order.get("instrument_type", "")).strip().upper() == "CONVERTIBLE_BOND":
        return None

    symbol = str(order.get("symbol", "")).upper().strip()
    code = symbol.split(".", 1)[0]
    if symbol.endswith(".BJ"):
        return "beijing_stock_exchange"
    if code.startswith(("688", "689")):
        return "star_market"
    if code.startswith(("300", "301")):
        return "chi_next"
    return "main_board"


def check10_execution_permission(order: dict, account: dict) -> CheckResult:
    """Fail closed when a configured product or A-share board permission is absent."""
    r = CheckResult(10, "account market permission")

    if order["side"] not in OPENING_SIDES:
        r.passed = None
        r.detail = "SELL/COVER - closing exposure is not blocked by opening permission checks"
        return r

    is_qmt = str(order.get("venue", "")).lower() == "qmt" and not is_futures_order(order)
    if not is_qmt:
        r.passed = None
        r.detail = "non-QMT A-share opening order - skip"
        return r

    permissions = account.get("execution_permissions")
    if permissions is None:
        # Backward compatibility for archived account snapshots and fixtures.
        # Live account state should always carry the explicit permission map.
        r.passed = True
        r.detail = "legacy account snapshot has no execution_permissions map"
        return r

    instrument_type = str(order.get("instrument_type", "")).strip().upper()
    if instrument_type == "CONVERTIBLE_BOND":
        products = permissions.get("products")
        if not isinstance(products, dict):
            r.passed = False
            r.detail = "account execution_permissions.products is missing or invalid"
            return r
        permission = products.get("convertible_bonds")
        if permission is not True:
            state = "disabled" if permission is False else "unverified"
            r.passed = False
            r.detail = (
                "convertible_bonds product opening permission is "
                f"{state} in account.json"
            )
            return r
        r.passed = True
        r.detail = "convertible_bonds product opening permission is enabled"
        return r

    board_key = _ashare_board_key(order)
    if board_key is None:
        r.passed = False
        r.detail = "QMT opening order cannot be mapped to an A-share board permission"
        return r

    ashare_boards = permissions.get("ashare_boards")
    if not isinstance(ashare_boards, dict):
        r.passed = False
        r.detail = "account execution_permissions.ashare_boards is missing or invalid"
        return r

    permission = ashare_boards.get(board_key)
    if permission is not True:
        state = "disabled" if permission is False else "unverified"
        r.passed = False
        r.detail = f"{board_key} opening permission is {state} in account.json"
        return r

    r.passed = True
    r.detail = f"{board_key} opening permission is enabled"
    return r


def _is_terminal_or_historical_order(order: dict) -> bool:
    """Return True when a QMT close ticket is audit history, not executable work."""
    schema = str(order.get("schema", "")).strip().lower()
    if "reconciliation" in schema:
        return True

    status = str(order.get("status", "")).strip().upper()
    terminal_prefixes = (
        "FILLED",
        "WITHDRAWN",
        "SUPERSEDED",
        "CANCELED",
        "CANCELLED",
        "EXPIRED",
        "REJECTED",
        "CLOSED",
        "COMPLETED",
    )
    if status.startswith(terminal_prefixes):
        return True
    if "_RECONCILED" in status or status == "ORDER_SUCCEEDED":
        return True
    if "RECONCILIATION" in status and any(
        marker in status for marker in ("HISTORICAL", "POST_TRADE", "BROKER_FILL", "POSITION")
    ):
        return True
    if status.startswith("BROKER_POSITION_CONFIRMED_EXIT"):
        return True

    metadata = order.get("metadata")
    return (
        not status
        and isinstance(metadata, dict)
        and metadata.get("fill_finalized") is True
    )


def _parse_bj_ticket_time(value) -> datetime | None:
    """Parse the supported order decision timestamps into aware Beijing time."""
    if not isinstance(value, str) or not value.strip():
        return None

    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M BJ", "%Y-%m-%d %H:%M:%S BJ"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=BJ_TZ)
        except ValueError:
            pass

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=BJ_TZ)
    return parsed.astimezone(BJ_TZ)


def _dated_order_filename(order_path: Path) -> datetime | None:
    """Return the leading YYYY-MM-DD in a canonical order filename, if any."""
    match = re.match(r"^(\d{4}-\d{2}-\d{2})(?:_|$)", order_path.name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d").replace(tzinfo=BJ_TZ)
    except ValueError:
        return None


def _evening_research_gate_applies(order: dict, order_path: Path) -> tuple[bool, str]:
    """Detect a new-risk evening/pre-open ticket from structured issuance facts.

    Filenames and optional ``slot`` labels are only supporting signals.  The
    decision/price timestamps, next-session flag, monitoring plan and receipt
    fields are cross-checked so deleting one cosmetic label cannot bypass the
    gate.  Terminal history and risk-reducing SELL/COVER remain outside this
    full-research gate.
    """

    if (
        str(order.get("venue", "")).strip().lower() != "qmt"
        or is_futures_order(order)
        or order.get("side") not in OPENING_SIDES
    ):
        return False, "not a live A-share opening-risk ticket - skip"
    if _is_terminal_or_historical_order(order):
        return False, "terminal or historical reconciliation ticket - skip"

    metadata = order.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    decision_time = _parse_bj_ticket_time(metadata.get("decision_time_bj"))
    fact_time = _parse_bj_ticket_time(
        metadata.get("price_state_at_bj")
        or metadata.get("reference_quote_time_bj")
        or metadata.get("inquiry_fact_as_of_bj")
    )
    filename_date = _dated_order_filename(order_path)
    has_receipt_fields = any(
        metadata.get(key)
        for key in ("research_release_ref", "research_market_date", "research_run_key")
    )
    monitoring_plan = str(metadata.get("monitoring_plan", "")).strip().casefold()
    next_session = metadata.get("preopen_unattended_limit_allowed") is True

    post_effective_anchor = any(
        value is not None and value >= EVENING_SUBSTANCE_EFFECTIVE_BJ
        for value in (decision_time, fact_time, filename_date)
    )
    if not post_effective_anchor and not has_receipt_fields:
        # Absence is not evidence of age.  Only terminal/reconciliation status
        # or an explicit pre-effective time can preserve legacy treatment.
        # A filename or an old quote only describes labels/evidence, not when
        # this executable ticket was issued.  Only structured decision time
        # can prove the active order predates rollout.
        if decision_time is not None and decision_time < EVENING_SUBSTANCE_EFFECTIVE_BJ:
            return False, "explicit issuance anchors prove a pre-rollout ticket - skip"
        return True, "active opening ticket has no verifiable issuance time; fail closed"

    if decision_time is not None:
        outside_live_research_window = not (8 <= decision_time.hour < 16)
        if outside_live_research_window:
            return True, f"decision_time_bj {decision_time.isoformat()} is outside live session"
        if next_session or monitoring_plan in NIGHTLY_MONITORING_PLANS or has_receipt_fields:
            return True, "structured metadata identifies evening/next-session publication"
        return False, "post-effective intraday decision has no evening publication signal - skip"

    if next_session or monitoring_plan in NIGHTLY_MONITORING_PLANS or has_receipt_fields:
        return True, "structured metadata identifies evening/next-session publication"
    if fact_time is not None and fact_time >= EVENING_SUBSTANCE_EFFECTIVE_BJ:
        return True, "post-effective price/fact time exists but decision time is missing"
    if filename_date is not None and filename_date.date() >= EVENING_SUBSTANCE_EFFECTIVE_BJ.date():
        return True, "post-effective active ticket cannot prove an intraday decision time"
    return False, "no evening publication signal - skip"


def _verified_midday_research_chain(
    order: dict,
    repo_root: Path,
) -> tuple[bool | None, str]:
    """Verify a same-session midday phase/funnel/capital chain.

    ``None`` means the order does not claim a midday-chain exemption.  A
    claimed midday chain fails closed unless the phase has accepted the exact
    hashed funnel and capital artifacts and all lineage identifiers agree.
    """

    metadata = order.get("metadata")
    if not isinstance(metadata, dict):
        return None, "no metadata for midday research chain"
    capital_ref = metadata.get("cio_capital_competition_ref")
    if not isinstance(capital_ref, str) or not capital_ref.strip():
        return None, "no capital competition ref for midday research chain"
    capital_path, capital_error = _resolve_repo_ref(capital_ref, repo_root)
    if capital_error is not None or capital_path is None or not capital_path.is_file():
        return None, "capital competition ref does not identify a readable midday chain"
    try:
        competition = json.loads(capital_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "capital competition is not readable JSON"
    run_key = competition.get("run_key")
    if not isinstance(run_key, str) or run_key.rsplit("/", 1)[-1] != "12:00":
        return None, "capital competition is not a scheduled midday run"

    required_refs = {
        "research_phase_ref": metadata.get("research_phase_ref"),
        "research_funnel_ref": metadata.get("research_funnel_ref"),
        "cio_capital_competition_ref": capital_ref,
    }
    missing = [key for key, value in required_refs.items() if not isinstance(value, str) or not value.strip()]
    if missing:
        return False, "midday opening ticket missing research-chain bindings: " + ", ".join(missing)
    try:
        phase_path, phase_error = _resolve_repo_ref(required_refs["research_phase_ref"], repo_root)
        funnel_path, funnel_error = _resolve_repo_ref(required_refs["research_funnel_ref"], repo_root)
        if phase_error or phase_path is None or not phase_path.is_file():
            raise ValueError(phase_error or "research phase ref is not a file")
        if funnel_error or funnel_path is None or not funnel_path.is_file():
            raise ValueError(funnel_error or "research funnel ref is not a file")

        from research_phase import load_state as load_research_phase_state
        from validate_research_funnel import validate_funnel
        from validate_cio_capital_competition import validate_competition

        phase = load_research_phase_state(phase_path, root=repo_root)
        if phase.get("current_phase") != "FINAL_RELEASE_READY":
            raise ValueError("midday research phase has not accepted capital comparison")
        acceptance = phase.get("capital_acceptance")
        if not isinstance(acceptance, dict):
            raise ValueError("midday research phase lacks capital acceptance")
        if acceptance.get("funnel", {}).get("ref") != _repo_relative_ref(funnel_path, repo_root):
            raise ValueError("midday funnel differs from phase-accepted artifact")
        if acceptance.get("competition", {}).get("ref") != _repo_relative_ref(capital_path, repo_root):
            raise ValueError("midday capital competition differs from phase-accepted artifact")

        funnel = json.loads(funnel_path.read_text(encoding="utf-8"))
        expected = {
            "run_key": phase.get("run_key"),
            "run_instance_id": phase.get("run_instance_id"),
            "input_revision": phase.get("input_revision"),
            "market_date": phase.get("market_date"),
        }
        for field, value in expected.items():
            if funnel.get(field) != value or competition.get(field) != value:
                raise ValueError(f"midday research-chain {field} mismatch")
        if run_key != phase.get("run_key"):
            raise ValueError("midday run_key differs from phase state")
        if validate_funnel(funnel_path, root=repo_root).get("status") != "PASS":
            raise ValueError("midday research funnel no longer validates")
        if validate_competition(capital_path, root=repo_root).get("status") != "PASS":
            raise ValueError("midday capital competition no longer validates")

        market_date = datetime.strptime(phase["market_date"], "%Y-%m-%d").date()
        price_time = _parse_bj_ticket_time(
            metadata.get("price_state_at_bj")
            or metadata.get("reference_quote_time_bj")
            or metadata.get("inquiry_fact_as_of_bj")
        )
        if price_time is None or price_time.date() != market_date:
            raise ValueError("midday ticket price/fact timestamp must use its market date")
        execution_date = metadata.get("execution_date")
        if execution_date != market_date.isoformat():
            raise ValueError("midday ticket execution_date must equal its market date")
        if metadata.get("preopen_unattended_limit_allowed") is True:
            raise ValueError("midday chain cannot authorize a next-session unattended ticket")
        submit_end = _parse_bj_ticket_time(metadata.get("submit_window_end_bj"))
        if (
            submit_end is None
            or submit_end.date() != market_date
            or submit_end.time() > datetime.strptime("15:00", "%H:%M").time()
        ):
            raise ValueError("midday ticket must expire its submission window by same-day close")
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, KeyError) as exc:
        return False, f"midday research-chain verification failed: {exc}"
    return True, f"verified midday research chain binds run_key={run_key}"


def check12_evening_research_substance(
    order: dict,
    order_path: Path,
    repo_root: Path = REPO_ROOT,
) -> CheckResult:
    """Require a current, revalidated research receipt before new nightly risk."""

    r = CheckResult(12, "evening research substance receipt")
    metadata = order.get("metadata")
    if (
        order.get("side") in {"SELL", "COVER"}
        and isinstance(metadata, dict)
        and metadata.get("emergency_derisk") is True
    ):
        required_values = {
            "emergency_derisk_scope": "LOCAL_RISK_REDUCTION",
            "does_not_claim_evening_completion": True,
        }
        for field, expected in required_values.items():
            if metadata.get(field) != expected:
                r.passed = False
                r.detail = f"emergency derisk requires metadata.{field}={expected!r}"
                return r
        trigger_path, trigger_error = _resolve_repo_ref(
            metadata.get("risk_trigger_ref"), repo_root
        )
        if trigger_error is not None or trigger_path is None or not trigger_path.is_file():
            r.passed = False
            r.detail = "emergency derisk requires an existing repository risk_trigger_ref"
            return r
        reason = metadata.get("risk_reduction_reason")
        if not isinstance(reason, str) or len(reason.strip()) < 12:
            r.passed = False
            r.detail = "emergency derisk requires a specific risk_reduction_reason"
            return r
        r.passed = True
        r.detail = "local emergency risk reduction only; no complete-evening claim"
        return r
    midday_verified, midday_detail = _verified_midday_research_chain(order, repo_root)
    if midday_verified is True:
        r.passed = None
        r.detail = midday_detail + "; evening receipt not applicable"
        return r
    if midday_verified is False:
        r.passed = False
        r.detail = midday_detail
        return r
    applies, boundary = _evening_research_gate_applies(order, order_path)
    if not applies:
        r.passed = None
        r.detail = boundary
        return r
    if not isinstance(metadata, dict):
        r.passed = False
        r.detail = "evening opening ticket requires metadata object"
        return r
    required = ("research_release_ref", "research_market_date", "research_run_key")
    missing = [key for key in required if not isinstance(metadata.get(key), str) or not metadata[key].strip()]
    if missing:
        r.passed = False
        r.detail = "evening opening ticket missing receipt bindings: " + ", ".join(missing)
        return r
    receipt_path, ref_error = _resolve_repo_ref(metadata["research_release_ref"], repo_root)
    if ref_error is not None or receipt_path is None:
        r.passed = False
        r.detail = ref_error or "research receipt ref is invalid"
        return r
    try:
        from validate_evening_release import verify_research_receipt

        report = verify_research_receipt(
            receipt_path,
            root=repo_root,
            expected_market_date=metadata["research_market_date"],
            expected_run_key=metadata["research_run_key"],
        )
    except (OSError, ValueError, KeyError) as exc:
        r.passed = False
        r.detail = f"research receipt verification failed: {exc}"
        return r
    price_time = _parse_bj_ticket_time(
        metadata.get("price_state_at_bj")
        or metadata.get("reference_quote_time_bj")
        or metadata.get("inquiry_fact_as_of_bj")
    )
    if price_time is None:
        r.passed = False
        r.detail = "evening opening ticket requires a parseable price/fact timestamp"
        return r
    try:
        research_date = datetime.strptime(report["market_date"], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        r.passed = False
        r.detail = "research receipt market_date is not ISO YYYY-MM-DD"
        return r
    price_date = price_time.date()
    if price_date > research_date:
        r.passed = False
        r.detail = "ticket price/fact date cannot be after research market_date"
        return r
    if price_date < research_date:
        price_trading_date = metadata.get("price_trading_date")
        calendar_ref = metadata.get("trade_calendar_ref")
        if price_trading_date != price_date.isoformat():
            r.passed = False
            r.detail = "weekend/holiday price anchor requires exact price_trading_date"
            return r
        calendar_path, calendar_error = _resolve_repo_ref(calendar_ref, repo_root)
        if calendar_error is not None or calendar_path is None or not calendar_path.is_file():
            r.passed = False
            r.detail = "weekend/holiday price anchor requires an existing trade_calendar_ref"
            return r
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            manifest = {
                item.get("ref"): item.get("sha256")
                for item in receipt.get("dependency_manifest", [])
                if isinstance(item, dict)
            }
            calendar_repo_ref = _repo_relative_ref(calendar_path, repo_root)
            if calendar_repo_ref not in manifest:
                raise ValueError("trade calendar is not hashed by the research receipt")
            current_calendar_hash = __import__("hashlib").sha256(calendar_path.read_bytes()).hexdigest()
            if manifest[calendar_repo_ref] != current_calendar_hash:
                raise ValueError("trade calendar hash differs from the research receipt")
            calendar = json.loads(calendar_path.read_text(encoding="utf-8"))
            sessions = calendar.get("sessions")
            if not isinstance(sessions, list):
                raise ValueError("trade calendar sessions must be an array")
            by_date = {
                str(item.get("cal_date") or item.get("date")): item.get("is_open")
                for item in sessions if isinstance(item, dict)
            }
            cursor = price_date
            while cursor <= research_date:
                key = cursor.isoformat()
                if key not in by_date:
                    raise ValueError(f"trade calendar lacks {key}")
                should_open = cursor == price_date
                actual_open = by_date[key] in (True, 1, "1", "true", "True")
                if actual_open is not should_open:
                    expected = "open" if should_open else "closed"
                    raise ValueError(f"trade calendar must mark {key} {expected}")
                cursor += timedelta(days=1)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            r.passed = False
            r.detail = f"weekend/holiday price-calendar verification failed: {exc}"
            return r
    r.passed = True
    r.detail = (
        f"current research receipt {metadata['research_release_ref']} binds "
        f"market_date={report['market_date']} run_key={report['run_key']}"
    )
    return r


def _exact_inquiry_gate_applies(order: dict, order_path: Path) -> tuple[bool, str]:
    """Apply the rollout only to live QMT BUY/ADD-equivalent tickets.

    The immutable rollout boundary is 2026-08-29 00:00 BJ.  A ticket is
    post-boundary when either its canonical filename date or its structured
    decision time reaches that boundary.  Undated active QMT BUY tickets fail
    closed because they cannot prove that they are historical.  Terminal and
    reconciliation tickets remain audit history and are never retrofitted.
    """
    if (
        str(order.get("venue", "")).strip().lower() != "qmt"
        or is_futures_order(order)
        or order.get("side") != "BUY"
    ):
        return False, "not a live QMT BUY/ADD-equivalent ticket - skip"

    if _is_terminal_or_historical_order(order):
        return False, "terminal or historical reconciliation ticket - skip"

    metadata = order.get("metadata")
    decision_time = _parse_bj_ticket_time(
        metadata.get("decision_time_bj") if isinstance(metadata, dict) else None
    )
    filename_time = _dated_order_filename(order_path)

    if filename_time is not None and filename_time >= EXACT_INQUIRY_EFFECTIVE_BJ:
        return True, f"order filename date {filename_time.date()} is in contract era"
    if decision_time is not None and decision_time >= EXACT_INQUIRY_EFFECTIVE_BJ:
        return True, f"decision_time_bj {decision_time.isoformat()} is in contract era"
    if filename_time is not None and decision_time is not None:
        return False, (
            "pre-effective legacy ticket "
            f"(filename={filename_time.date()}, decision={decision_time.isoformat()}) - skip"
        )

    return True, (
        "active QMT BUY/ADD-equivalent ticket cannot prove both pre-effective "
        "filename and decision-time anchors; exact inquiry contract required"
    )


def _risk_envelope_contract_required(order: dict, order_path: Path) -> bool:
    """Return True when an active ticket must use the range-based V2 contract.

    Tickets issued before the V2 rollout may keep their exact V1 contract for
    historical compatibility.  Missing issuance anchors cannot prove that a
    live ticket predates the rollout, so they fail closed into V2.
    """

    metadata = order.get("metadata")
    decision_time = _parse_bj_ticket_time(
        metadata.get("decision_time_bj") if isinstance(metadata, dict) else None
    )
    filename_time = _dated_order_filename(order_path)
    anchors = [value for value in (decision_time, filename_time) if value is not None]
    if not anchors:
        return True
    return any(value >= RISK_ENVELOPE_EFFECTIVE_BJ for value in anchors)


def _repo_relative_ref(path: Path, repo_root: Path) -> str:
    """Return one stable POSIX order reference for contract comparison."""
    resolved = path.resolve()
    root = repo_root.resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved.as_posix()


def _resolve_repo_ref(raw_ref, repo_root: Path) -> tuple[Path | None, str | None]:
    """Resolve a repository-relative evidence ref without allowing escape."""
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        return None, "exact inquiry artifact ref must be a non-empty string"
    candidate = Path(raw_ref.strip())
    if candidate.is_absolute():
        return None, "exact inquiry artifact ref must be repository-relative"

    root = repo_root.resolve()
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return None, "exact inquiry artifact ref escapes repository root"
    return resolved, None


def _contract_decimal(value, field: str) -> Decimal:
    """Parse one finite contract number without accepting booleans."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a finite number")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not parsed.is_finite():
        raise ValueError(f"{field} must be a finite number")
    return parsed


def _normalize_target_list(raw_targets, source: str) -> list[dict[str, Decimal]]:
    """Validate and normalize exact target price/quantity pairs."""
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ValueError(f"{source} targets must be a non-empty array")

    normalized: list[dict[str, Decimal]] = []
    for index, target in enumerate(raw_targets):
        if not isinstance(target, dict) or set(target) != {"price", "shares"}:
            raise ValueError(
                f"{source} targets[{index}] must contain exactly price and shares"
            )
        price = _contract_decimal(target.get("price"), f"{source} targets[{index}].price")
        shares = _contract_decimal(
            target.get("shares"), f"{source} targets[{index}].shares"
        )
        if price <= 0:
            raise ValueError(f"{source} targets[{index}].price must be > 0")
        if shares <= 0 or shares != shares.to_integral_value():
            raise ValueError(
                f"{source} targets[{index}].shares must be a positive whole quantity"
            )
        normalized.append({"price": price, "shares": shares})
    return normalized


def _order_targets(order: dict) -> list[dict[str, Decimal]]:
    """Extract every explicit target price and target quantity from the order."""
    metadata = order.get("metadata")
    if not isinstance(metadata, dict):
        raise ValueError("order metadata must be an object for exact inquiry matching")

    explicit_targets = metadata.get("targets")
    explicit = (
        _normalize_target_list(explicit_targets, "order metadata")
        if explicit_targets is not None
        else None
    )

    ordinal = {
        "first": 1,
        "second": 2,
        "third": 3,
        "fourth": 4,
        "fifth": 5,
    }
    legacy_rows: list[tuple[int, str, dict[str, Decimal]]] = []
    for key in metadata:
        match = re.match(r"^(.+)_target_price$", str(key))
        if match is None:
            continue
        prefix = match.group(1)
        shares_key = f"{prefix}_target_shares"
        if shares_key not in metadata:
            raise ValueError(f"order target {key} is missing paired {shares_key}")
        row = _normalize_target_list(
            [{"price": metadata[key], "shares": metadata[shares_key]}],
            f"order metadata {prefix}_target",
        )[0]
        legacy_rows.append((ordinal.get(prefix, 100), prefix, row))
    legacy_rows.sort(key=lambda item: (item[0], item[1]))
    legacy = [row for _, _, row in legacy_rows]

    if "take_profit_price" in order:
        if "take_profit_shares" not in order:
            raise ValueError(
                "order take_profit_price is missing paired take_profit_shares"
            )
        take_profit = _normalize_target_list(
            [
                {
                    "price": order["take_profit_price"],
                    "shares": order["take_profit_shares"],
                }
            ],
            "order take_profit",
        )
        legacy.extend(take_profit)

    if explicit is not None and legacy and explicit != legacy:
        raise ValueError("order metadata.targets conflicts with legacy target fields")
    targets = explicit if explicit is not None else legacy
    if not targets:
        raise ValueError("order must declare every target price and target quantity")
    return targets


def _extract_exact_inquiry_contract(artifact_path: Path) -> dict:
    """Extract exactly one sentinel-delimited JSON contract from Markdown."""
    try:
        text = artifact_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read exact inquiry artifact: {exc}") from exc

    begin_count = text.count(EXACT_INQUIRY_CONTRACT_BEGIN)
    end_count = text.count(EXACT_INQUIRY_CONTRACT_END)
    if begin_count != 1 or end_count != 1:
        raise ValueError(
            "exact inquiry artifact must contain exactly one V1 contract block "
            f"(begin={begin_count}, end={end_count})"
        )

    begin_index = text.index(EXACT_INQUIRY_CONTRACT_BEGIN) + len(
        EXACT_INQUIRY_CONTRACT_BEGIN
    )
    end_index = text.index(EXACT_INQUIRY_CONTRACT_END)
    if end_index <= begin_index:
        raise ValueError("exact inquiry contract end marker precedes begin marker")
    payload = text[begin_index:end_index].strip()
    try:
        contract = json.loads(payload, parse_float=Decimal, parse_int=Decimal)
    except (json.JSONDecodeError, InvalidOperation) as exc:
        raise ValueError(f"exact inquiry contract JSON is invalid: {exc}") from exc
    if not isinstance(contract, dict):
        raise ValueError("exact inquiry contract JSON must be an object")
    return contract


def _extract_risk_envelope_contract(artifact_path: Path) -> dict:
    """Extract exactly one range-based V2 inquiry contract from Markdown."""

    try:
        text = artifact_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read inquiry risk-envelope artifact: {exc}") from exc

    begin_count = text.count(RISK_ENVELOPE_CONTRACT_BEGIN)
    end_count = text.count(RISK_ENVELOPE_CONTRACT_END)
    if begin_count != 1 or end_count != 1:
        raise ValueError(
            "inquiry risk-envelope artifact must contain exactly one V2 contract block "
            f"(begin={begin_count}, end={end_count})"
        )
    # Two machine contracts in one memo are ambiguous even if one happens to
    # match the current order.
    if EXACT_INQUIRY_CONTRACT_BEGIN in text or EXACT_INQUIRY_CONTRACT_END in text:
        raise ValueError("inquiry artifact cannot mix V1 exact and V2 envelope contracts")

    begin_index = text.index(RISK_ENVELOPE_CONTRACT_BEGIN) + len(
        RISK_ENVELOPE_CONTRACT_BEGIN
    )
    end_index = text.index(RISK_ENVELOPE_CONTRACT_END)
    if end_index <= begin_index:
        raise ValueError("inquiry risk-envelope contract end marker precedes begin marker")
    payload = text[begin_index:end_index].strip()
    try:
        contract = json.loads(payload, parse_float=Decimal, parse_int=Decimal)
    except (json.JSONDecodeError, InvalidOperation) as exc:
        raise ValueError(f"inquiry risk-envelope contract JSON is invalid: {exc}") from exc
    if not isinstance(contract, dict):
        raise ValueError("inquiry risk-envelope contract JSON must be an object")
    return contract


def _validate_risk_envelope_contract(
    contract: dict,
    order: dict,
    *,
    inquiry_ref: str,
) -> tuple[bool, str]:
    """Validate one BUY ticket against a single-round inquiry risk envelope."""

    missing = sorted(RISK_ENVELOPE_CONTRACT_FIELDS - set(contract))
    if missing:
        return False, "inquiry risk-envelope contract missing fields: " + ", ".join(missing)
    unexpected = sorted(set(contract) - RISK_ENVELOPE_CONTRACT_FIELDS)
    if unexpected:
        return False, "inquiry risk-envelope contract has unexpected fields: " + ", ".join(unexpected)
    if contract.get("schema") != RISK_ENVELOPE_CONTRACT_SCHEMA:
        return False, (
            f"contract schema mismatch: {contract.get('schema')!r} != "
            f"{RISK_ENVELOPE_CONTRACT_SCHEMA!r}"
        )
    if contract.get("role") != "inquiry-team":
        return False, "contract role must be exactly 'inquiry-team'"
    for field in ("symbol", "side"):
        if contract.get(field) != order.get(field):
            return False, (
                f"contract {field} mismatch: {contract.get(field)!r} != "
                f"order {order.get(field)!r}"
            )

    metadata = order.get("metadata")
    if not isinstance(metadata, dict):
        return False, "inquiry risk-envelope gate requires order metadata object"
    if "limit_price" not in metadata:
        return False, "order metadata.limit_price is required for inquiry envelope matching"

    try:
        order_shares = _contract_decimal(order.get("shares"), "order shares")
        max_shares = _contract_decimal(contract.get("max_shares"), "contract max_shares")
        order_limit = _contract_decimal(metadata.get("limit_price"), "order limit_price")
        estimated_fill = _contract_decimal(
            order.get("estimated_fill_price"), "order estimated_fill_price"
        )
    except ValueError as exc:
        return False, str(exc)
    if order_shares <= 0 or order_shares != order_shares.to_integral_value():
        return False, "order shares must be a positive whole quantity"
    if max_shares <= 0 or max_shares != max_shares.to_integral_value():
        return False, "contract max_shares must be a positive whole quantity"
    if order_shares > max_shares:
        return False, f"order shares {order_shares} exceed contract max_shares {max_shares}"
    if order_limit != estimated_fill:
        return False, (
            f"order limit_price {order_limit} != estimated_fill_price {estimated_fill}"
        )

    price_range = contract.get("price_range")
    expected_range_fields = {"min", "max", "more_favorable_allowed"}
    if not isinstance(price_range, dict) or set(price_range) != expected_range_fields:
        return False, (
            "contract price_range must contain exactly min, max, "
            "more_favorable_allowed"
        )
    if price_range.get("more_favorable_allowed") is not True:
        return False, "contract price_range.more_favorable_allowed must be true"
    try:
        price_min = _contract_decimal(price_range.get("min"), "contract price_range.min")
        price_max = _contract_decimal(price_range.get("max"), "contract price_range.max")
    except ValueError as exc:
        return False, str(exc)
    if price_min <= 0 or price_max <= 0 or price_min > price_max:
        return False, "contract price_range must satisfy 0 < min <= max"
    # Check 0 currently governs BUY/ADD tickets.  A lower limit is economically
    # more favorable and remains covered; any price above the reviewed maximum
    # is outside the risk envelope.
    if order_limit > price_max:
        return False, (
            f"order limit_price {order_limit} exceeds contract price_range.max {price_max}"
        )
    price_coverage = (
        f"within [{price_min}, {price_max}]"
        if order_limit >= price_min
        else f"more favorable than reviewed minimum {price_min}"
    )

    stop_plan = contract.get("stop_plan")
    if not isinstance(stop_plan, dict) or set(stop_plan) != {"type", "price"}:
        return False, "contract stop_plan must contain exactly type and price"
    if stop_plan.get("type") != "fixed_price":
        return False, "contract stop_plan.type must be 'fixed_price'"
    try:
        contract_stop = _contract_decimal(stop_plan.get("price"), "contract stop_plan.price")
        order_stop = _contract_decimal(order.get("stop_price"), "order stop_price")
    except ValueError as exc:
        return False, str(exc)
    if contract_stop != order_stop:
        return False, (
            f"contract stop plan mismatch: {contract_stop} != order {order_stop}"
        )

    target_plan = contract.get("target_plan")
    target_plan_fields = {"type", "prices", "allocation_rule"}
    if not isinstance(target_plan, dict) or set(target_plan) != target_plan_fields:
        return False, (
            "contract target_plan must contain exactly type, prices, allocation_rule"
        )
    if target_plan.get("type") != "fixed_price_ladder":
        return False, "contract target_plan.type must be 'fixed_price_ladder'"
    if target_plan.get("allocation_rule") != "positive_partition_total_order_shares":
        return False, (
            "contract target_plan.allocation_rule must be "
            "'positive_partition_total_order_shares'"
        )
    raw_prices = target_plan.get("prices")
    if not isinstance(raw_prices, list) or not raw_prices:
        return False, "contract target_plan.prices must be a non-empty array"
    try:
        contract_prices = [
            _contract_decimal(value, f"contract target_plan.prices[{index}]")
            for index, value in enumerate(raw_prices)
        ]
        order_targets = _order_targets(order)
    except ValueError as exc:
        return False, str(exc)
    if any(price <= 0 for price in contract_prices):
        return False, "contract target_plan prices must all be > 0"
    if len(set(contract_prices)) != len(contract_prices):
        return False, "contract target_plan prices must be unique"
    order_prices = [target["price"] for target in order_targets]
    if contract_prices != order_prices:
        return False, (
            f"contract target plan mismatch: {contract_prices} != order {order_prices}"
        )
    target_total = sum((target["shares"] for target in order_targets), Decimal("0"))
    if target_total != order_shares:
        return False, (
            f"order target shares total {target_total} != order shares {order_shares}"
        )

    fact_as_of = metadata.get(
        "inquiry_fact_as_of_bj", metadata.get("reference_quote_time_bj")
    )
    if not isinstance(fact_as_of, str) or not fact_as_of.strip():
        return False, (
            "order metadata requires non-empty inquiry_fact_as_of_bj or "
            "reference_quote_time_bj"
        )
    if contract.get("fact_as_of") != fact_as_of:
        return False, (
            f"contract fact_as_of mismatch: {contract.get('fact_as_of')!r} != "
            f"order {fact_as_of!r}"
        )

    return True, (
        f"{inquiry_ref} covers BUY risk envelope: price {order_limit} {price_coverage}; "
        f"shares {order_shares}<={max_shares}; fixed stop and "
        f"{len(order_targets)} target levels verified"
    )


def check0_exact_ticket_inquiry(
    order: dict,
    order_path: Path,
    repo_root: Path = REPO_ROOT,
) -> CheckResult:
    """Fail closed unless one inquiry memo covers the ticket's risk envelope."""
    r = CheckResult(0, "inquiry risk-envelope contract")
    applies, boundary_detail = _exact_inquiry_gate_applies(order, order_path)
    metadata = order.get("metadata")
    explicit_inquiry_ref = order.get("inquiry_ref") or (
        metadata.get("inquiry_risk_envelope_ref")
        or metadata.get("current_exact_ticket_inquiry_ref")
        if isinstance(metadata, dict)
        else None
    )
    if not applies and not explicit_inquiry_ref:
        r.passed = None
        r.detail = boundary_detail
        return r

    if not isinstance(metadata, dict):
        r.passed = False
        r.detail = "inquiry risk-envelope gate requires order metadata object"
        return r

    envelope_ref = metadata.get("inquiry_risk_envelope_ref")
    current_ref = metadata.get("current_exact_ticket_inquiry_ref")
    ordinary_ref = order.get("inquiry_ref")
    supplied_refs = [
        str(value).strip()
        for value in (envelope_ref, current_ref, ordinary_ref)
        if isinstance(value, str) and value.strip()
    ]
    if len(set(supplied_refs)) > 1:
        r.passed = False
        r.detail = (
            "ambiguous inquiry refs: metadata.inquiry_risk_envelope_ref, "
            "metadata.current_exact_ticket_inquiry_ref and top-level inquiry_ref "
            "must identify the same artifact"
        )
        return r
    inquiry_ref = envelope_ref or current_ref or ordinary_ref
    artifact_path, ref_error = _resolve_repo_ref(inquiry_ref, repo_root)
    if ref_error is not None or artifact_path is None:
        r.passed = False
        r.detail = ref_error or "inquiry artifact ref is invalid"
        return r
    if not artifact_path.is_file():
        r.passed = False
        r.detail = f"inquiry artifact file does not exist: {inquiry_ref}"
        return r

    v2_required = _risk_envelope_contract_required(order, order_path)
    try:
        artifact_text = artifact_path.read_text(encoding="utf-8")
        has_v2 = RISK_ENVELOPE_CONTRACT_BEGIN in artifact_text
        if v2_required and not has_v2:
            raise ValueError(
                "tickets issued on or after 2026-09-14 require one V2 inquiry "
                "risk-envelope contract; exact-price V1 is no longer sufficient"
            )
        if has_v2:
            contract = _extract_risk_envelope_contract(artifact_path)
            passed, detail = _validate_risk_envelope_contract(
                contract,
                order,
                inquiry_ref=str(inquiry_ref),
            )
            r.passed = passed
            r.detail = detail
            return r
        contract = _extract_exact_inquiry_contract(artifact_path)
    except (OSError, UnicodeError, ValueError) as exc:
        r.passed = False
        r.detail = str(exc)
        return r

    missing = sorted(EXACT_INQUIRY_CONTRACT_FIELDS - set(contract))
    if missing:
        r.passed = False
        r.detail = "exact inquiry contract missing fields: " + ", ".join(missing)
        return r

    if contract.get("schema") != EXACT_INQUIRY_CONTRACT_SCHEMA:
        r.passed = False
        r.detail = (
            f"contract schema mismatch: {contract.get('schema')!r} != "
            f"{EXACT_INQUIRY_CONTRACT_SCHEMA!r}"
        )
        return r
    if contract.get("role") != "inquiry-team":
        r.passed = False
        r.detail = "contract role must be exactly 'inquiry-team'"
        return r

    for field in ("symbol", "side"):
        if contract.get(field) != order.get(field):
            r.passed = False
            r.detail = (
                f"contract {field} mismatch: {contract.get(field)!r} != "
                f"order {order.get(field)!r}"
            )
            return r

    try:
        contract_shares = _contract_decimal(contract.get("shares"), "contract shares")
        order_shares = _contract_decimal(order.get("shares"), "order shares")
    except ValueError as exc:
        r.passed = False
        r.detail = str(exc)
        return r
    if (
        contract_shares <= 0
        or contract_shares != contract_shares.to_integral_value()
        or contract_shares != order_shares
    ):
        r.passed = False
        r.detail = f"contract shares mismatch: {contract_shares} != order {order_shares}"
        return r

    if "limit_price" not in metadata:
        r.passed = False
        r.detail = "order metadata.limit_price is required for exact inquiry matching"
        return r
    try:
        contract_limit = _contract_decimal(
            contract.get("limit_price"), "contract limit_price"
        )
        order_limit = _contract_decimal(metadata.get("limit_price"), "order limit_price")
        estimated_fill = _contract_decimal(
            order.get("estimated_fill_price"), "order estimated_fill_price"
        )
    except ValueError as exc:
        r.passed = False
        r.detail = str(exc)
        return r
    if order_limit != estimated_fill:
        r.passed = False
        r.detail = (
            f"order limit_price {order_limit} != estimated_fill_price {estimated_fill}"
        )
        return r
    if contract_limit != order_limit:
        r.passed = False
        r.detail = f"contract limit_price mismatch: {contract_limit} != order {order_limit}"
        return r

    try:
        contract_stop = _contract_decimal(
            contract.get("stop_price"), "contract stop_price"
        )
        order_stop = _contract_decimal(order.get("stop_price"), "order stop_price")
    except ValueError as exc:
        r.passed = False
        r.detail = str(exc)
        return r
    if contract_stop != order_stop:
        r.passed = False
        r.detail = f"contract stop_price mismatch: {contract_stop} != order {order_stop}"
        return r

    try:
        contract_targets = _normalize_target_list(contract.get("targets"), "contract")
        order_targets = _order_targets(order)
    except ValueError as exc:
        r.passed = False
        r.detail = str(exc)
        return r
    if contract_targets != order_targets:
        r.passed = False
        r.detail = (
            f"contract targets mismatch: {contract_targets} != order {order_targets}"
        )
        return r

    expected_order_ref = _repo_relative_ref(order_path, repo_root)
    if contract.get("order_ref") != expected_order_ref:
        r.passed = False
        r.detail = (
            f"contract order_ref mismatch: {contract.get('order_ref')!r} != "
            f"current order {expected_order_ref!r}"
        )
        return r

    fact_as_of = metadata.get(
        "inquiry_fact_as_of_bj", metadata.get("reference_quote_time_bj")
    )
    if not isinstance(fact_as_of, str) or not fact_as_of.strip():
        r.passed = False
        r.detail = (
            "order metadata requires non-empty inquiry_fact_as_of_bj or "
            "reference_quote_time_bj"
        )
        return r
    if contract.get("fact_as_of") != fact_as_of:
        r.passed = False
        r.detail = (
            f"contract fact_as_of mismatch: {contract.get('fact_as_of')!r} != "
            f"order {fact_as_of!r}"
        )
        return r

    r.passed = True
    r.detail = (
        f"{inquiry_ref} exactly matches {expected_order_ref}; "
        f"symbol/side/shares/limit/stop/{len(order_targets)} targets/fact time/role verified"
    )
    return r


def _nonnegative_integer_shares(value) -> Decimal | None:
    """Parse an A-share quantity, returning None for invalid/non-whole values."""
    try:
        shares = _d(value)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not shares.is_finite() or shares < 0 or shares != shares.to_integral_value():
        return None
    return shares


def _current_symbol_shares(positions: list[dict], symbol: str) -> Decimal | None:
    """Sum canonical position shares for one symbol; fail closed on bad state."""
    total = Decimal("0")
    normalized_symbol = symbol.strip().upper()
    for position in positions:
        if str(position.get("symbol", "")).strip().upper() != normalized_symbol:
            continue
        shares = _nonnegative_integer_shares(position.get("shares"))
        if shares is None:
            return None
        total += shares
    return total


def _non_submittable_close_status(order: dict) -> str | None:
    """Return the explicit suspension/withdrawal reason for a close ticket."""
    status = str(order.get("status", "")).strip()
    normalized = status.upper().replace("-", "_").replace(" ", "_")
    blocked_markers = (
        "SUSPENDED",
        "WITHDRAWN",
        "REVOKED",
        "DO_NOT_SUBMIT",
        "暂停",
        "撤回",
    )
    if status and any(marker in normalized for marker in blocked_markers):
        return f"order lifecycle status is non-submittable ({status})"

    metadata = order.get("metadata")
    if isinstance(metadata, dict) and "submission_suspended" in metadata:
        suspended = metadata.get("submission_suspended")
        if suspended is True:
            return "metadata.submission_suspended=true"
        if suspended is not False:
            return "metadata.submission_suspended must be boolean when present"
    return None


def _effective_internal_sellable_shares(
    position: dict, as_of_bj: datetime | None = None
) -> Decimal | None:
    """Read-only T+1 day-roll projection for internal-ledger unlock records."""
    base = _nonnegative_integer_shares(position.get("sellable_shares_today"))
    if base is None:
        return None
    effective = base
    as_of = as_of_bj or datetime.now(timezone(timedelta(hours=8)))
    for unlock in position.get("internal_t1_unlocks") or []:
        if not isinstance(unlock, dict):
            return None
        qty = _nonnegative_integer_shares(unlock.get("qty"))
        try:
            sellable_on = datetime.strptime(
                str(unlock.get("sellable_on") or ""), "%Y-%m-%d"
            ).date()
        except ValueError:
            return None
        if qty is None:
            return None
        if sellable_on <= as_of.date():
            effective += qty
    return effective


def _explicit_conflict_count(value) -> int | None:
    """Normalize an explicitly supplied order/fill conflict count.

    ``None`` means the supplied value is unknown or malformed. Lists are
    counted directly so a caller may preserve the broker-visible records
    instead of collapsing them to a number.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict):
        return len(value)
    shares = _nonnegative_integer_shares(value)
    return int(shares) if shares is not None else None


def _ordinary_execution_conflict(order: dict, reconciliation) -> str | None:
    """Return a hard-block reason for known ordinary-order/fill conflicts.

    Cloud conditions are deliberately excluded.  New tickets may use the
    independent ``metadata.ordinary_order_reconciliation`` object.  The
    legacy ``ordinary_open_sell_orders`` field nested in the cloud-condition
    object remains readable so existing tickets do not lose a known hard
    conflict during migration.
    """
    metadata = order.get("metadata")
    if not isinstance(metadata, dict):
        return None

    ordinary = metadata.get("ordinary_order_reconciliation")
    if ordinary is not None and not isinstance(ordinary, dict):
        return "metadata.ordinary_order_reconciliation must be an object when present"
    sources: list[tuple[str, dict]] = []
    if isinstance(ordinary, dict):
        sources.append(("metadata.ordinary_order_reconciliation", ordinary))
    if isinstance(reconciliation, dict):
        sources.append(("metadata.broker_condition_reconciliation", reconciliation))
    sources.append(("metadata", metadata))

    status_markers = ("PENDING", "UNKNOWN", "UNCONFIRMED", "UNRESOLVED", "待", "未知")
    if isinstance(ordinary, dict):
        status = ordinary.get("confirmation_status", ordinary.get("status"))
        if status is not None:
            if not isinstance(status, str) or not status.strip():
                return "ordinary-order reconciliation status is explicitly unknown"
            normalized = status.strip().upper().replace("-", "_").replace(" ", "_")
            if any(marker in normalized for marker in status_markers):
                return f"ordinary-order reconciliation is unresolved ({status})"

    for field in ("ordinary_open_sell_orders", "ordinary_open_sell_order_count"):
        for source_name, source in sources:
            if field not in source:
                continue
            count = _explicit_conflict_count(source.get(field))
            if count is None:
                return f"{source_name}.{field} is explicitly unknown or invalid"
            if count > 0:
                return f"{source_name}.{field} reports {count} ordinary open sell order(s)"
            break

    for field in ("ordinary_open_sell_shares", "ordinary_possible_sell_shares"):
        for source_name, source in sources:
            if field not in source:
                continue
            shares = _nonnegative_integer_shares(source.get(field))
            if shares is None:
                return f"{source_name}.{field} is explicitly unknown or invalid"
            if shares > 0:
                return f"{source_name}.{field} reports {shares} ordinary open sell shares"
            break

    for field in (
        "unprocessed_fill_reports",
        "pending_fill_reports",
        "unbooked_fills",
        "unsettled_fills",
    ):
        for source_name, source in sources:
            if field not in source:
                continue
            count = _explicit_conflict_count(source.get(field))
            if count is None:
                return f"{source_name}.{field} is explicitly unknown or invalid"
            if count > 0:
                return f"{source_name}.{field} reports {count} unprocessed fill(s)"
            break
    return None


def _cloud_condition_warning(reconciliation) -> str:
    """Render cloud-condition facts verbatim as a non-blocking warning."""
    if reconciliation is None:
        supplied = "MISSING"
    else:
        try:
            supplied = json.dumps(
                reconciliation,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError):
            supplied = repr(reconciliation)
    return (
        "WARNING_ONLY: broker cloud conditions may duplicate/freeze a manual sell; "
        "missing, unknown, active, pending-cancel, or unconfirmed cloud status does not "
        "block risk_gate/ARMED/MATCHED. Colin does not need to reply in real time. "
        f"broker_condition_reconciliation_as_supplied={supplied}"
    )


def check11_broker_condition_overlap(
    order: dict,
    positions: list[dict],
    *,
    as_of_bj: datetime | None = None,
) -> CheckResult:
    """Hard-gate close quantity/ordinary conflicts; warn on cloud conditions."""
    r = CheckResult(11, "close quantity / ordinary conflicts; cloud warning")

    if (
        str(order.get("venue", "")).lower() != "qmt"
        or is_futures_order(order)
        or order["side"] not in {"SELL", "COVER"}
    ):
        r.passed = None
        r.detail = "not an active QMT A-share SELL/COVER ticket - skip"
        return r

    metadata = order.get("metadata")
    reconciliation = (
        metadata.get("broker_condition_reconciliation")
        if isinstance(metadata, dict)
        else None
    )
    cloud_warning = _cloud_condition_warning(reconciliation)

    non_submittable_reason = _non_submittable_close_status(order)
    if non_submittable_reason is not None:
        r.passed = False
        r.detail = (
            f"close ticket is explicitly suspended or withdrawn: {non_submittable_reason}; "
            f"{cloud_warning}"
        )
        return r

    if _is_terminal_or_historical_order(order):
        r.passed = None
        r.detail = "FILLED/terminal or historical reconciliation ticket - skip"
        return r

    ordinary_conflict = _ordinary_execution_conflict(order, reconciliation)
    if ordinary_conflict is not None:
        r.passed = False
        r.detail = (
            f"ordinary order or unprocessed fill conflict: {ordinary_conflict}; "
            f"{cloud_warning}"
        )
        return r

    order_shares = _nonnegative_integer_shares(order.get("shares"))
    if order_shares is None:
        r.passed = False
        r.detail = f"order shares are invalid for close-quantity reconciliation; {cloud_warning}"
        return r

    current_shares = _current_symbol_shares(positions, str(order.get("symbol", "")))
    if current_shares is None:
        r.passed = False
        r.detail = (
            "current position shares are missing or invalid in positions.json; "
            f"{cloud_warning}"
        )
        return r
    if order_shares > current_shares:
        r.passed = False
        r.detail = (
            f"ticket shares {order_shares} > current position {current_shares} shares; "
            f"{cloud_warning}"
        )
        return r

    position = next(
        (row for row in positions if row.get("symbol") == str(order.get("symbol", ""))),
        None,
    )
    sellable_shares = (
        _effective_internal_sellable_shares(position, as_of_bj)
        if isinstance(position, dict)
        else None
    )
    if sellable_shares is None:
        r.passed = False
        r.detail = f"current sellable_shares_today is missing or invalid; {cloud_warning}"
        return r
    if order_shares > sellable_shares:
        r.passed = False
        r.detail = (
            f"ticket shares {order_shares} > current sellable quantity {sellable_shares}; "
            f"T+1/availability block; {cloud_warning}"
        )
        return r

    r.passed = True
    r.detail = (
        f"ticket={order_shares} <= current_position={current_shares} and "
        f"sellable={sellable_shares}; {cloud_warning}"
    )
    return r


# ---------------------------------------------------------------------------
# Output rendering
# ---------------------------------------------------------------------------

def _label(n: int, name: str, width: int = 35) -> str:
    label = f"[{n}] {name}:"
    return label.ljust(width)


def render_output(
    order: dict,
    checks: list[CheckResult],
    notional_cny: Decimal,
    worst_case_cny: Decimal,
    equity: Decimal,
    verbose: bool,
) -> tuple[str, int]:
    """
    Returns (stdout_text, exit_code).
    exit_code 0 = APPROVED, 1 = BLOCKED.
    """
    symbol = order["symbol"]
    side = order["side"]
    shares = _d(order["shares"])
    fill = _d(order["estimated_fill_price"])
    stop = order.get("stop_price")
    currency = order["fill_currency"]

    failed = [c for c in checks if c.passed is False]
    approved = len(failed) == 0

    lines = []

    if approved:
        lines.append("RISK_GATE: APPROVED")
    else:
        lines.append("RISK_GATE: BLOCKED")

    lines.append("─" * 45)

    stop_str = f" (stop ${_d(stop):.2f})" if stop is not None else ""
    lines.append(f"Order:     {side} {shares} {symbol} @ ~${fill:.2f} {currency}{stop_str}")

    if side in OPENING_SIDES:
        lines.append(
            f"Notional:  ¥{notional_cny:,.0f} "
            f"(~${(shares * fill):.2f} × fx {order.get('fx_usdcny', 1.0):.2f})"
            if currency == "USD"
            else f"Notional:  ¥{notional_cny:,.0f}"
        )
        if stop is not None:
            loss_pct = (worst_case_cny / equity * 100).quantize(Decimal("0.01")) if equity > 0 else Decimal("0")
            lines.append(f"Worst-case loss: ¥{worst_case_cny:,.0f} (={loss_pct}% of equity)")

    lines.append("─" * 45)

    if approved:
        lines.append(f"Checks: {len(checks)}/{len(checks)} passed")
    else:
        lines.append(f"Checks: {len(failed)} failure{'s' if len(failed) > 1 else ''}")

    # Print all checks in verbose mode; always print failed checks
    for c in checks:
        if c.passed is None:
            if verbose:
                lines.append(f"{_label(c.n, c.name)}{c.passed_str()} ({c.detail})")
        elif c.passed:
            if verbose or approved:
                lines.append(f"{_label(c.n, c.name)}{c.passed_str()} ({c.detail})")
        else:
            lines.append(f"{_label(c.n, c.name)}{c.passed_str()}")
            lines.append(f"    {c.detail}")

    lines.append("─" * 45)
    exit_code = 0 if approved else 1
    lines.append(f"EXIT {exit_code}")

    return "\n".join(lines), exit_code


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

def append_audit_log(
    audit_path: Path,
    order: dict,
    verdict: str,
    exit_code: int,
    notional_cny: Decimal,
    worst_case_cny: Decimal,
    failed_checks: list[int],
    dt_utc: datetime,
) -> None:
    """Append one row, preserving legacy rows while adding exact release bindings."""
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_fields = AUDIT_HEADER.split(",")
    need_header = not audit_path.exists() or audit_path.stat().st_size == 0

    if not need_header:
        with audit_path.open(encoding="utf-8", newline="") as existing:
            reader = csv.DictReader(existing)
            old_fields = reader.fieldnames or []
            old_rows = list(reader)
        unknown = [field for field in old_fields if field not in audit_fields]
        if unknown:
            raise ValueError(f"risk audit has unsupported columns: {unknown}")
        if old_fields != audit_fields:
            temp = audit_path.with_suffix(audit_path.suffix + ".schema.tmp")
            with temp.open("w", encoding="utf-8", newline="") as migrated:
                writer = csv.DictWriter(migrated, fieldnames=audit_fields)
                writer.writeheader()
                for existing_row in old_rows:
                    writer.writerow({field: existing_row.get(field, "") for field in audit_fields})
            temp.replace(audit_path)

    ts_utc = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_bj = _bj_str(dt_utc)
    failed_str = ";".join(str(n) for n in failed_checks)

    from validate_evening_release import canonical_order_sha256

    metadata = order.get("metadata") if isinstance(order.get("metadata"), dict) else {}
    receipt_ref = str(metadata.get("research_release_ref", ""))
    receipt_sha256 = ""
    if receipt_ref:
        receipt_path, receipt_error = _resolve_repo_ref(receipt_ref, REPO_ROOT)
        if receipt_error is None and receipt_path is not None and receipt_path.is_file():
            receipt_sha256 = __import__("hashlib").sha256(receipt_path.read_bytes()).hexdigest()
    row = {
        "timestamp_utc": ts_utc,
        "timestamp_bj": ts_bj,
        "verdict": verdict,
        "exit_code": str(exit_code),
        "venue": order.get("venue", ""),
        "symbol": order.get("symbol", ""),
        "side": order.get("side", ""),
        "shares": str(order.get("shares", "")),
        "fill": str(order.get("estimated_fill_price", "")),
        "stop": str(order.get("stop_price", "")),
        "notional_cny": str(int(notional_cny)),
        "worst_case_cny": str(int(worst_case_cny)),
        "failed_checks": failed_str,
        "thesis_ref": order.get("thesis_ref", ""),
        "tag": order.get("tag", ""),
        "approval_time_bj_iso": dt_utc.astimezone(BJ_TZ).isoformat(),
        "order_sha256": canonical_order_sha256(order),
        "research_receipt_ref": receipt_ref,
        "research_receipt_sha256": receipt_sha256,
        "research_market_date": str(metadata.get("research_market_date", "")),
        "research_run_key": str(metadata.get("research_run_key", "")),
    }

    with open(audit_path, "a", newline="", encoding="utf-8") as f:
        if need_header:
            f.write(AUDIT_HEADER + "\n")
        writer = csv.DictWriter(f, fieldnames=audit_fields)
        writer.writerow(row)


# ---------------------------------------------------------------------------
# Main gate logic
# ---------------------------------------------------------------------------

def run_gate(
    order_path: Path,
    state_dir: Path,
    audit_path: Path,
    verbose: bool,
    dry_run: bool,
) -> int:
    dt_utc = _now_utc()

    # -- Load state --
    account, positions_root = load_state(state_dir)
    equity, hwm = extract_account_fields(account)
    (
        hard_floor_cny,
        soft_floor_cny,
        dd_brake,
        cppi_multiplier,
        phase1_gross_cap,
    ) = extract_risk_parameters(account)

    positions: list[dict] = positions_root.get("positions", [])
    portfolio_caps: list[dict] = positions_root.get("portfolio_caps", [])

    # -- Load & validate order --
    order = load_order(order_path)
    futures_sleeve = load_futures_sleeve(state_dir) if is_futures_order(order) else None

    side = order["side"]
    shares = _d(order["shares"])
    fill = _d(order["estimated_fill_price"])
    stop = order.get("stop_price")
    currency = order["fill_currency"]
    fx = _d(order.get("fx_usdcny", 1)) if currency == "USD" else Decimal("1")
    futures_metrics = compute_futures_metrics(order)

    # Derived amounts (Decimal)
    if is_futures_order(order) and side in OPENING_SIDES:
        new_notional_cny = futures_metrics["notional_cny"]
    else:
        new_notional_cny = shares * fill * fx

    worst_case_loss_cny = Decimal("0")
    if is_futures_order(order) and side in OPENING_SIDES:
        worst_case_loss_cny = futures_metrics["planned_loss_cny"]
    elif side in OPENING_SIDES and stop is not None:
        worst_case_loss_cny = abs(fill - _d(stop)) * shares * fx

    # -- Run checks (short-circuit on first BLOCK) --
    checks: list[CheckResult] = []

    # Check 12 - current five-stage research receipt for new evening risk.  It
    # runs before order-level checks and consumes only the pre-risk research
    # receipt, avoiding a dependency cycle with the final publication receipt.
    c12 = check12_evening_research_substance(order, order_path)
    checks.append(c12)
    if c12.passed is False:
        output, exit_code = render_output(
            order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose
        )
        print(output)
        if not dry_run:
            append_audit_log(
                audit_path,
                order,
                "BLOCKED",
                exit_code,
                new_notional_cny,
                worst_case_loss_cny,
                [12],
                dt_utc,
            )
        return exit_code

    # Check 0 - exact inquiry-team contract for post-rollout QMT BUY/ADD tickets.
    # This runs before every pre-existing economic/portfolio check so an old or
    # approximate inquiry can never obtain a fresh coded approval.
    c0 = check0_exact_ticket_inquiry(order, order_path)
    checks.append(c0)
    if c0.passed is False:
        output, exit_code = render_output(
            order,
            checks,
            new_notional_cny,
            worst_case_loss_cny,
            equity,
            verbose,
        )
        print(output)
        if not dry_run:
            append_audit_log(
                audit_path,
                order,
                "BLOCKED",
                exit_code,
                new_notional_cny,
                worst_case_loss_cny,
                [0],
                dt_utc,
            )
        return exit_code

    # Check 1
    c1 = check1_stop(order)
    checks.append(c1)
    if c1.passed is False:
        # Short-circuit
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [1], dt_utc)
        return exit_code

    # Check 2
    c2 = check2_hard_floor(order, equity, worst_case_loss_cny, hard_floor_cny)
    checks.append(c2)
    if c2.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [2], dt_utc)
        return exit_code

    # Check 3 (also returns cushion for later checks)
    c3, cushion = check3_dd_brake(order, equity, hwm, soft_floor_cny, dd_brake)
    checks.append(c3)
    if c3.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [3], dt_utc)
        return exit_code

    # Check 4
    c4 = check4_per_trade_loss(order, equity, cushion, worst_case_loss_cny)
    checks.append(c4)
    if c4.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [4], dt_utc)
        return exit_code

    # Check 5
    c5 = check5_cppi_gross(
        order,
        equity,
        cushion,
        new_notional_cny,
        positions,
        cppi_multiplier,
        phase1_gross_cap,
    )
    checks.append(c5)
    if c5.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [5], dt_utc)
        return exit_code

    # Check 6
    c6 = check6_portfolio_caps(order, equity, new_notional_cny, positions, portfolio_caps)
    checks.append(c6)
    if c6.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [6], dt_utc)
        return exit_code

    # Check 7
    c7 = check7_thesis_ref(order)
    checks.append(c7)
    if c7.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [7], dt_utc)
        return exit_code

    # Check 8 — futures-specific holding plan and intraday TP/SL discipline.
    c8 = check8_futures_trade_plan(order, futures_sleeve)
    checks.append(c8)
    if c8.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [8], dt_utc)
        return exit_code

    # Check 9 — futures margin pool and one-limit adverse buffer.
    c9 = check9_futures_margin_pool(order, futures_sleeve, futures_metrics, equity)
    checks.append(c9)
    if c9.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [9], dt_utc)
        return exit_code

    # Check 10 - account market/board execution permission.
    c10 = check10_execution_permission(order, account)
    checks.append(c10)
    if c10.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [10], dt_utc)
        return exit_code

    # Check 11 - reconcile active broker conditional sells before QMT closes.
    c11 = check11_broker_condition_overlap(order, positions)
    checks.append(c11)
    if c11.passed is False:
        output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
        print(output)
        if not dry_run:
            append_audit_log(audit_path, order, "BLOCKED", exit_code, new_notional_cny, worst_case_loss_cny, [11], dt_utc)
        return exit_code

    # All passed
    output, exit_code = render_output(order, checks, new_notional_cny, worst_case_loss_cny, equity, verbose)
    print(output)
    if not dry_run:
        append_audit_log(audit_path, order, "APPROVED", exit_code, new_notional_cny, worst_case_loss_cny, [], dt_utc)
    return exit_code


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _default_state_dir() -> Path:
    # Use absolute path anchored to this script's parent's parent (repo root)
    return Path(__file__).resolve().parent.parent / "state"


def _default_audit_log() -> Path:
    return Path(__file__).resolve().parent.parent / "ledger" / "risk_gate_audit.csv"


def main() -> None:
    # Reconfigure stdout/stderr to UTF-8 if the terminal defaults to a narrow
    # encoding (e.g. Windows GBK / cp936) that cannot represent the ¥ symbol.
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
            sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:
            pass  # already UTF-8 or non-reconfigurable (pytest capture etc.)

    parser = argparse.ArgumentParser(
        description="Coded risk gate — checks order against CHARTER §2/§3 before execution."
    )
    parser.add_argument("--order", required=True, help="Path to order JSON file")
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Override state directory (default: <repo>/state)",
    )
    parser.add_argument(
        "--audit-log",
        default=None,
        help="Override audit CSV path (default: <repo>/ledger/risk_gate_audit.csv)",
    )
    parser.add_argument("--verbose", action="store_true", help="Print all check details")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip audit log write; just print verdict",
    )
    args = parser.parse_args()

    order_path = Path(args.order)
    state_dir = Path(args.state_dir) if args.state_dir else _default_state_dir()
    audit_path = Path(args.audit_log) if args.audit_log else _default_audit_log()

    exit_code = run_gate(
        order_path=order_path,
        state_dir=state_dir,
        audit_path=audit_path,
        verbose=args.verbose,
        dry_run=args.dry_run,
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
