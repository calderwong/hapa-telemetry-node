"""Synchronize the local launch registry from source-owned ``hapa-node.json`` files."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse


LEGACY_KEYS = {
    "hapa-janus-world-node": "janus-world-node",
    "hapa-llada-node": "llada-node",
    "hapa-lore-node": "lore-node",
    "hapa-luminastem-station": "luminastem-node",
    "hapa-open-tasks-node": "open-tasks-node",
}
SKIP_PARTS = {".git", ".venv", "node_modules", "dist", "build"}


def _manifest_paths(roots: Iterable[Path]) -> list[Path]:
    paths: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("hapa-node.json"):
            if not SKIP_PARTS.intersection(path.parts):
                paths.append(path)
    return sorted(set(paths))


def _port_from_manifest(data: dict[str, Any]) -> int | None:
    value = data.get("default_port") or data.get("port")
    if isinstance(value, int) and 0 < value < 65536:
        return value
    for key in ("health", "ui", "capabilities"):
        candidate = (data.get("interfaces") or {}).get(key)
        if isinstance(candidate, str):
            try:
                port = urlparse(candidate).port
            except ValueError:
                port = None
            if port:
                return port
    return None


def _capabilities(data: dict[str, Any]) -> list[str]:
    value = data.get("capabilities") or []
    if isinstance(value, list):
        return sorted({str(item) for item in value if isinstance(item, (str, int, float))})
    if isinstance(value, dict):
        return sorted(str(key) for key, enabled in value.items() if enabled)
    return []


def _resolved_cwd(raw: Any, manifest_path: Path) -> str:
    root = manifest_path.parent.resolve()
    if not isinstance(raw, str) or not raw.strip():
        return str(root)
    candidate = raw.strip()
    if candidate == "." or "$" in candidate:
        return str(root)
    path = Path(os.path.expanduser(candidate))
    return str(path.resolve()) if path.is_absolute() else str((root / path).resolve())


def normalize_manifest(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        return None, f"invalid_json:{error}"
    if not isinstance(data, dict):
        return None, "manifest_not_object"

    source_id = data.get("node_type") or data.get("id") or data.get("node_id") or data.get("canonical_id")
    if not isinstance(source_id, str) or not source_id.strip():
        return None, "missing_node_id"
    node_type = LEGACY_KEYS.get(source_id.strip(), source_id.strip())

    launch = data.get("launch_config") or data.get("launch") or {}
    command = launch.get("command") if isinstance(launch, dict) else None
    if not isinstance(command, str) or not command.strip() or command.strip() == "python3":
        return None, "missing_launch_command"
    port = _port_from_manifest(data)
    if port is None:
        return None, "missing_default_port"

    description = data.get("description") or data.get("use_case") or data.get("role") or ""
    aliases = list(data.get("aliases") or [])
    if source_id != node_type and source_id not in aliases:
        aliases.append(source_id)
    entry = {
        "node_type": node_type,
        "canonical_id": data.get("canonical_id") or source_id,
        "aliases": sorted({str(alias) for alias in aliases if alias}),
        "display_name": data.get("display_name") or data.get("name") or source_id,
        "description": str(description),
        "launch_config": {
            **launch,
            "command": command.strip(),
            "cwd": _resolved_cwd(launch.get("cwd"), path),
        },
        "default_port": port,
        "auth_type": data.get("auth_type") or "bearer",
        "capabilities": _capabilities(data),
        "auto_start": bool(data.get("auto_start", False)),
        "requirements": data.get("requirements") if isinstance(data.get("requirements"), dict) else {},
        "implementation_root": str(path.parent.resolve()),
        "source_manifest": str(path.resolve()),
        "docs": data.get("docs") if isinstance(data.get("docs"), dict) else {},
    }
    return entry, None


def synchronize(registry_path: Path, roots: Iterable[Path], write: bool = False) -> dict[str, Any]:
    existing = {"version": "1.0.0", "nodes": {}}
    if registry_path.exists():
        existing = json.loads(registry_path.read_text())
    raw_existing_nodes = existing.get("nodes") if isinstance(existing.get("nodes"), dict) else {}
    existing_nodes: dict[str, Any] = {}
    rekeyed: dict[str, str] = {}
    for key, definition in raw_existing_nodes.items():
        declared = definition.get("node_type") if isinstance(definition, dict) else None
        normalized_key = declared if isinstance(declared, str) and declared else key
        if normalized_key in existing_nodes and normalized_key != key:
            normalized_key = key
        existing_nodes[normalized_key] = definition
        if normalized_key != key:
            rekeyed[key] = normalized_key
    merged = dict(existing_nodes)
    added: list[str] = []
    updated: list[str] = []
    unchanged: list[str] = []
    skipped: list[dict[str, str]] = []

    manifests = _manifest_paths(roots)
    for path in manifests:
        entry, reason = normalize_manifest(path)
        if entry is None:
            skipped.append({"manifest": str(path), "reason": reason or "unknown"})
            continue
        key = entry["node_type"]
        previous = merged.get(key, {})
        preserved = {
            "auto_start": previous.get("auto_start", entry["auto_start"]),
            "requirements": {**entry["requirements"], **(previous.get("requirements") or {})},
        }
        candidate = {**previous, **entry, **preserved}
        merged[key] = candidate
        if key not in existing_nodes:
            added.append(key)
        elif candidate != previous:
            updated.append(key)
        else:
            unchanged.append(key)

    now = datetime.now(timezone.utc).isoformat()
    output = {
        "version": "1.1.0",
        "updated_at": now,
        "source": "source-owned hapa-node.json manifests plus preserved manual definitions",
        "nodes": dict(sorted(merged.items())),
    }
    ports: dict[int, list[str]] = {}
    for key, definition in merged.items():
        port = definition.get("default_port")
        if isinstance(port, int) and port > 0:
            ports.setdefault(port, []).append(key)
    port_conflicts = {
        str(port): sorted(keys)
        for port, keys in sorted(ports.items())
        if len(keys) > 1
    }

    backup_path = None
    if write:
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        if registry_path.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = registry_path.with_name(f"{registry_path.stem}.backup-{stamp}{registry_path.suffix}")
            shutil.copy2(registry_path, backup_path)
        temporary = registry_path.with_suffix(f"{registry_path.suffix}.tmp")
        temporary.write_text(json.dumps(output, indent=2) + "\n")
        temporary.replace(registry_path)

    return {
        "ok": True,
        "write": write,
        "registry_path": str(registry_path),
        "backup_path": str(backup_path) if backup_path else None,
        "manifests_found": len(manifests),
        "registry_before": len(raw_existing_nodes),
        "registry_after": len(merged),
        "rekeyed": rekeyed,
        "added": sorted(added),
        "updated": sorted(updated),
        "unchanged": sorted(unchanged),
        "port_conflicts": port_conflicts,
        "skipped": skipped,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", action="append", type=Path, help="Manifest-search root; repeatable")
    parser.add_argument("--registry", type=Path, default=Path.home() / ".hapa_node_registry.json")
    parser.add_argument("--write", action="store_true", help="Back up and replace the registry; default is dry-run")
    args = parser.parse_args(argv)
    roots = args.root or [Path.home() / "Desktop"]
    result = synchronize(args.registry.expanduser(), [root.expanduser() for root in roots], write=args.write)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
