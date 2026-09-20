"""Synthetic smoke test: a clone starts empty and bootstrap is non-destructive."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys


SOURCE = Path(__file__).resolve().parents[1] / "scripts" / "bootstrap_public.py"


def test_empty_bootstrap_is_idempotent(tmp_path: Path) -> None:
    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    target = script_dir / "bootstrap_public.py"
    shutil.copy2(SOURCE, target)
    for _ in range(2):
        subprocess.run([sys.executable, str(target)], cwd=tmp_path, check=True)
    account = json.loads((tmp_path / "state" / "account.json").read_text(encoding="utf-8"))
    positions = json.loads((tmp_path / "state" / "positions.json").read_text(encoding="utf-8"))
    assert account["equity_cny"] == 0
    assert account["available_capital"] == 0
    assert not any(account["execution_permissions"]["ashare_boards"].values())
    assert positions["positions"] == []
