import asyncio

import hapa_telemetry_node.discovery as discovery_module
from hapa_telemetry_node.discovery import NodeDiscovery


def test_mdns_can_be_disabled_without_disabling_port_or_registry_discovery(monkeypatch):
    monkeypatch.setenv("HAPA_TELEMETRY_MDNS_ENABLED", "0")
    discovery = NodeDiscovery(db=object())
    called = False

    async def start_mdns():
        nonlocal called
        called = True

    monkeypatch.setattr(discovery, "_start_mdns", start_mdns)
    asyncio.run(discovery.start())
    assert called is False
    assert discovery.known_ports[8730][0] == "telemetry"
    assert discovery.known_ports[8891][0] == "hapa-red-team"


def test_mdns_defaults_off_on_macos_but_can_be_explicitly_enabled(monkeypatch):
    monkeypatch.delenv("HAPA_TELEMETRY_MDNS_ENABLED", raising=False)
    monkeypatch.setattr(discovery_module.sys, "platform", "darwin")
    discovery = NodeDiscovery(db=object())
    calls = []

    async def start_mdns():
        calls.append("mdns")

    monkeypatch.setattr(discovery, "_start_mdns", start_mdns)
    asyncio.run(discovery.start())
    assert calls == []

    monkeypatch.setenv("HAPA_TELEMETRY_MDNS_ENABLED", "1")
    asyncio.run(discovery.start())
    assert calls == ["mdns"]


def test_discovery_stop_cancels_async_browser_before_closing_zeroconf():
    events = []

    class Browser:
        async def async_cancel(self):
            events.append("browser")

    class Zeroconf:
        async def async_close(self):
            events.append("zeroconf")

    discovery = NodeDiscovery(db=object())
    discovery.browser = Browser()
    discovery.zeroconf = Zeroconf()
    asyncio.run(discovery.stop())
    assert events == ["browser", "zeroconf"]
    assert discovery.browser is None
    assert discovery.zeroconf is None
