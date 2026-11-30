import json
from pathlib import Path

from hapa_telemetry_node.registry_sync import normalize_manifest, synchronize


def test_normalize_manifest_resolves_root_and_legacy_key(tmp_path: Path):
    app = tmp_path / "hapa-lore-node"
    app.mkdir()
    manifest = app / "hapa-node.json"
    manifest.write_text(json.dumps({
        "node_type": "hapa-lore-node",
        "display_name": "Hapa Lore Node",
        "default_port": 8734,
        "launch_config": {"command": "python3 -m hapa_lore_node", "cwd": "${HAPA_NODE_ROOT}"},
        "capabilities": ["query-canon", "record-lore"],
    }))

    entry, error = normalize_manifest(manifest)

    assert error is None
    assert entry["node_type"] == "lore-node"
    assert entry["launch_config"]["cwd"] == str(app.resolve())
    assert entry["aliases"] == ["hapa-lore-node"]


def test_synchronize_is_dry_run_by_default_and_backs_up_on_write(tmp_path: Path):
    app = tmp_path / "hapa-chat-app"
    app.mkdir()
    (app / "hapa-node.json").write_text(json.dumps({
        "node_type": "hapa-chat-app",
        "display_name": "Hapa Chat",
        "default_port": 3737,
        "launch_config": {"command": "npm start", "cwd": "."},
    }))
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({
        "version": "1.0.0",
        "nodes": {
            "manual-node": {
                "node_type": "manual-node",
                "display_name": "Manual",
                "launch_config": {"command": "manual", "cwd": str(tmp_path)},
                "default_port": 9000,
            }
        },
    }))
    original = registry.read_text()

    dry_run = synchronize(registry, [tmp_path])
    assert dry_run["registry_after"] == 2
    assert dry_run["port_conflicts"] == {}
    assert registry.read_text() == original

    written = synchronize(registry, [tmp_path], write=True)
    data = json.loads(registry.read_text())
    assert data["version"] == "1.1.0"
    assert set(data["nodes"]) == {"hapa-chat-app", "manual-node"}
    assert Path(written["backup_path"]).exists()

    second = synchronize(registry, [tmp_path])
    assert second["added"] == []
    assert second["updated"] == []
    assert second["unchanged"] == ["hapa-chat-app"]
