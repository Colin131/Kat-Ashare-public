#!/usr/bin/env python3
"""Fail closed when a public release contains non-source files or common secrets."""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
ROOT_FILES = {
    ".env.example", ".gitattributes", ".gitignore", "AGENTS.md",
    "ARCHITECTURE.md", "CHARTER.md", "COMPANY_DOSSIERS.md",
    "EXECUTION.md", "FUTURES.md", "LOCAL_RUNTIME.md",
    "MEMORY_ARCHITECTURE.md", "ORG.md", "PLAYBOOK.md",
    "QMT_READONLY_BRIDGE.md", "README.md", "README.zh-CN.md",
    "requirements.txt",
}
SAFE_MEMORY = {
    "MEMORY.md", "mandate.md", "ashare-research-discipline.md",
    "data-resources.md", "decision_delivery_colin.md", "execution-isolation.md",
    "inquiry-team-risk-pricing.md", "windows-powershell-utf8-discipline.md",
    "workers-and-inbox.md",
}
WORKFLOW = ".github/workflows/public-release-check.yml"
SCHEMAS = {
    "research/company_dossiers/schema.json",
    "research/company_fact_index/schema.json",
}
FORBIDDEN_PARTS = {
    "state", "ledger", "journal", "tmp", "output", "logs",
    "session_residue", "__pycache__", ".agents", "notes",
    "artifacts", "orders", "backtests", "cache",
}
TEXT_PATTERNS = {
    "email_address": re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "private_key": re.compile(rb"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----"),
    "github_token": re.compile(rb"(?:ghp_|github_pat_)[A-Za-z0-9_]{20,}"),
    "openai_token": re.compile(rb"sk-[A-Za-z0-9]{20,}"),
    "aws_access_key": re.compile(rb"AKIA[0-9A-Z]{16}"),
    "local_windows_path": re.compile(rb"[A-Za-z]:[/\\](?:Users|Dev)[/\\]", re.I),
}


def allowed(path: str) -> bool:
    parts = pathlib.PurePosixPath(path).parts
    if not parts or any(part in FORBIDDEN_PARTS for part in parts):
        return False
    if path in ROOT_FILES or path in SCHEMAS or path == WORKFLOW:
        return True
    if len(parts) == 2 and parts[0] == "memory":
        return parts[1] in SAFE_MEMORY
    if parts[0] == ".codex":
        return path in {".codex/config.toml", ".codex/hooks.json"} or (
            len(parts) == 3
            and parts[1] in {"agents", "hooks"}
            and path.endswith((".toml", ".py"))
        )
    if len(parts) == 2 and parts[0] == "schemas" and path.endswith(".schema.json"):
        return True
    if parts[0] == "scripts":
        return path.endswith((".py", ".md", ".ps1"))
    if parts[0] == "research":
        return path.endswith((".py", ".json"))
    if parts[0] == "tests":
        return path == "tests/test_public_bootstrap.py"
    return False


def main() -> int:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True
    )
    paths = [p.decode("utf-8") for p in result.stdout.split(b"\0") if p]
    problems: list[str] = []
    for path in paths:
        if not allowed(path):
            problems.append(f"disallowed path: {path}")
            continue
        data = (ROOT / path).read_bytes()
        for label, pattern in TEXT_PATTERNS.items():
            if pattern.search(data):
                problems.append(f"{label}: {path}")
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    print(f"PUBLIC_RELEASE_CHECK PASS files={len(paths)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
