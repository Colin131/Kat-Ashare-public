#!/usr/bin/env python3
"""Read-only Codex lifecycle adapter for persistent research-phase recovery."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

from research_phase import evaluate_restore_hook


RESTORE_EVENTS = frozenset({"SessionStart", "PostCompact"})


def restore_context(
    payload: dict[str, object], *, root: Path | None = None
) -> dict[str, object] | None:
    """Return recovery context only for lifecycle events; never mutate state."""

    if str(payload.get("hook_event_name", "")) not in RESTORE_EVENTS:
        return None
    return evaluate_restore_hook(payload, root=root)


def main() -> int:
    try:
        sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8")
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")
    except Exception:
        pass
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        output = restore_context(payload)
        if output is not None:
            print(json.dumps(output, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": (
                            f"[研究阶段恢复] 恢复提示生成失败：{exc}。"
                            "请运行 python scripts/desk.py boot 核验文件系统真相；"
                            "Colin最新指令仍具有最高优先级。"
                        ),
                    }
                },
                ensure_ascii=False,
            )
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
