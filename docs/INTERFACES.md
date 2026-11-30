# Hapa Telemetry Node Interface Contract

Loopback service at `http://127.0.0.1:8730` with authenticated discovery, registry, telemetry, Overwatch bridge, and Janus snapshot operations; dashboard UI is served by the node.

CLI: `python3 -m hapa_telemetry_node --help`; use `discover`, `list`, `registry`, `graph`, lifecycle commands, `overwatch`, and `janus-push`. `test` executes the live local self-test. Do not treat Janus-pushed snapshots as canonical world state.
