"""Database layer for telemetry node"""

import os
import json
import asyncio
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import Column, String, Text, DateTime, Float, Integer, Boolean, JSON
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.sql import select, delete, and_
from sqlalchemy import func, text

from .models import HealthStatus, NodeInfo, NodeTelemetry, NodeStatus
from .artifact_paths import get_db_path

Base = declarative_base()

DEFAULT_TELEMETRY_HISTORY_LIMIT = 1000
MAX_TELEMETRY_HISTORY_LIMIT = 5000
DEFAULT_RETENTION_BATCH_SIZE = 1000
MAX_RETENTION_BATCH_SIZE = 10000
_CREDENTIAL_REF_ONLY_NODES = {"hapa-red-team-node"}


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


class NodeRecord(Base):
    __tablename__ = "nodes"
    
    node_id = Column(String, primary_key=True)
    service_type = Column(String)
    base_url = Column(String, nullable=False)
    display_name = Column(String)
    description = Column(Text)
    auth_required = Column(Boolean, default=True)
    token = Column(String)
    credential_ref = Column(String)
    discovered_at = Column(DateTime, default=datetime.utcnow)
    last_seen = Column(DateTime, default=datetime.utcnow)
    last_attempt_at = Column(DateTime)
    last_success_at = Column(DateTime)
    consecutive_misses = Column(Integer, nullable=False, default=0)
    status_reason = Column(String)
    node_metadata = Column(JSON, default={})
    status = Column(String, default="unknown")


class TelemetryRecord(Base):
    __tablename__ = "telemetry"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    node_id = Column(String, nullable=False)
    timestamp = Column(DateTime, default=datetime.utcnow)
    status = Column(String)
    health_status = Column(String)
    cpu_percent = Column(Float)
    memory_mb = Column(Float)
    disk_usage_mb = Column(Float)
    queue_depth = Column(Integer)
    tasks_completed = Column(Integer)
    tasks_failed = Column(Integer)
    capabilities = Column(JSON)
    relationships = Column(JSON)
    raw_data = Column(JSON)


