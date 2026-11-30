import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import select

import hapa_telemetry_node.collector as collector_module
from hapa_telemetry_node.collector import TelemetryCollector
from hapa_telemetry_node.database import Database, NodeRecord
from hapa_telemetry_node.janus_bridge import build_janus_snapshot
from hapa_telemetry_node.models import (
    HealthStatus,
    NodeHealth,
    NodeInfo,
    NodeMetrics,
    NodeRegistration,
    NodeStatus,
    NodeTelemetry,
    ServiceType,
)


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self, handler):
        self.handler = handler
        self.requests = []
        self.is_closed = False

    async def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return self.handler(url, kwargs)

    async def aclose(self):
        self.is_closed = True


def hrt_node(*, credential_ref="env:HRT_READ_TOKEN"):
    return NodeInfo(
        node_id="hapa-red-team-node",
        service_type=ServiceType.API,
        base_url="http://127.0.0.1:8891",
        auth_required=True,
        credential_ref=credential_ref,
        metadata={
            "telemetry_contract_required": True,
            "collection_interval_seconds": 10,
            "stale_after_missed_windows": 2,
        },
    )


def hrt_payload(*, observed_at=None, status="online", health="healthy"):
    return {
        "schema": "hapa.red-team.telemetry.v1",
        "node_id": "hapa-red-team-node",
        "schema_version": "1.0.0",
        "timestamp": (observed_at or datetime.now(timezone.utc)).isoformat(),
        "status": status,
        "health": {"status": health, "message": "watchtower ready"},
        "metrics": {
            "queue_depth": 3,
            "queue_running": 1,
            "queue_completed": 9,
            "custom": {"tasks_failed": 2, "watch_cycles": 7},
        },
        "relationships": {
            "depends_on": ["hapa-keys-node"],
            "provides_to": ["hapa-telemetry-node"],
        },
        "freshness": {"observed_at": (observed_at or datetime.now(timezone.utc)).isoformat()},
    }


def test_hrt_uses_credential_reference_and_service_metrics_only(tmp_path, monkeypatch):
    async def scenario():
        db = Database(str(tmp_path / "fresh.db"))
        await db.initialize()
        node = hrt_node()
        await db.register_node(node)
        monkeypatch.setenv("HRT_READ_TOKEN", "read-only-test-token")

        def handler(url, kwargs):
            if url.endswith("/health"):
                return FakeResponse(200, {"ok": True, "status": "alive"})
            if url.endswith("/v1/capabilities"):
                return FakeResponse(200, {"service": "hapa-red-team", "supported_operations": ["telemetry"]})
            if url.endswith("/v1/telemetry"):
                return FakeResponse(200, hrt_payload())
            return FakeResponse(404)

        client = FakeClient(handler)
        monkeypatch.setattr(collector_module.httpx, "AsyncClient", lambda timeout=None: client)
        collector = TelemetryCollector(db, interval=10)
        result = await collector._collect_node_telemetry(
            node, NodeMetrics(cpu_percent=99.0, memory_mb=999999)
        )
        current = await db.get_current_telemetry(node.node_id)

        assert result.status == NodeStatus.ONLINE
        assert current.status == NodeStatus.ONLINE
        assert current.health.status == HealthStatus.HEALTHY
        assert current.metrics.queue_depth == 3
        assert current.metrics.cpu_percent is None
        assert current.metrics.memory_mb is None
        assert current.metrics.custom["tasks_failed"] == 2
        assert current.freshness_state == "fresh"
        telemetry_request = next(item for item in client.requests if item[0].endswith("/v1/telemetry"))
        assert telemetry_request[1]["headers"] == {
            "Authorization": "Bearer read-only-test-token"
        }
        assert "token" not in node.model_dump()
        assert "credential_ref" not in node.model_dump()
        await collector.stop()
        await db.close()

    asyncio.run(scenario())


def test_missing_credential_records_each_miss_and_restart_becomes_stale(tmp_path, monkeypatch):
    async def scenario():
        db = Database(str(tmp_path / "misses.db"))
        await db.initialize()
        node = hrt_node()
        await db.register_node(node)
        monkeypatch.delenv("HRT_READ_TOKEN", raising=False)

        def handler(url, kwargs):
            if url.endswith("/health"):
                return FakeResponse(200, {"ok": True, "status": "alive"})
            return FakeResponse(401)

        first_client = FakeClient(handler)
        monkeypatch.setattr(
            collector_module.httpx, "AsyncClient", lambda timeout=None: first_client
        )
        first_collector = TelemetryCollector(db, interval=10)
        first = await first_collector._collect_node_telemetry(
            node, NodeMetrics(cpu_percent=88.0)
        )
        assert first.status == NodeStatus.DEGRADED
        assert first.freshness_state == "unavailable"
        assert first.metrics.cpu_percent is None
        await first_collector.stop()

        second_client = FakeClient(handler)
        monkeypatch.setattr(
            collector_module.httpx, "AsyncClient", lambda timeout=None: second_client
        )
        restarted_collector = TelemetryCollector(db, interval=10)
        second = await restarted_collector._collect_node_telemetry(
            node, NodeMetrics(cpu_percent=77.0)
        )
        current = await db.get_current_telemetry(node.node_id)
        history = await db.get_telemetry_history(node.node_id, hours=1, limit=10)

        assert second.status == NodeStatus.STALE
        assert current.status == NodeStatus.STALE
        assert current.health.status == HealthStatus.UNKNOWN
        assert current.reason == "credential_reference_unavailable"
        assert current.metrics.cpu_percent is None
        assert len(history) == 2
        assert all(item["status"] != "online" for item in history)
        await restarted_collector.stop()
        await db.close()

    asyncio.run(scenario())


