import asyncio
import json

import hapa_telemetry_node.discovery as discovery_module
from hapa_telemetry_node.discovery import NodeDiscovery
from hapa_telemetry_node.models import NodeInfo, ServiceType


class RecordingDatabase:
    def __init__(self):
        self.nodes = []

    async def register_node(self, node):
        self.nodes.append(node)


def test_launch_registry_expands_scan_and_supplies_unique_identity(tmp_path, monkeypatch):
    launch_registry = tmp_path / "launch.json"
    launch_registry.write_text(json.dumps({
        "nodes": {
            "atlas-node": {
                "node_type": "atlas-node",
                "display_name": "Atlas Node",
                "description": "Portable ecosystem atlas",
                "default_port": 8844,
                "auth_type": "bearer",
                "capabilities": ["api", "registry"],
            }
        }
    }))
    monkeypatch.setenv("HAPA_REGISTRY_PATH", str(launch_registry))
    db = RecordingDatabase()
    discovery = NodeDiscovery(db)
    probes = []

    async def check_port(host, port):
        return port == 8844

    async def probe(base_url, expected=None, registry_candidates=None):
        probes.append((base_url, expected, registry_candidates))
        return NodeInfo(
            node_id=expected["node_type"],
            service_type=ServiceType.API,
            base_url=base_url,
            display_name=expected["display_name"],
        )

    monkeypatch.setattr(discovery, "_check_port", check_port)
    monkeypatch.setattr(discovery, "_probe_node", probe)
    nodes = asyncio.run(discovery.scan_ports())

    assert [node.node_id for node in nodes] == ["atlas-node"]
    assert probes == [("http://127.0.0.1:8844", {
        "node_type": "atlas-node",
        "display_name": "Atlas Node",
        "description": "Portable ecosystem atlas",
        "default_port": 8844,
        "auth_type": "bearer",
        "capabilities": ["api", "registry"],
    }, ["atlas-node"])]


def test_conflicted_launch_port_does_not_guess_identity(tmp_path, monkeypatch):
    launch_registry = tmp_path / "launch.json"
    launch_registry.write_text(json.dumps({
        "nodes": {
            "alpha": {"node_type": "alpha", "display_name": "Alpha", "default_port": 8845},
            "beta": {"node_type": "beta", "display_name": "Beta", "default_port": 8845},
        }
    }))
    monkeypatch.setenv("HAPA_REGISTRY_PATH", str(launch_registry))
    discovery = NodeDiscovery(RecordingDatabase())
    probes = []

    async def check_port(host, port):
        return port == 8845

    async def probe(base_url, expected=None, registry_candidates=None):
        probes.append((expected, registry_candidates))
        return None

    monkeypatch.setattr(discovery, "_check_port", check_port)
    monkeypatch.setattr(discovery, "_probe_node", probe)
    asyncio.run(discovery.scan_ports())

    assert probes == [(None, ["alpha", "beta"])]


def test_fresh_named_discovery_replaces_cached_anonymous_url(monkeypatch):
    discovery = NodeDiscovery(RecordingDatabase())
    anonymous = NodeInfo(
        node_id="127.0.0.1_8844",
        base_url="http://127.0.0.1:8844",
    )
    named = NodeInfo(
        node_id="atlas-node",
        service_type=ServiceType.API,
        base_url="http://127.0.0.1:8844",
        display_name="Atlas Node",
    )

    async def read_registry():
        return [anonymous]

    async def scan_ports():
        return [named]

    async def write_registry(nodes):
        discovery.written_nodes = nodes

    monkeypatch.setattr(discovery, "read_registry", read_registry)
    monkeypatch.setattr(discovery, "scan_ports", scan_ports)
    monkeypatch.setattr(discovery, "write_registry", write_registry)
    nodes = asyncio.run(discovery.discover_all())

    assert [node.node_id for node in nodes] == ["atlas-node"]
    assert discovery.written_nodes == nodes


def test_closed_local_cache_records_are_removed(monkeypatch):
    discovery = NodeDiscovery(RecordingDatabase())
    stale = NodeInfo(
        node_id="stale-node",
        base_url="http://127.0.0.1:8999",
    )
    remote = NodeInfo(
        node_id="remote-node",
        base_url="https://node.example.test",
    )

    async def check_port(host, port):
        return False

    monkeypatch.setattr(discovery, "_check_port", check_port)
    nodes = asyncio.run(discovery._filter_live_cached_nodes([stale, remote]))

    assert nodes == [remote]


def test_open_non_hapa_cache_record_is_removed(monkeypatch):
    discovery = NodeDiscovery(RecordingDatabase())
    unrelated = NodeInfo(
        node_id="127.0.0.1_8998",
        base_url="http://127.0.0.1:8998",
    )

    async def check_port(host, port):
        return True

    async def probe(base_url, expected=None, registry_candidates=None):
        return None

    monkeypatch.setattr(discovery, "_check_port", check_port)
    monkeypatch.setattr(discovery, "_probe_node", probe)
    nodes = asyncio.run(discovery._filter_live_cached_nodes([unrelated]))

    assert nodes == []


def test_vmlx_gateway_receives_stable_external_dependency_identity(monkeypatch):
    class Response:
        def __init__(self, status_code, data):
            self.status_code = status_code
            self._data = data

        def json(self):
            return self._data

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url):
            if url.endswith("/health"):
                return Response(200, {
                    "status": "ok",
                    "gateway_port": 8081,
                    "single_model_mode": False,
                    "backends": [],
                })
            return Response(404, {})

    monkeypatch.setattr(discovery_module.httpx, "AsyncClient", lambda **kwargs: Client())
    discovery = NodeDiscovery(RecordingDatabase())
    node = asyncio.run(discovery._probe_node("http://127.0.0.1:8081"))

    assert node.node_id == "vmlx-gateway"
    assert node.display_name == "vMLX Gateway"
    assert node.service_type == ServiceType.LLM
    assert node.auth_required is False
