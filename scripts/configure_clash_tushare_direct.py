#!/usr/bin/env python3
"""Install or audit exact Clash Verge DIRECT rules for Tushare only.

The installer edits the active profile's small custom-rules overlay, never a
remote subscription.  Before applying it creates a byte-for-byte backup of the
overlay and generated Clash configs.  Clash Verge must then reload the current
profile; this script deliberately does not stop or restart external processes.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any

import yaml


DIRECT_RULES = (
    "DOMAIN,api.tushare.pro,DIRECT",
    "DOMAIN,api.waditu.com,DIRECT",
)
BACKUP_FILES = (
    "profiles.yaml",
    "config.yaml",
    "clash-verge.yaml",
    "clash-verge-check.yaml",
)


class ClashRuleContractError(RuntimeError):
    """Raised when the Clash configuration cannot be changed safely."""


def default_clash_root() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise ClashRuleContractError("APPDATA is not set")
    return Path(appdata) / "io.github.clash-verge-rev.clash-verge-rev"


def _read_yaml(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ClashRuleContractError(f"cannot parse YAML: {path}") from exc


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_yaml(path: Path, payload: Any) -> None:
    text = yaml.safe_dump(
        payload,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    if "????" in text:
        raise ClashRuleContractError("refusing YAML containing mojibake marker")
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _read_yaml(temporary)
        temporary.replace(path)
        decoded = _read_yaml(path)
        if decoded != payload:
            raise ClashRuleContractError(f"YAML read-back mismatch: {path}")
    finally:
        if temporary.exists():
            temporary.unlink()


def resolve_active_rule_profile(root: Path) -> Path:
    profiles_path = root / "profiles.yaml"
    profiles = _read_yaml(profiles_path)
    if not isinstance(profiles, dict):
        raise ClashRuleContractError("profiles.yaml must contain an object")
    current = profiles.get("current")
    items = profiles.get("items")
    if not isinstance(current, str) or not isinstance(items, list):
        raise ClashRuleContractError("profiles.yaml lacks current/items")
    current_item = next(
        (
            item
            for item in items
            if isinstance(item, dict) and item.get("uid") == current
        ),
        None,
    )
    if not current_item:
        raise ClashRuleContractError("current Clash profile is not declared")
    option = current_item.get("option")
    rules_uid = option.get("rules") if isinstance(option, dict) else None
    if not isinstance(rules_uid, str) or not rules_uid:
        raise ClashRuleContractError("current Clash profile has no rules overlay")
    overlay_item = next(
        (
            item
            for item in items
            if isinstance(item, dict)
            and item.get("uid") == rules_uid
            and item.get("type") == "rules"
        ),
        None,
    )
    if not overlay_item or not isinstance(overlay_item.get("file"), str):
        raise ClashRuleContractError("active Clash rules overlay is unresolved")
    path = (root / "profiles" / overlay_item["file"]).resolve()
    profiles_root = (root / "profiles").resolve()
    try:
        path.relative_to(profiles_root)
    except ValueError as exc:
        raise ClashRuleContractError("rules overlay escapes profiles directory") from exc
    if not path.is_file():
        raise ClashRuleContractError(f"rules overlay does not exist: {path}")
    return path


def audit_clash_rules(root: Path) -> dict[str, Any]:
    overlay_path = resolve_active_rule_profile(root)
    overlay = _read_yaml(overlay_path)
    prepend = overlay.get("prepend") if isinstance(overlay, dict) else None
    if not isinstance(prepend, list) or not all(isinstance(item, str) for item in prepend):
        raise ClashRuleContractError("rules overlay prepend must be a string list")
    generated: dict[str, Any] = {}
    for name in ("clash-verge.yaml", "clash-verge-check.yaml"):
        path = root / name
        data = _read_yaml(path)
        rules = data.get("rules") if isinstance(data, dict) else None
        if not isinstance(rules, list) or not all(isinstance(item, str) for item in rules):
            raise ClashRuleContractError(f"{name} rules must be a string list")
        indexes = {
            rule: rules.index(rule) if rule in rules else None for rule in DIRECT_RULES
        }
        generated[name] = {
            "sha256": _sha256(path),
            "exact_rule_indexes": indexes,
            "exact_rules_first": list(rules[: len(DIRECT_RULES)]) == list(DIRECT_RULES),
        }
    overlay_indexes = {
        rule: prepend.index(rule) if rule in prepend else None for rule in DIRECT_RULES
    }
    result = {
        "clash_root": str(root.resolve()),
        "overlay": str(overlay_path.resolve()),
        "overlay_sha256": _sha256(overlay_path),
        "overlay_exact_rule_indexes": overlay_indexes,
        "overlay_exact_rules_first": prepend[: len(DIRECT_RULES)] == list(DIRECT_RULES),
        "generated": generated,
    }
    result["status"] = (
        "OK"
        if result["overlay_exact_rules_first"]
        and all(item["exact_rules_first"] for item in generated.values())
        else "RELOAD_REQUIRED"
    )
    return result


def _create_backup(root: Path, overlay_path: Path) -> Path:
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%z")
    backup = root / "backups" / f"KAT-Ashare_tushare_direct_{stamp}"
    backup.mkdir(parents=True, exist_ok=False)
    relative_overlay = overlay_path.resolve().relative_to(root.resolve())
    paths = [root / name for name in BACKUP_FILES] + [overlay_path]
    manifest: dict[str, Any] = {"schema_version": 1, "files": {}}
    for source in paths:
        if not source.is_file():
            raise ClashRuleContractError(f"required backup source missing: {source}")
        relative = source.resolve().relative_to(root.resolve())
        destination = backup / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        if _sha256(source) != _sha256(destination):
            raise ClashRuleContractError(f"backup verification failed: {source}")
        manifest["files"][relative.as_posix()] = _sha256(source)
    manifest["rules_overlay"] = relative_overlay.as_posix()
    manifest_path = backup / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    decoded = json.loads(manifest_path.read_text(encoding="utf-8"))
    if decoded != manifest:
        raise ClashRuleContractError("backup manifest read-back mismatch")
    return backup


def install_rules(root: Path) -> dict[str, Any]:
    before = audit_clash_rules(root)
    overlay_path = resolve_active_rule_profile(root)
    overlay = _read_yaml(overlay_path)
    prepend = overlay.get("prepend")
    if not isinstance(prepend, list) or not all(isinstance(item, str) for item in prepend):
        raise ClashRuleContractError("rules overlay prepend must be a string list")
    backup = _create_backup(root, overlay_path)
    filtered = [item for item in prepend if item not in DIRECT_RULES]
    overlay["prepend"] = list(DIRECT_RULES) + filtered
    _atomic_write_yaml(overlay_path, overlay)
    read_back = _read_yaml(overlay_path)
    if read_back.get("prepend", [])[: len(DIRECT_RULES)] != list(DIRECT_RULES):
        raise ClashRuleContractError("exact rules did not survive read-back")
    return {
        "status": "INSTALLED_RELOAD_REQUIRED",
        "backup": str(backup.resolve()),
        "overlay": str(overlay_path.resolve()),
        "before": before,
        "overlay_sha256_after": _sha256(overlay_path),
        "restart_or_profile_reload_required": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clash-root", type=Path, default=None)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    root = (args.clash_root or default_clash_root()).resolve()
    try:
        payload = install_rules(root) if args.apply else audit_clash_rules(root)
    except Exception as exc:
        payload = {
            "status": "FAILED_CLOSED",
            "error_type": type(exc).__name__,
            "message": str(exc)[:1000],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["status"] in {"OK", "INSTALLED_RELOAD_REQUIRED"} else 3


if __name__ == "__main__":
    raise SystemExit(main())
