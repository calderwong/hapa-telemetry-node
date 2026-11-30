import asyncio
import threading
from datetime import datetime, timedelta

from sqlalchemy import func, select

import hapa_telemetry_node.collector as collector_module
import hapa_telemetry_node.database as database_module
from hapa_telemetry_node.collector import TelemetryCollector
from hapa_telemetry_node.database import Database, TelemetryRecord
from hapa_telemetry_node.models import NodeInfo, NodeMetrics, NodeTelemetry


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeAsyncClient:
    instances = []

    def __init__(self, timeout=None):
        self.timeout = timeout
        self.is_closed = False
        self.requests = []
        self.__class__.instances.append(self)

    async def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if url.endswith("/health"):
            return FakeResponse(200, {"status": "healthy"})
        return FakeResponse(404)

    async def aclose(self):
        self.is_closed = True


class FakeDatabase:
    def __init__(self, nodes=None):
        self.nodes = list(nodes or [])
        self.records = []
        self.offline = []
        self.cleanup_calls = []

    async def list_nodes(self, active_only=False):
        return self.nodes

    async def record_telemetry(self, telemetry, **kwargs):
        self.records.append(telemetry)
        return telemetry

    async def mark_node_offline(self, node_id):
        self.offline.append(node_id)

    async def cleanup_old_telemetry(self, *, days, batch_size):
        self.cleanup_calls.append((days, batch_size))
        return batch_size


def test_cycle_reuses_one_client_and_one_off_thread_system_sample(monkeypatch):
    async def scenario():
        nodes = [
            NodeInfo(node_id="one", base_url="http://127.0.0.1:9101"),
            NodeInfo(node_id="two", base_url="http://127.0.0.1:9102"),
        ]
        db = FakeDatabase(nodes)
        FakeAsyncClient.instances = []
        monkeypatch.setattr(collector_module.httpx, "AsyncClient", FakeAsyncClient)
        collector = TelemetryCollector(db)
        caller_thread = threading.get_ident()
        sample_threads = []

        def sample_once():
            sample_threads.append(threading.get_ident())
            return NodeMetrics(cpu_percent=12.5, memory_mb=128)

        monkeypatch.setattr(collector, "_sample_system_metrics_sync", sample_once)

        await collector.collect_once()

        assert len(FakeAsyncClient.instances) == 1
        assert len(sample_threads) == 1
        assert sample_threads[0] != caller_thread
        assert len(db.records) == 2
        assert {record.metrics.cpu_percent for record in db.records} == {12.5}
        requested_hosts = {
            request[0].split("/")[2]
            for request in FakeAsyncClient.instances[0].requests
        }
        assert requested_hosts == {"127.0.0.1:9101", "127.0.0.1:9102"}

        parsed = collector._parse_metrics({"cpu_percent": 4.0, "tasks_completed": 9})
        assert parsed.cpu_percent == 4.0
        assert parsed.custom["tasks_completed"] == 9

        await collector.stop()
        assert FakeAsyncClient.instances[0].is_closed is True

    asyncio.run(scenario())


def test_retention_is_disabled_by_default_and_one_batch_when_enabled():
    async def scenario():
        disabled_db = FakeDatabase()
        disabled = TelemetryCollector(disabled_db)
        assert await disabled._run_retention_if_due(now=10) == 0
        assert disabled_db.cleanup_calls == []

        enabled_db = FakeDatabase()
        enabled = TelemetryCollector(
            enabled_db,
            retention_enabled=True,
            retention_days=14,
            retention_interval_seconds=100,
            retention_batch_size=25,
        )
        assert await enabled._run_retention_if_due(now=10) == 25
        assert await enabled._run_retention_if_due(now=50) == 0
        assert await enabled._run_retention_if_due(now=110) == 25
        assert enabled_db.cleanup_calls == [(14, 25), (14, 25)]

    asyncio.run(scenario())


def test_app_retention_requires_explicit_enable_env(monkeypatch):
    from hapa_telemetry_node.app import _create_collector

    monkeypatch.delenv("HAPA_TELEMETRY_RETENTION_ENABLED", raising=False)
    disabled = _create_collector(FakeDatabase())
    assert disabled.retention_enabled is False

    monkeypatch.setenv("HAPA_TELEMETRY_RETENTION_ENABLED", "1")
    monkeypatch.setenv("HAPA_TELEMETRY_RETENTION_DAYS", "14")
    monkeypatch.setenv("HAPA_TELEMETRY_RETENTION_BATCH_SIZE", "999999")
    enabled = _create_collector(FakeDatabase())
    assert enabled.retention_enabled is True
    assert enabled.retention_days == 14
    assert enabled.retention_batch_size == 10000


def test_history_is_newest_first_and_hard_capped(tmp_path, monkeypatch):
    async def scenario():
        db = Database(str(tmp_path / "history.db"))
        await db.initialize()
        try:
            await db.register_node(NodeInfo(node_id="history-node", base_url="http://127.0.0.1:9201"))
            now = datetime.utcnow()
            for index in range(8):
                await db.record_telemetry(NodeTelemetry(
                    node_id="history-node",
                    timestamp=now - timedelta(minutes=index),
                ))

            history = await db.get_telemetry_history("history-node", hours=2, limit=2)
            assert len(history) == 2
            assert history[0]["timestamp"] > history[1]["timestamp"]

            monkeypatch.setattr(database_module, "MAX_TELEMETRY_HISTORY_LIMIT", 3)
            hard_capped = await db.get_telemetry_history("history-node", hours=2, limit=999)
            assert len(hard_capped) == 3
        finally:
            await db.close()

    asyncio.run(scenario())


def test_database_retention_deletes_only_one_bounded_batch(tmp_path):
    async def scenario():
        db = Database(str(tmp_path / "retention.db"))
        await db.initialize()
        try:
            await db.register_node(NodeInfo(node_id="retention-node", base_url="http://127.0.0.1:9202"))
            now = datetime.utcnow()
            for index in range(4):
                await db.record_telemetry(NodeTelemetry(
                    node_id="retention-node",
                    timestamp=now - timedelta(days=30, minutes=index),
                ))
            await db.record_telemetry(NodeTelemetry(node_id="retention-node", timestamp=now))

            assert await db.cleanup_old_telemetry(days=7, batch_size=2) == 2
            async with db.get_session() as session:
                remaining = (
                    await session.execute(select(func.count()).select_from(TelemetryRecord))
                ).scalar_one()
            assert remaining == 3

            assert await db.cleanup_old_telemetry(days=7, batch_size=2) == 2
            assert await db.cleanup_old_telemetry(days=7, batch_size=2) == 0
        finally:
            await db.close()

    asyncio.run(scenario())