def test_stale_source_timestamp_cannot_be_green_or_janus_ok(tmp_path, monkeypatch):
    async def scenario():
        db = Database(str(tmp_path / "source-stale.db"))
        await db.initialize()
        node = hrt_node()
        await db.register_node(node)
        monkeypatch.setenv("HRT_READ_TOKEN", "read-only-test-token")
        stale_time = datetime.now(timezone.utc) - timedelta(minutes=10)

        def handler(url, kwargs):
            if url.endswith("/health"):
                return FakeResponse(200, {"ok": True, "status": "alive"})
            if url.endswith("/v1/capabilities"):
                return FakeResponse(200, {"service": "hapa-red-team"})
            if url.endswith("/v1/telemetry"):
                return FakeResponse(200, hrt_payload(observed_at=stale_time))
            return FakeResponse(404)

        client = FakeClient(handler)
        monkeypatch.setattr(collector_module.httpx, "AsyncClient", lambda timeout=None: client)
        collector = TelemetryCollector(db, interval=10)
        result = await collector._collect_node_telemetry(node, NodeMetrics(cpu_percent=66.0))
        snapshot = build_janus_snapshot(node, await db.get_current_telemetry(node.node_id))

        assert result.status == NodeStatus.STALE
        assert result.reason == "source_timestamp_stale"
        assert result.health.status == HealthStatus.UNKNOWN
        assert snapshot["ok"] is False
        assert snapshot["metadata"]["freshness_state"] == "stale"
        await collector.stop()
        await db.close()

    asyncio.run(scenario())


def test_current_projection_expires_a_legacy_green_sample(tmp_path):
    async def scenario():
        db = Database(str(tmp_path / "projection.db"))
        await db.initialize()
        node = hrt_node(credential_ref=None)
        await db.register_node(node)
        old = datetime.utcnow() - timedelta(seconds=30)
        await db.record_telemetry(
            NodeTelemetry(
                node_id=node.node_id,
                timestamp=old,
                collected_at=old,
                source_observed_at=old,
                freshness_threshold_seconds=20,
                freshness_state="fresh",
                status=NodeStatus.ONLINE,
                health=NodeHealth(status=HealthStatus.HEALTHY),
            ),
            collection_succeeded=True,
        )
        raw = await db.get_latest_telemetry(node.node_id)
        current = await db.get_current_telemetry(node.node_id, now=datetime.utcnow())
        assert raw.status == NodeStatus.ONLINE
        assert current.status == NodeStatus.STALE
        assert current.health.status == HealthStatus.UNKNOWN
        assert current.reason == "collection_deadline_missed"
        await db.close()

    asyncio.run(scenario())


def test_hrt_registration_rejects_raw_token_before_database_write(monkeypatch):
    import hapa_telemetry_node.app as app_module

    class RejectWrites:
        async def register_node(self, node):
            raise AssertionError("database write must not occur")

    monkeypatch.setattr(app_module, "db", RejectWrites())
    registration = NodeRegistration(
        node_id="hapa-red-team-node",
        service_type=ServiceType.API,
        base_url="http://127.0.0.1:8891",
        token="must-not-be-copied",
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(app_module.register_node(registration))
    assert error.value.status_code == 400
    assert "admin token" in str(error.value.detail)


def test_database_scrubs_legacy_hrt_raw_token_even_outside_api(tmp_path):
    async def scenario():
        db = Database(str(tmp_path / "credential-scrub.db"))
        await db.initialize()
        await db.register_node(
            NodeInfo(
                node_id="hapa-red-team-node",
                service_type=ServiceType.API,
                base_url="http://127.0.0.1:8891",
                token="legacy-admin-token-must-not-persist",
                credential_ref="env:HAPA_RED_TEAM_TELEMETRY_TOKEN",
            )
        )
        async with db.get_session() as session:
            row = (
                await session.execute(
                    select(NodeRecord).where(NodeRecord.node_id == "hapa-red-team-node")
                )
            ).scalar_one()
        assert row.token is None
        assert row.credential_ref == "env:HAPA_RED_TEAM_TELEMETRY_TOKEN"
        await db.close()

    asyncio.run(scenario())


def test_api_list_detail_telemetry_and_graph_share_current_projection(monkeypatch):
    import hapa_telemetry_node.app as app_module

    node = hrt_node()
    stale = NodeTelemetry(
        node_id=node.node_id,
        status=NodeStatus.STALE,
        freshness_state="stale",
        reason="collection_deadline_missed",
        freshness_threshold_seconds=20,
        health=NodeHealth(
            status=HealthStatus.UNKNOWN,
            age_seconds=45,
            reason="collection_deadline_missed",
        ),
    )

    class ProjectionDatabase:
        async def list_nodes(self, active_only=False):
            return [node]

        async def get_node(self, node_id):
            return node if node_id == node.node_id else None

        async def get_current_telemetry(self, node_id):
            return stale

        async def get_telemetry_history(self, node_id, hours=1, limit=1000):
            return [{"status": "online", "historical": True}]

    monkeypatch.setattr(app_module, "db", ProjectionDatabase())
    listed = asyncio.run(app_module.list_nodes())
    detail = asyncio.run(app_module.get_node(node.node_id))
    telemetry = asyncio.run(app_module.get_telemetry(node.node_id))
    graph = asyncio.run(app_module.get_graph())

    assert listed[0]["status"] == "stale"
    assert listed[0]["freshness"]["reason"] == "collection_deadline_missed"
    assert detail["telemetry"]["status"] == NodeStatus.STALE
    assert telemetry["latest"]["status"] == NodeStatus.STALE
    assert telemetry["history"][0]["status"] == "online"
    assert graph.nodes[0].status == NodeStatus.STALE
