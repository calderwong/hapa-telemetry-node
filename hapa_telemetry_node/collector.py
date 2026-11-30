"""Telemetry collection engine"""

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from time import monotonic
from typing import Dict, Any, Optional

import httpx
import psutil

from .models import (
    NodeInfo, NodeTelemetry, NodeStatus, HealthStatus,
    NodeHealth, NodeMetrics, NodeCapabilities, NodeRelationships,
    ServiceType
)
from .database import Database

logger = logging.getLogger(__name__)

_ENV_CREDENTIAL = re.compile(r"^env:([A-Z][A-Z0-9_]{2,127})$")
_HRT_NODE_ID = "hapa-red-team-node"
_HRT_TELEMETRY_SCHEMA = "hapa.red-team.telemetry.v1"


class TelemetryCollector:
    """Collects telemetry from registered nodes"""

    def __init__(
        self,
        db: Database,
        interval: int = 10,
        *,
        retention_enabled: bool = False,
        retention_days: int = 7,
        retention_interval_seconds: int = 3600,
        retention_batch_size: int = 1000,
    ):
        self.db = db
        self.interval = max(1, int(interval))
        self.running = False
        self.tasks = {}
        self._client: Optional[httpx.AsyncClient] = None
        self._active_system_metrics: Optional[NodeMetrics] = None
        self.retention_enabled = bool(retention_enabled)
        self.retention_days = max(1, min(int(retention_days), 3650))
        self.retention_interval_seconds = max(60, min(int(retention_interval_seconds), 86400))
        self.retention_batch_size = max(1, min(int(retention_batch_size), 10000))
        self._next_retention_at = 0.0

    async def start(self):
        """Start telemetry collection"""
        self.running = True
        logger.info(f"Starting telemetry collection (interval: {self.interval}s)")

        try:
            while self.running:
                try:
                    await self.collect_once()
                    await asyncio.sleep(self.interval)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error(f"Error in telemetry collection loop: {e}")
                    await asyncio.sleep(5)
        finally:
            self.running = False
            self._active_system_metrics = None
            await self._close_client()

    async def collect_once(self):
        """Collect one cycle with one shared HTTP client and one machine sample."""
        nodes = await self.db.list_nodes()
        system_metrics = await self._sample_system_metrics()
        self._active_system_metrics = system_metrics
        try:
            results = await asyncio.gather(
                *(self._collect_node_telemetry(node, system_metrics) for node in nodes),
                return_exceptions=True,
            ) if nodes else []
        finally:
            self._active_system_metrics = None

        await self._run_retention_if_due()
        return results

    async def stop(self):
        """Stop telemetry collection"""
        self.running = False
        await self._close_client()
        logger.info("Stopping telemetry collection")

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=5.0)
        return self._client

    async def _close_client(self):
        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def _collect_node_telemetry(
        self,
        node: NodeInfo,
        system_metrics: Optional[NodeMetrics] = None,
    ) -> Optional[NodeTelemetry]:
        """Collect one node without allowing old green state to look current."""
        collected_at = datetime.now(timezone.utc)
        contract_required = self._requires_service_telemetry(node)
        threshold = self._freshness_threshold(node)
        try:
            telemetry = NodeTelemetry(
                node_id=node.node_id,
                timestamp=collected_at,
                collected_at=collected_at,
                freshness_threshold_seconds=threshold,
                status=NodeStatus.UNKNOWN,
            )

            client = await self._get_client()
            headers, credential_error = self._authorization_headers(
                node, contract_required=contract_required
            )

            try:
                resp = await client.get(f"{node.base_url}/health", headers=headers)
                if resp.status_code == 200:
                    health_data = resp.json()
                    telemetry.status = NodeStatus.ONLINE
                    ok_flag = health_data.get("ok")
                    raw_status = str(health_data.get("status") or "").lower().strip()
                    is_healthy = bool(ok_flag) if isinstance(ok_flag, bool) else raw_status in {"healthy", "ok", "pass", "passing"}
                    telemetry.health = NodeHealth(
                        status=HealthStatus.HEALTHY if is_healthy else HealthStatus.UNHEALTHY,
                        message=health_data.get("message"),
                        observed_at=collected_at,
                        freshness_threshold_seconds=threshold,
                    )
                else:
                    telemetry.status = NodeStatus.DEGRADED
            except Exception as exc:
                telemetry.reason = (
                    "health_endpoint_unreachable"
                    if isinstance(exc, httpx.RequestError)
                    else "health_endpoint_invalid"
                )
                telemetry.health = NodeHealth(
                    status=HealthStatus.UNKNOWN,
                    observed_at=collected_at,
                    freshness_threshold_seconds=threshold,
                    reason=telemetry.reason,
                )
                return await self.db.record_telemetry(
                    telemetry,
                    collection_succeeded=False,
                    status_reason=telemetry.reason,
                    stale_after_misses=self._stale_after_misses(node),
                )

            for caps_path in ("/v1/capabilities", "/capabilities"):
                try:
                    resp = await client.get(f"{node.base_url}{caps_path}", headers=headers)
                    if resp.status_code == 200:
                        telemetry.capabilities = self._parse_capabilities(resp.json())
                        break
                except Exception:
                    continue

            try:
                resp = await client.get(f"{node.base_url}/v1/telemetry", headers=headers)
                if resp.status_code == 200:
                    telem_data = resp.json()
                    if contract_required:
                        telemetry, source_is_current = self._parse_service_telemetry(
                            node,
                            telemetry,
                            telem_data,
                            collected_at=collected_at,
                            threshold=threshold,
                        )
                        return await self.db.record_telemetry(
                            telemetry,
                            collection_succeeded=source_is_current,
                            status_reason=telemetry.reason,
                            stale_after_misses=self._stale_after_misses(node),
                        )
                    telemetry.metrics = self._parse_metrics(telem_data.get("metrics", {}))
                    telemetry.relationships = self._parse_relationships(telem_data.get("relationships", {}))
                else:
                    if contract_required:
                        telemetry.metrics = NodeMetrics()
                        telemetry.relationships = NodeRelationships()
                        telemetry.health.status = HealthStatus.UNKNOWN
                        telemetry.reason = (
                            credential_error
                            or ("telemetry_auth_required" if resp.status_code in {401, 403} else "telemetry_endpoint_unavailable")
                        )
                        telemetry.freshness_state = "unavailable"
                        return await self.db.record_telemetry(
                            telemetry,
                            collection_succeeded=False,
                            status_reason=telemetry.reason,
                            stale_after_misses=self._stale_after_misses(node),
                        )
                    telemetry.metrics = await self._collect_alternative_metrics(
                        node, client, headers, system_metrics
                    )
            except Exception as exc:
                if contract_required:
                    telemetry.metrics = NodeMetrics()
                    telemetry.relationships = NodeRelationships()
                    telemetry.health.status = HealthStatus.UNKNOWN
                    telemetry.reason = "telemetry_contract_invalid" if not isinstance(exc, httpx.RequestError) else "telemetry_endpoint_unreachable"
                    telemetry.freshness_state = "unavailable"
                    return await self.db.record_telemetry(
                        telemetry,
                        collection_succeeded=False,
                        status_reason=telemetry.reason,
                        stale_after_misses=self._stale_after_misses(node),
                    )
                telemetry.metrics = await self._collect_alternative_metrics(
                    node, client, headers, system_metrics
                )

            telemetry.freshness_state = "fresh"
            return await self.db.record_telemetry(
                telemetry,
                collection_succeeded=True,
                status_reason=telemetry.reason,
                stale_after_misses=self._stale_after_misses(node),
            )
        except Exception as e:
            logger.error(f"Failed to collect telemetry from {node.node_id}: {e}")
            return None

    @staticmethod
    def _requires_service_telemetry(node: NodeInfo) -> bool:
        return node.node_id == _HRT_NODE_ID or bool(
            (node.metadata or {}).get("telemetry_contract_required")
        )

    def _freshness_threshold(self, node: NodeInfo) -> float:
        metadata = node.metadata or {}
        try:
            interval = float(metadata.get("collection_interval_seconds", self.interval))
            windows = int(metadata.get("stale_after_missed_windows", 2))
        except (TypeError, ValueError):
            interval, windows = float(self.interval), 2
        return max(2.0, min(interval * max(1, windows), 86400.0))

    @staticmethod
    def _stale_after_misses(node: NodeInfo) -> int:
        try:
            return max(1, min(int((node.metadata or {}).get("stale_after_missed_windows", 2)), 20))
        except (TypeError, ValueError):
            return 2

    @staticmethod
    def _authorization_headers(
        node: NodeInfo, *, contract_required: bool
    ) -> tuple[Dict[str, str], Optional[str]]:
        if not node.auth_required:
            return {}, None
        if node.credential_ref:
            match = _ENV_CREDENTIAL.fullmatch(node.credential_ref)
            if not match:
                return {}, "credential_reference_unsupported"
            value = os.environ.get(match.group(1), "")
            if not value:
                return {}, "credential_reference_unavailable"
            return {"Authorization": f"Bearer {value}"}, None
        # HRT's legacy api.token is full-write authority. It must never be
        # consumed through the legacy raw-token field by Telemetry.
        if contract_required:
            return {}, "credential_reference_unavailable"
        if node.token:
            return {"Authorization": f"Bearer {node.token}"}, None
        return {}, "credential_unavailable"

    def _parse_service_telemetry(
        self,
        node: NodeInfo,
        telemetry: NodeTelemetry,
        data: Dict[str, Any],
        *,
        collected_at: datetime,
        threshold: float,
    ) -> tuple[NodeTelemetry, bool]:
        if not isinstance(data, dict):
            raise ValueError("service telemetry must be an object")
        if data.get("schema") != _HRT_TELEMETRY_SCHEMA:
            raise ValueError("service telemetry schema is unsupported")
        if data.get("node_id") != node.node_id:
            raise ValueError("service telemetry node identity does not match")
        source_raw = data.get("timestamp")
        if not isinstance(source_raw, str):
            raise ValueError("service telemetry timestamp is missing")
        source = datetime.fromisoformat(source_raw.replace("Z", "+00:00"))
        if source.tzinfo is None:
            raise ValueError("service telemetry timestamp must include a timezone")
        source = source.astimezone(timezone.utc)
        age = (collected_at - source).total_seconds()
        if age < -5:
            raise ValueError("service telemetry timestamp is in the future")

        metrics = data.get("metrics")
        relationships = data.get("relationships")
        health = data.get("health")
        if not isinstance(metrics, dict) or not isinstance(relationships, dict) or not isinstance(health, dict):
            raise ValueError("service telemetry fields are invalid")
        telemetry.metrics = self._parse_metrics(metrics)
        telemetry.relationships = self._parse_relationships(relationships)
        telemetry.source_observed_at = source
        telemetry.health.observed_at = source
        telemetry.health.age_seconds = round(max(0.0, age), 3)
        telemetry.health.freshness_threshold_seconds = threshold
        telemetry.reason = str(health.get("message") or "service_reported_state")[:160]

        remote_status = str(data.get("status") or "unavailable").strip().lower()
        remote_health = str(health.get("status") or "unknown").strip().lower()
        if age > threshold:
            telemetry.status = NodeStatus.STALE
            telemetry.health.status = HealthStatus.UNKNOWN
            telemetry.freshness_state = "stale"
            telemetry.reason = "source_timestamp_stale"
            return telemetry, False
        if remote_status in {"online", "healthy"} and remote_health == "healthy":
            telemetry.status = NodeStatus.ONLINE
            telemetry.health.status = HealthStatus.HEALTHY
            telemetry.freshness_state = "fresh"
        elif remote_status == "degraded" or remote_health in {"degraded", "unhealthy"}:
            telemetry.status = NodeStatus.DEGRADED
            telemetry.health.status = HealthStatus.UNHEALTHY
            telemetry.freshness_state = "fresh"
        elif remote_status == "paused":
            telemetry.status = NodeStatus.DEGRADED
            telemetry.health.status = HealthStatus.UNKNOWN
            telemetry.freshness_state = "paused"
            telemetry.reason = "service_paused"
        elif remote_status == "stale":
            telemetry.status = NodeStatus.STALE
            telemetry.health.status = HealthStatus.UNKNOWN
            telemetry.freshness_state = "stale"
            telemetry.reason = "service_reported_stale"
        else:
            telemetry.status = NodeStatus.OFFLINE
            telemetry.health.status = HealthStatus.UNKNOWN
            telemetry.freshness_state = "unavailable"
            telemetry.reason = "service_reported_unavailable"
        telemetry.health.reason = telemetry.reason
        # A valid current response resets collection misses even when the
        # service truthfully reports a degraded/paused/unavailable state.
        return telemetry, True
    
    def _parse_capabilities(self, data: Dict[str, Any]) -> NodeCapabilities:
        """Parse capabilities from response"""
        caps = NodeCapabilities()
        
        # Detect service type
        if "service" in data:
            service = data["service"].lower()
            if "media" in service:
                caps.service_type = ServiceType.MEDIA
            elif "llm" in service or "llada" in service:
                caps.service_type = ServiceType.LLM
            elif "hub" in service:
                caps.service_type = ServiceType.HUB
            elif "telemetry" in service:
                caps.service_type = ServiceType.TELEMETRY
        
        caps.api_version = data.get("api_version", data.get("version"))
        operations = data.get("supported_operations", [])
        caps.supported_operations = [
            str(item)[:120] for item in operations[:128]
        ] if isinstance(operations, list) else []
        caps.modalities = data.get("modalities", {})
        caps.metadata = data
        
        return caps
    
    def _parse_metrics(self, data: Dict[str, Any]) -> NodeMetrics:
        """Parse known fields while preserving service-specific values."""
        if not isinstance(data, dict):
            raise ValueError("telemetry metrics must be an object")
        known = {
            key: data[key]
            for key in NodeMetrics.model_fields
            if key != "custom" and key in data
        }
        custom = dict(data.get("custom", {})) if isinstance(data.get("custom"), dict) else {}
        custom.update(
            {key: value for key, value in data.items() if key not in NodeMetrics.model_fields}
        )
        return NodeMetrics(**known, custom=custom)
    
    def _parse_relationships(self, data: Dict[str, Any]) -> NodeRelationships:
        """Parse relationships from response"""
        rels = NodeRelationships()
        
        rels.depends_on = data.get("depends_on", [])
        rels.provides_to = data.get("provides_to", [])
        rels.peers = data.get("peers", [])
        rels.manages = data.get("manages", [])
        rels.monitors = data.get("monitors", [])
        
        return rels
    
    async def _collect_alternative_metrics(
        self,
        node: NodeInfo,
        client: httpx.AsyncClient,
        headers: Dict[str, str],
        system_metrics: Optional[NodeMetrics] = None,
    ) -> NodeMetrics:
        """Collect metrics from alternative endpoints"""
        baseline = system_metrics or self._active_system_metrics
        if baseline is None:
            baseline = await self._sample_system_metrics()
        metrics = baseline.model_copy(deep=True)
        
        # Try common endpoints for service-specific metrics
        endpoints = [
            "/v1/queue",
            "/v1/stats", 
            "/v1/status",
            "/v1/system"
        ]
        
        for endpoint in endpoints:
            try:
                resp = await client.get(f"{node.base_url}{endpoint}", headers=headers, timeout=2.0)
                if resp.status_code == 200:
                    data = resp.json()
                    
                    # Queue metrics for media/LLM nodes
                    if "queue" in data:
                        queue = data.get("queue", {})
                        if isinstance(queue, dict):
                            metrics.queue_depth = queue.get("pending", 0)
                            metrics.queue_running = queue.get("running", 0)
                            metrics.queue_completed = queue.get("completed", 0)
                        elif isinstance(queue, list):
                            metrics.queue_depth = len(queue)
                    
                    # Parse any other metrics we find
                    if "requests_per_minute" in data:
                        metrics.requests_per_minute = data["requests_per_minute"]
                    if "throughput" in data:
                        metrics.throughput = data["throughput"]
                    if "uptime" in data:
                        metrics.uptime_seconds = data["uptime"]
                        
            except:
                continue
                
        return metrics

    def _sample_system_metrics_sync(self) -> NodeMetrics:
        """Sample machine-wide metrics once; called from a worker thread."""
        try:
            memory = psutil.virtual_memory()
            disk = psutil.disk_usage("/")
            network = psutil.net_io_counters()
            return NodeMetrics(
                cpu_percent=psutil.cpu_percent(interval=0.1),
                memory_mb=int(memory.used / (1024 * 1024)),
                memory_percent=memory.percent,
                disk_gb=round(disk.used / (1024 * 1024 * 1024), 1),
                disk_percent=disk.percent,
                network_bytes_sent=network.bytes_sent,
                network_bytes_recv=network.bytes_recv,
            )
        except Exception as e:
            logger.debug(f"Could not collect system metrics: {e}")
            return NodeMetrics()

    async def _sample_system_metrics(self) -> NodeMetrics:
        return await asyncio.to_thread(self._sample_system_metrics_sync)

    async def _run_retention_if_due(self, now: Optional[float] = None) -> int:
        """Delete at most one configured batch when explicitly enabled and due."""
        if not self.retention_enabled:
            return 0
        current = monotonic() if now is None else float(now)
        if current < self._next_retention_at:
            return 0
        self._next_retention_at = current + self.retention_interval_seconds
        try:
            deleted = await self.db.cleanup_old_telemetry(
                days=self.retention_days,
                batch_size=self.retention_batch_size,
            )
            if deleted:
                logger.info(
                    "Telemetry retention deleted %s row(s) older than %s day(s); "
                    "no VACUUM was run.",
                    deleted,
                    self.retention_days,
                )
            return deleted
        except Exception as e:
            logger.error(f"Telemetry retention batch failed: {e}")
            return 0

    async def collect_local_telemetry(self) -> Optional[NodeTelemetry]:
        """Collect telemetry for this telemetry node itself"""
        try:
            system_metrics = self._active_system_metrics
            if system_metrics is None:
                system_metrics = await self._sample_system_metrics()
            metrics = system_metrics.model_copy(deep=True)
            nodes = await self.db.list_nodes(active_only=True)
            metrics.active_connections = len(nodes)
            metrics.custom = {
                **metrics.custom,
                "monitored_nodes": len(nodes),
                "collection_interval": self.interval,
            }

            telemetry = NodeTelemetry(
                node_id="telemetry-node",
                timestamp=datetime.utcnow(),
                status=NodeStatus.ONLINE,
                health=NodeHealth(
                    status=HealthStatus.HEALTHY,
                    uptime_seconds=int((datetime.utcnow() - datetime(2024, 1, 1)).total_seconds())
                ),
                metrics=metrics,
                capabilities=NodeCapabilities(
                    service_type=ServiceType.TELEMETRY,
                    api_version="1.0.0",
                    supported_operations=["discover", "monitor", "graph"]
                ),
                relationships=NodeRelationships(
                    monitors=[n.node_id for n in nodes]
                )
            )
            
            await self.db.record_telemetry(telemetry)
            return telemetry
            
        except Exception as e:
            logger.error(f"Failed to collect local telemetry: {e}")
            return None