class Database:
    def __init__(self, db_path: str = "telemetry.db"):
        if db_path == "telemetry.db":
            db_path = os.environ.get("HAPA_TELEMETRY_DB_PATH", db_path)
        self.db_url = f"sqlite+aiosqlite:///{db_path}"
        self.engine = None
        self.async_session = None
        
    async def initialize(self):
        """Initialize database and create tables"""
        self.engine = create_async_engine(self.db_url, echo=False)
        self.async_session = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )
        
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # ``create_all`` does not extend existing SQLite tables. Keep this
            # migration additive and bounded so a large telemetry history is
            # never rewritten merely to gain current-state truth fields.
            existing_columns = {
                row[1]
                for row in (await conn.execute(text("PRAGMA table_info(nodes)"))).fetchall()
            }
            additive_columns = {
                "credential_ref": "TEXT",
                "last_attempt_at": "DATETIME",
                "last_success_at": "DATETIME",
                "consecutive_misses": "INTEGER NOT NULL DEFAULT 0",
                "status_reason": "TEXT",
            }
            for column, declaration in additive_columns.items():
                if column not in existing_columns:
                    await conn.execute(
                        text(f"ALTER TABLE nodes ADD COLUMN {column} {declaration}")
                    )
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS idx_telemetry_node_timestamp "
                "ON telemetry(node_id, timestamp DESC)"
            ))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS idx_telemetry_timestamp "
                "ON telemetry(timestamp DESC)"
            ))
    
    @asynccontextmanager
    async def get_session(self):
        """Get database session"""
        async with self.async_session() as session:
            yield session
    
    async def register_node(self, node_info: NodeInfo) -> NodeInfo:
        """Register or update a node"""
        async with self.get_session() as session:
            # Check if node exists
            stmt = select(NodeRecord).where(NodeRecord.node_id == node_info.node_id)
            result = await session.execute(stmt)
            existing = result.scalar_one_or_none()
            
            if existing:
                # Update existing node
                existing.base_url = node_info.base_url
                existing.service_type = node_info.service_type
                existing.auth_required = node_info.auth_required
                if node_info.display_name:
                    existing.display_name = node_info.display_name
                if node_info.description:
                    existing.description = node_info.description
                if node_info.node_id in _CREDENTIAL_REF_ONLY_NODES:
                    existing.token = None
                elif node_info.token:
                    existing.token = node_info.token
                if node_info.credential_ref:
                    existing.credential_ref = node_info.credential_ref
                existing.node_metadata = node_info.metadata
            else:
                # Create new node
                node = NodeRecord(
                    node_id=node_info.node_id,
                    service_type=node_info.service_type,
                    base_url=node_info.base_url,
                    display_name=node_info.display_name,
                    description=node_info.description,
                    auth_required=node_info.auth_required,
                    token=(
                        None
                        if node_info.node_id in _CREDENTIAL_REF_ONLY_NODES
                        else node_info.token
                    ),
                    credential_ref=node_info.credential_ref,
                    discovered_at=node_info.discovered_at,
                    last_seen=node_info.last_seen,
                    node_metadata=node_info.metadata,
                    status=NodeStatus.UNKNOWN,
                    consecutive_misses=0,
                )
                session.add(node)
            
            await session.commit()
            return node_info
    
    async def get_node(self, node_id: str) -> Optional[NodeInfo]:
        """Get node by ID"""
        async with self.get_session() as session:
            stmt = select(NodeRecord).where(NodeRecord.node_id == node_id)
            result = await session.execute(stmt)
            record = result.scalar_one_or_none()
            
            if record:
                return NodeInfo(
                    node_id=record.node_id,
                    service_type=record.service_type,
                    base_url=record.base_url,
                    display_name=record.display_name,
                    description=record.description,
                    auth_required=record.auth_required,
                    token=record.token,
                    credential_ref=record.credential_ref,
                    discovered_at=record.discovered_at,
                    last_seen=record.last_seen,
                    metadata=record.node_metadata or {}
                )
            return None
    
    async def list_nodes(self, active_only: bool = False) -> List[NodeInfo]:
        """List all nodes"""
        async with self.get_session() as session:
            stmt = select(NodeRecord).order_by(NodeRecord.node_id)
            
            if active_only:
                # Consider nodes active if seen in last 5 minutes
                cutoff = datetime.utcnow() - timedelta(minutes=5)
                stmt = stmt.where(NodeRecord.last_seen >= cutoff)
            
            result = await session.execute(stmt)
            records = result.scalars().all()
            
            return [
                NodeInfo(
                    node_id=r.node_id,
                    service_type=r.service_type,
                    base_url=r.base_url,
                    display_name=r.display_name,
                    description=r.description,
                    auth_required=r.auth_required,
                    token=r.token,
                    credential_ref=r.credential_ref,
                    discovered_at=r.discovered_at,
                    last_seen=r.last_seen,
                    metadata=r.node_metadata or {}
                )
                for r in records
            ]
    
    async def record_telemetry(
        self,
        telemetry: NodeTelemetry,
        *,
        collection_succeeded: Optional[bool] = None,
        status_reason: Optional[str] = None,
        stale_after_misses: int = 2,
    ) -> NodeTelemetry:
        """Record one collection attempt and update its current-state truth.

        Historical samples stay immutable. A failed attempt is still a sample,
        so a prior healthy row can never remain the newest row indefinitely.
        Two consecutive misses become ``stale`` by default; a source that is
        already known stale remains stale immediately.
        """
        stale_after_misses = max(1, min(int(stale_after_misses), 20))
        collected_at = telemetry.collected_at or telemetry.timestamp or datetime.utcnow()
        if collected_at.tzinfo is not None:
            collected_at = collected_at.astimezone(timezone.utc).replace(tzinfo=None)
        telemetry.timestamp = collected_at
        telemetry.collected_at = collected_at
        async with self.get_session() as session:
            stmt = select(NodeRecord).where(NodeRecord.node_id == telemetry.node_id)
            result = await session.execute(stmt)
            node = result.scalar_one_or_none()
            if node is None:
                raise ValueError(f"cannot record telemetry for unknown node: {telemetry.node_id}")

            if collection_succeeded is None:
                collection_succeeded = telemetry.status not in {
                    NodeStatus.OFFLINE,
                    NodeStatus.STALE,
                    NodeStatus.UNKNOWN,
                }
            if collection_succeeded:
                node.consecutive_misses = 0
                node.last_success_at = collected_at
                node.last_seen = collected_at
            else:
                node.consecutive_misses = int(node.consecutive_misses or 0) + 1
                if (
                    telemetry.status == NodeStatus.STALE
                    or node.consecutive_misses >= stale_after_misses
                ):
                    telemetry.status = NodeStatus.STALE
                    telemetry.freshness_state = "stale"
                else:
                    telemetry.status = NodeStatus.DEGRADED
                    telemetry.freshness_state = "unavailable"
                telemetry.health.status = HealthStatus.UNKNOWN
            telemetry.reason = status_reason or telemetry.reason
            telemetry.health.reason = telemetry.reason
            node.last_attempt_at = collected_at
            node.status = telemetry.status.value
            node.status_reason = telemetry.reason

            metrics = telemetry.metrics.model_dump(mode="json") if telemetry.metrics else {}
            custom_metrics = metrics.get("custom") if isinstance(metrics.get("custom"), dict) else {}

            disk_usage_mb = custom_metrics.get("disk_usage_mb")
            if disk_usage_mb is None:
                # Prefer normalized disk metrics (disk_gb) when available
                disk_gb = metrics.get("disk_gb")
                if disk_gb is not None:
                    try:
                        disk_usage_mb = float(disk_gb) * 1024.0
                    except Exception:
                        disk_usage_mb = None

            tasks_completed = custom_metrics.get("tasks_completed")
            if tasks_completed is None:
                tasks_completed = metrics.get("queue_completed")

            tasks_failed = custom_metrics.get("tasks_failed")

            record = TelemetryRecord(
                node_id=telemetry.node_id,
                timestamp=telemetry.timestamp,
                status=telemetry.status.value if telemetry.status else None,
                health_status=telemetry.health.status.value if telemetry.health and telemetry.health.status else None,
                cpu_percent=metrics.get("cpu_percent"),
                memory_mb=metrics.get("memory_mb"),
                disk_usage_mb=disk_usage_mb,
                queue_depth=metrics.get("queue_depth"),
                tasks_completed=tasks_completed,
                tasks_failed=tasks_failed,
                capabilities=telemetry.capabilities.model_dump(mode="json") if telemetry.capabilities else None,
                relationships=telemetry.relationships.model_dump(mode="json") if telemetry.relationships else None,
                raw_data=telemetry.model_dump(mode="json")
            )
            session.add(record)
            await session.commit()
        return telemetry
    
    async def get_latest_telemetry(self, node_id: str) -> Optional[NodeTelemetry]:
        """Get latest telemetry for a node"""
        async with self.get_session() as session:
            stmt = (
                select(TelemetryRecord)
                .where(TelemetryRecord.node_id == node_id)
                .order_by(TelemetryRecord.timestamp.desc())
                .limit(1)
            )
            result = await session.execute(stmt)
            record = result.scalar_one_or_none()
            
            if record and record.raw_data:
                return NodeTelemetry(**record.raw_data)
            return None

    async def get_current_telemetry(
        self,
        node_id: str,
        *,
        now: Optional[datetime] = None,
    ) -> Optional[NodeTelemetry]:
        """Project current truth from the newest sample plus collection age."""
        async with self.get_session() as session:
            node_result = await session.execute(
                select(NodeRecord).where(NodeRecord.node_id == node_id)
            )
            node = node_result.scalar_one_or_none()
            telemetry_result = await session.execute(
                select(TelemetryRecord)
                .where(TelemetryRecord.node_id == node_id)
                .order_by(TelemetryRecord.timestamp.desc())
                .limit(1)
            )
            record = telemetry_result.scalar_one_or_none()
        if node is None or record is None or not record.raw_data:
            return None

        telemetry = NodeTelemetry(**record.raw_data)
        current = now or datetime.utcnow()
        if current.tzinfo is not None:
            current = current.astimezone(timezone.utc).replace(tzinfo=None)
        collected_at = telemetry.collected_at or telemetry.timestamp
        if collected_at.tzinfo is not None:
            collected_at = collected_at.astimezone(timezone.utc).replace(tzinfo=None)
        metadata = node.node_metadata or {}
        try:
            interval = float(metadata.get("collection_interval_seconds", 10))
            missed_windows = int(metadata.get("stale_after_missed_windows", 2))
        except (TypeError, ValueError):
            interval, missed_windows = 10.0, 2
        threshold = telemetry.freshness_threshold_seconds or max(
            2.0, min(interval * max(1, missed_windows), 86400.0)
        )
        age = max(0.0, (current - collected_at).total_seconds())
        telemetry.freshness_threshold_seconds = float(threshold)
        telemetry.health.freshness_threshold_seconds = float(threshold)
        telemetry.health.age_seconds = round(age, 3)
        telemetry.health.observed_at = telemetry.source_observed_at or collected_at

        persisted_status = str(node.status or NodeStatus.UNKNOWN.value)
        persisted_non_current = persisted_status in {
            NodeStatus.STALE.value,
            NodeStatus.OFFLINE.value,
        }
        if age > float(threshold) or persisted_non_current:
            telemetry.status = (
                NodeStatus.OFFLINE
                if persisted_status == NodeStatus.OFFLINE.value and age <= float(threshold)
                else NodeStatus.STALE
            )
            telemetry.health.status = HealthStatus.UNKNOWN
            telemetry.freshness_state = "stale" if telemetry.status == NodeStatus.STALE else "unavailable"
            telemetry.reason = node.status_reason or (
                "collection_deadline_missed"
                if age > float(threshold)
                else "node_marked_offline"
            )
            telemetry.health.reason = telemetry.reason
        elif telemetry.freshness_state == "unknown":
            telemetry.freshness_state = "fresh"
        return telemetry
    
    async def get_telemetry_history(
        self, 
        node_id: str, 
        hours: int = 1,
        limit: int = DEFAULT_TELEMETRY_HISTORY_LIMIT,
    ) -> List[Dict[str, Any]]:
        """Get a newest-first, hard-capped telemetry history for a node."""
        safe_limit = _bounded_int(
            limit,
            DEFAULT_TELEMETRY_HISTORY_LIMIT,
            1,
            MAX_TELEMETRY_HISTORY_LIMIT,
        )
        async with self.get_session() as session:
            cutoff = datetime.utcnow() - timedelta(hours=hours)
            stmt = (
                select(TelemetryRecord)
                .where(
                    and_(
                        TelemetryRecord.node_id == node_id,
                        TelemetryRecord.timestamp >= cutoff
                    )
                )
                .order_by(TelemetryRecord.timestamp.desc())
                .limit(safe_limit)
            )
            result = await session.execute(stmt)
            records = result.scalars().all()
            
            return [r.raw_data for r in records if r.raw_data]
    
    async def mark_node_offline(self, node_id: str, *, reason: str = "node_marked_offline"):
        """Mark a node offline without rewriting its historical samples."""
        async with self.get_session() as session:
            stmt = select(NodeRecord).where(NodeRecord.node_id == node_id)
            result = await session.execute(stmt)
            node = result.scalar_one_or_none()
            
            if node:
                node.status = NodeStatus.OFFLINE.value
                node.status_reason = str(reason)[:160]
                node.last_attempt_at = datetime.utcnow()
                node.consecutive_misses = int(node.consecutive_misses or 0) + 1
                await session.commit()
    
    async def cleanup_old_telemetry(
        self,
        days: int = 7,
        batch_size: int = DEFAULT_RETENTION_BATCH_SIZE,
    ) -> int:
        """Delete one bounded batch of old telemetry rows without vacuuming."""
        safe_days = _bounded_int(days, 7, 1, 3650)
        safe_batch_size = _bounded_int(
            batch_size,
            DEFAULT_RETENTION_BATCH_SIZE,
            1,
            MAX_RETENTION_BATCH_SIZE,
        )
        async with self.get_session() as session:
            cutoff = datetime.utcnow() - timedelta(days=safe_days)
            candidate_stmt = (
                select(TelemetryRecord.id)
                .where(TelemetryRecord.timestamp < cutoff)
                .order_by(TelemetryRecord.timestamp.asc(), TelemetryRecord.id.asc())
                .limit(safe_batch_size)
            )
            candidate_result = await session.execute(candidate_stmt)
            candidate_ids = list(candidate_result.scalars())
            if not candidate_ids:
                return 0
            await session.execute(
                delete(TelemetryRecord).where(TelemetryRecord.id.in_(candidate_ids))
            )
            await session.commit()
            return len(candidate_ids)
    
    async def close(self):
        """Close database connection"""
        if self.engine:
            await self.engine.dispose()
