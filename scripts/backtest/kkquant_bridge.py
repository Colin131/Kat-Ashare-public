#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Read-only bridge to kkquant backtest code.

This wrapper lets KAT-Ashare run KAT-Ashare-authored experiments with kkquant on
PYTHONPATH while forcing outputs into this repository.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _project_env_value(name: str) -> str | None:
    env_path = ROOT / ".env.local"
    if not env_path.exists():
        return None
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == name:
                return value.strip().strip('"').strip("'") or None
    except OSError:
        return None
    return None


_configured_kkquant_root = os.environ.get("KKQUANT_ROOT") or _project_env_value("KKQUANT_ROOT")
KKQUANT_ROOT = Path(
    _configured_kkquant_root or ROOT / ".local" / "kkquant-unconfigured"
).expanduser().resolve()
_configured_kkquant_data = os.environ.get("KKQUANT_DATA_DIR") or _project_env_value(
    "KKQUANT_DATA_DIR"
)
KKQUANT_DATA = Path(_configured_kkquant_data or KKQUANT_ROOT / "data").expanduser().resolve()
OUT_ROOT = ROOT / "research" / "backtests"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def catalog() -> dict:
    files = {
        "kkquant_root": KKQUANT_ROOT,
        "kkquant_data": KKQUANT_DATA,
        "backtest_engine": KKQUANT_ROOT / "kk_quant_search" / "backtest_engine.py",
        "data_api": KKQUANT_ROOT / "data_api.py",
        "kat_output_root": OUT_ROOT,
    }
    return {
        k: {
            "path": str(v),
            "exists": v.exists(),
            "is_file": v.is_file(),
            "is_dir": v.is_dir(),
        }
        for k, v in files.items()
    } | {
        "policy": {
            "kkquant": "read-only",
            "script_location": "must be inside KAT-Ashare",
            "outputs": "must be inside KAT-Ashare/research/backtests",
        }
    }


def run(script: Path, args: list[str], dry_run: bool) -> int:
    script = script.resolve()
    if not _inside(script, ROOT):
        raise SystemExit(f"refusing to run script outside KAT-Ashare: {script}")
    if not script.exists():
        raise SystemExit(f"script not found: {script}")
    if not KKQUANT_ROOT.exists() or not KKQUANT_DATA.exists():
        raise SystemExit("kkquant root/data not found")

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "_" + script.stem
    out_dir = OUT_ROOT / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["KKQUANT_ROOT"] = str(KKQUANT_ROOT)
    env["KKQUANT_DATA_DIR"] = str(KKQUANT_DATA)
    env["KAT_ASHARE_BACKTEST_OUT"] = str(out_dir)
    env["PYTHONPATH"] = str(KKQUANT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")

    cmd = [sys.executable, str(script), *args]
    manifest = {
        "as_of": datetime.now().isoformat(timespec="seconds"),
        "cmd": cmd,
        "cwd": str(ROOT),
        "kkquant_root": str(KKQUANT_ROOT),
        "kkquant_data": str(KKQUANT_DATA),
        "out_dir": str(out_dir),
        "policy": "kkquant read-only; outputs under KAT-Ashare",
        "dry_run": dry_run,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if dry_run:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0

    stdout_path = out_dir / "stdout.log"
    stderr_path = out_dir / "stderr.log"
    with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
        cp = subprocess.run(cmd, cwd=str(ROOT), env=env, stdout=stdout, stderr=stderr, text=True)
    print(f"KKQUANT_BRIDGE_DONE exit={cp.returncode} out={out_dir}")
    return cp.returncode


def main() -> int:
    ap = argparse.ArgumentParser(description="KAT-Ashare read-only kkquant backtest bridge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("catalog")
    p_run = sub.add_parser("run")
    p_run.add_argument("--script", required=True, help="KAT-Ashare-local script to execute")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("args", nargs=argparse.REMAINDER)
    args = ap.parse_args()

    if args.cmd == "catalog":
        print(json.dumps(catalog(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "run":
        extra = args.args[1:] if args.args[:1] == ["--"] else args.args
        return run(Path(args.script), extra, args.dry_run)
    raise AssertionError(args.cmd)


if __name__ == "__main__":
    raise SystemExit(main())
