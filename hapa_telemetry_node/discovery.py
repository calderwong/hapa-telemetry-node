"""Node discovery engine for telemetry node"""

import asyncio
import json
import os
import socket
import sys
from pathlib import Path
from typing import List, Dict, Any, Optional
from datetime import datetime
from urllib.parse import urlparse
import logging

import httpx
from zeroconf import Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

from .models import NodeInfo, ServiceType, NodeStatus
from .database import Database

logger = logging.getLogger(__name__)


class NodeDiscovery:
    """Multi-method node discovery engine"""
    
    def __init__(self, db: Database):
        self.db = db
        self.known_ports = {
            8080: ("media", ServiceType.MEDIA),
            8081: ("media", ServiceType.MEDIA),
            8082: ("media", ServiceType.MEDIA),
            8083: ("media", ServiceType.MEDIA),
            8084: ("media", ServiceType.MEDIA),
            8085: ("llada", ServiceType.LLM),
            8723: ("media", ServiceType.MEDIA),
            8726: ("media-hub", ServiceType.HUB),
            8730: ("telemetry", ServiceType.TELEMETRY),
            8731: ("consul", ServiceType.API),
            8732: ("luminastem", ServiceType.UI),
            8741: ("janus-world", ServiceType.API),
            8770: ("hapa-catalog", ServiceType.API),
            8787: ("cultivation", ServiceType.API),
            8891: ("hapa-red-team", ServiceType.API),
            5173: ("vite-dev", ServiceType.UI),
        }
        self.registry_file = Path.home() / ".hapa_nodes.json"
        self.launch_registry_file = Path(os.environ.get(
            "HAPA_REGISTRY_PATH",
            Path.home() / ".hapa_node_registry.json",
        ))
        self.zeroconf = None
        self.browser = None
        
    async def start(self):
        """Start discovery services"""
        # Zeroconf's query scheduler has shown sustained CPU use on macOS even
        # while idle. Registry, manual, and port discovery remain available,
        # so keep mDNS opt-in there and preserve the historical default on
        # other platforms.
        mdns_default = "0" if sys.platform == "darwin" else "1"
        if os.environ.get("HAPA_TELEMETRY_MDNS_ENABLED", mdns_default).strip().lower() not in {"0", "false", "no", "off"}:
            await self._start_mdns()
        else:
            logger.info("mDNS discovery disabled (platform default or HAPA_TELEMETRY_MDNS_ENABLED)")
        
    async def stop(self):
        """Stop discovery services"""
        if self.browser:
            await self.browser.async_cancel()
            self.browser = None
        if self.zeroconf:
            await self.zeroconf.async_close()
            self.zeroconf = None
    
    async def _start_mdns(self):
        """Start mDNS discovery"""
        try:
            self.zeroconf = AsyncZeroconf()
            # Listen for _hapa-node._tcp services
            self.browser = AsyncServiceBrowser(
                self.zeroconf.zeroconf,
                "_hapa-node._tcp.local.",
                handlers=[self._on_service_state_change]
            )
            logger.info("mDNS discovery started")
        except Exception as e:
            logger.error(f"Failed to start mDNS: {e}")
    
    def _on_service_state_change(self, zeroconf: Zeroconf, service_type: str, 
                                 name: str, state_change):
        """Handle mDNS service discovery"""
        try:
            info = zeroconf.get_service_info(service_type, name)
            if info:
                # Extract node info from mDNS service
                addresses = [socket.inet_ntoa(addr) for addr in info.addresses]
                if addresses:
                    host = addresses[0]
                    port = info.port
                    
                    # Extract properties
                    props = info.properties
                    node_id = props.get(b'node_id', name.encode()).decode()
                    service = props.get(b'service_type', b'unknown').decode()
                    
                    # Register discovered node
                    asyncio.create_task(self._register_discovered_node(
                        node_id=node_id,
                        base_url=f"http://{host}:{port}",
                        service_type=service
                    ))
        except Exception as e:
            logger.error(f"Error processing mDNS service: {e}")
    
    async def scan_ports(self, host: str = "127.0.0.1", 
                        port_range: tuple = (8000, 9000)) -> List[NodeInfo]:
        """Scan ports for known services"""
        discovered = []
        launch_candidates = self._load_launch_registry_candidates()
        candidate_ports = set(self.known_ports) | set(launch_candidates)

        # Check every port named by either the legacy defaults or the canonical
        # launch registry. A unique launch definition supplies stable identity
        # when a protected capabilities endpoint cannot do so. Conflicted ports
        # are deliberately left without an identity hint.
        for port in sorted(candidate_ports):
            if await self._check_port(host, port):
                definitions = launch_candidates.get(port, [])
                expected = definitions[0] if len(definitions) == 1 else None
                node_info = await self._probe_node(
                    f"http://{host}:{port}",
                    expected=expected,
                    registry_candidates=[item["node_type"] for item in definitions],
                )
                if node_info:
                    discovered.append(node_info)
                    await self.db.register_node(node_info)
        
        # Scan additional range (selective)
        if len(discovered) < 3:  # Only scan if we haven't found much
            for port in range(port_range[0], min(port_range[0] + 100, port_range[1])):
                if port not in candidate_ports:
                    if await self._check_port(host, port):
                        node_info = await self._probe_node(f"http://{host}:{port}")
                        if node_info:
                            discovered.append(node_info)
                            await self.db.register_node(node_info)
        
        return discovered

    def _load_launch_registry_candidates(self) -> Dict[int, List[Dict[str, Any]]]:
        """Load launch definitions grouped by their declared default port."""
        candidates: Dict[int, List[Dict[str, Any]]] = {}
        if not self.launch_registry_file.exists():
            return candidates

        try:
            data = json.loads(self.launch_registry_file.read_text())
            for registry_key, raw_definition in data.get("nodes", {}).items():
                if not isinstance(raw_definition, dict):
                    continue
                definition = dict(raw_definition)
                definition.setdefault("node_type", registry_key)
                try:
                    port = int(definition.get("default_port"))
                except (TypeError, ValueError):
                    continue
                if 1 <= port <= 65535:
                    candidates.setdefault(port, []).append(definition)
        except Exception as exc:
            logger.warning(f"Failed to read launch registry for discovery: {exc}")

        return candidates

    def _service_type_from_definition(self, definition: Dict[str, Any]) -> ServiceType:
        """Infer the telemetry service family from a launch definition."""
        searchable = " ".join([
            str(definition.get("node_type", "")),
            str(definition.get("display_name", "")),
            " ".join(str(item) for item in definition.get("capabilities", [])),
        ]).lower()
        if any(marker in searchable for marker in ("telemetry", "observability")):
            return ServiceType.TELEMETRY
        if any(marker in searchable for marker in ("llm", "llada", "text-generation")):
            return ServiceType.LLM
        if any(marker in searchable for marker in ("media", "image", "video", "generation")):
            return ServiceType.MEDIA
        if any(marker in searchable for marker in ("hub", "router", "routing")):
            return ServiceType.HUB
        if any(marker in searchable for marker in ("ui", "viewer", "dashboard", "studio")):
            return ServiceType.UI
        return ServiceType.API
    
    async def _check_port(self, host: str, port: int) -> bool:
        """Check if a port is open"""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=0.5
            )
            writer.close()
            await writer.wait_closed()
            return True
        except (asyncio.TimeoutError, ConnectionRefusedError, OSError):
            return False
    
    async def _probe_node(
        self,
        base_url: str,
        expected: Optional[Dict[str, Any]] = None,
        registry_candidates: Optional[List[str]] = None,
    ) -> Optional[NodeInfo]:
        """Probe a URL to identify node type"""
        async with httpx.AsyncClient(timeout=5.0) as client:
            try:
                # Try health endpoint
                resp = await client.get(f"{base_url}/health")
                if resp.status_code == 200:
                    health_data = resp.json()
                    
                    # Try to get capabilities
                    caps = None
                    expected_node_id = expected.get("node_type") if expected else None
                    node_id = health_data.get("node_id") or expected_node_id or base_url.replace("http://", "").replace(":", "_")
                    service_type = self._service_type_from_definition(expected) if expected else ServiceType.UNKNOWN
                    capabilities_status = None
                    
                    for capabilities_path in ("/v1/capabilities", "/capabilities"):
                        try:
                            cap_resp = await client.get(f"{base_url}{capabilities_path}")
                            capabilities_status = cap_resp.status_code
                            if cap_resp.status_code == 200:
                                caps = cap_resp.json()
                                reported_node_id = caps.get("node_id")
                                if reported_node_id:
                                    node_id = reported_node_id
                                detected_service_type = self._detect_service_type(caps)
                                if detected_service_type != ServiceType.UNKNOWN:
                                    service_type = detected_service_type
                                break
                        except Exception:
                            continue

                    generic_node_ids = {
                        base_url.replace("http://", "").replace(":", "_"),
                        base_url.replace("https://", "").replace(":", "_"),
                    }
                    if expected_node_id and node_id in generic_node_ids:
                        node_id = expected_node_id

                    is_vmlx_gateway = (
                        health_data.get("gateway_port") is not None
                        and "single_model_mode" in health_data
                        and "backends" in health_data
                    )
                    if is_vmlx_gateway:
                        node_id = "vmlx-gateway"
                        service_type = ServiceType.LLM
                    
                    # Detect service type from health/capabilities
                    if "media" in base_url or "8723" in base_url:
                        service_type = ServiceType.MEDIA
                    elif "llada" in base_url or "8085" in base_url:
                        service_type = ServiceType.LLM
                    elif "hub" in base_url or "8726" in base_url:
                        service_type = ServiceType.HUB
                    elif "telemetry" in base_url or "8730" in base_url:
                        service_type = ServiceType.TELEMETRY
                    elif "consul" in base_url or "8731" in base_url:
                        service_type = ServiceType.API
                    elif "luminastem" in base_url or "8732" in base_url:
                        service_type = ServiceType.UI
                    elif "janus" in base_url or "8741" in base_url:
                        service_type = ServiceType.API
                    elif "catalog" in base_url or "8770" in base_url or health_data.get("node_id") == "hapa-catalog-node":
                        service_type = ServiceType.API
                    elif "8891" in base_url or node_id == "hapa-red-team-node":
                        service_type = ServiceType.API

                    hrt = node_id == "hapa-red-team-node"
                    metadata = {"health": health_data, "capabilities": caps}
                    if expected:
                        metadata["launch_registry"] = {
                            "node_type": expected.get("node_type"),
                            "canonical_id": expected.get("canonical_id"),
                            "capabilities": expected.get("capabilities", []),
                            "source_manifest": expected.get("source_manifest"),
                        }
                    if registry_candidates and len(registry_candidates) > 1:
                        metadata["launch_registry_candidates"] = registry_candidates
                    credential_ref = None
                    if hrt:
                        metadata.update(
                            {
                                "telemetry_contract_required": True,
                                "collection_interval_seconds": 10,
                                "stale_after_missed_windows": 2,
                            }
                        )
                        credential_ref = "env:HAPA_RED_TEAM_TELEMETRY_TOKEN"
                    
                    return NodeInfo(
                        node_id=node_id,
                        service_type=service_type,
                        base_url=base_url,
                        display_name=(caps.get("display_name") or caps.get("service")) if caps else (health_data.get("display_name") or health_data.get("service") or ("vMLX Gateway" if is_vmlx_gateway else None) or (expected.get("display_name") if expected else None) or node_id),
                        description=(
                            "Local-first agent-native retail and distribution operating environment. "
                            "Registry-linked Operator Shells carry scoped catalog, inventory, forecast, "
                            "purchasing, logistics, marketing, ecommerce, capital, governed actions, "
                            "outcomes, and learning."
                            if node_id == "hapa-catalog-node"
                            else (
                                "External local inference gateway owned by the installed vMLX desktop application."
                                if is_vmlx_gateway
                                else (expected.get("description") if expected else None)
                            )
                        ),
                        auth_required=(
                            capabilities_status == 401
                            or bool(expected and expected.get("auth_type", "bearer") not in {"none", "public"})
                        ),
                        credential_ref=credential_ref,
                        metadata=metadata,
                    )
            except Exception as e:
                logger.debug(f"Failed to probe {base_url}: {e}")
        
        return None
    
    def _detect_service_type(self, capabilities: Dict[str, Any]) -> ServiceType:
        """Detect service type from capabilities"""
        if "modalities" in capabilities:
            if "image" in capabilities["modalities"]:
                return ServiceType.MEDIA
        
        if "model" in capabilities or "llm" in str(capabilities).lower():
            return ServiceType.LLM
        
        if "hub" in str(capabilities).lower():
            return ServiceType.HUB
        
        service = capabilities.get("service", "").lower()
        if "media" in service:
            return ServiceType.MEDIA
        elif "llm" in service or "llada" in service:
            return ServiceType.LLM
        elif "hub" in service:
            return ServiceType.HUB
        elif "telemetry" in service:
            return ServiceType.TELEMETRY
        
        return ServiceType.UNKNOWN
    
    async def read_registry(self) -> List[NodeInfo]:
        """Read nodes from shared registry file"""
        discovered = []
        
        if self.registry_file.exists():
            try:
                data = json.loads(self.registry_file.read_text())
                for node_data in data.get("nodes", []):
                    node_info = NodeInfo(
                        node_id=node_data["node_id"],
                        service_type=ServiceType(node_data.get("service_type", "unknown")),
                        base_url=node_data["base_url"],
                        display_name=node_data.get("display_name"),
                        description=node_data.get("description"),
                        auth_required=node_data.get("auth_required", True),
                        token=node_data.get("token"),
                        credential_ref=node_data.get("credential_ref"),
                        metadata=node_data.get("metadata", {})
                    )
                    discovered.append(node_info)
                    await self.db.register_node(node_info)
            except Exception as e:
                logger.error(f"Failed to read registry: {e}")
        
        return discovered
    
    async def write_registry(self, nodes: List[NodeInfo]):
        """Write nodes to shared registry file"""
        try:
            data = {
                "updated_at": datetime.utcnow().isoformat(),
                "nodes": [
                    {
                        "node_id": node.node_id,
                        "service_type": node.service_type.value,
                        "base_url": node.base_url,
                        "display_name": node.display_name,
                        "description": node.description,
                        "auth_required": node.auth_required,
                        "credential_ref": node.credential_ref,
                        "metadata": node.metadata
                    }
                    for node in nodes
                ]
            }
            self.registry_file.write_text(json.dumps(data, indent=2))
        except Exception as e:
            logger.error(f"Failed to write registry: {e}")
    
    async def discover_all(self) -> List[NodeInfo]:
        """Run all discovery methods"""
        all_nodes = []

        # Read registry
        registry_nodes = await self._filter_live_cached_nodes(await self.read_registry())

        # Scan ports
        scanned_nodes = await self.scan_ports()

        # The discovery file is a cache, not an authority. Prefer the freshly
        # scanned identity at a URL so old anonymous 127.0.0.1_PORT entries are
        # replaced when the launch registry can now name that service.
        by_url = {node.base_url: node for node in registry_nodes}
        for node in scanned_nodes:
            by_url[node.base_url] = node

        # A node ID should identify one current endpoint. Prefer scanned data
        # when duplicate historical cache records disagree.
        by_id: Dict[str, NodeInfo] = {}
        scanned_ids = {node.node_id for node in scanned_nodes}
        for node in by_url.values():
            if node.node_id not in by_id or node.node_id in scanned_ids:
                by_id[node.node_id] = node
        all_nodes = list(by_id.values())
        
        # Update registry with discoveries
        if all_nodes:
            await self.write_registry(all_nodes)
        
        return all_nodes

    async def _filter_live_cached_nodes(self, nodes: List[NodeInfo]) -> List[NodeInfo]:
        """Re-probe localhost cache records and drop stale/non-Hapa endpoints."""
        live_nodes = []
        port_results: Dict[int, bool] = {}
        launch_candidates = self._load_launch_registry_candidates()
        for node in nodes:
            parsed = urlparse(node.base_url)
            if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or not parsed.port:
                live_nodes.append(node)
                continue
            if parsed.port not in port_results:
                port_results[parsed.port] = await self._check_port(parsed.hostname, parsed.port)
            if not port_results[parsed.port]:
                continue
            definitions = launch_candidates.get(parsed.port, [])
            refreshed = await self._probe_node(
                node.base_url,
                expected=definitions[0] if len(definitions) == 1 else None,
                registry_candidates=[item["node_type"] for item in definitions],
            )
            if refreshed:
                live_nodes.append(refreshed)
        return live_nodes
    
    async def _register_discovered_node(self, node_id: str, base_url: str, 
                                       service_type: str):
        """Register a discovered node"""
        try:
            # Probe for more details
            node_info = await self._probe_node(base_url)
            if not node_info:
                node_info = NodeInfo(
                    node_id=node_id,
                    service_type=ServiceType(service_type),
                    base_url=base_url
                )
            
            await self.db.register_node(node_info)
            logger.info(f"Registered node: {node_id} at {base_url}")
        except Exception as e:
            logger.error(f"Failed to register node {node_id}: {e}")
