# Hapa Telemetry Node Interface Contract

Loopback service at `http://127.0.0.1:8730` with authenticated discovery, registry, telemetry, Overwatch bridge, and Janus snapshot operations; dashboard UI is served by the node.

CLI: `python3 -m hapa_telemetry_node --help`; use `discover`, `list`, `registry`, `graph`, lifecycle commands, `overwatch`, and `janus-push`. `test` executes the live local self-test. Do not treat Janus-pushed snapshots as canonical world state.

## Source manifest synchronization

`python3 -m hapa_telemetry_node.registry_sync --root <approved-source-root>`
previews updates to the local launch registry. Supply an explicit trusted
source root. The default scan is the operator's Desktop. A manifest can
declare a launch command, environment and auto-start preference. Source
discovery alone does not establish permission to activate those settings.

`--write` backs up and replaces the selected registry. Review the diff and
the launch metadata before applying. Registry synchronization itself does
not launch node processes.

Run fixture tests with `HAPA_REGISTRY_PATH`, `HAPA_LAUNCHER_LOG_DIR` and
`HAPA_TELEMETRY_DB_PATH` under a temporary directory and a synthetic
`HAPA_TELEMETRY_TOKEN`. Importing the API module initializes the registry.
