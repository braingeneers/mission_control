#!/usr/bin/env bash
set -euo pipefail

SERVICE_LOGS_SERVICES=uploader,data-explorer SERVICE_LOGS_READER_EMAILS=reader@example.edu \
    docker compose --profile service-logs -p service-logs-contract config --format json |
    python3 -c '
import json
import re
import sys

config = json.load(sys.stdin)
services = config["services"]
web = services["service-logs"]
collector = services["service-logs-collector"]
assert web["image"] == collector["image"]
assert re.fullmatch(r"braingeneers/service-logs:[\w.-]+@sha256:[0-9a-f]{64}", web["image"])
assert "build" not in web and "build" not in collector
assert web["profiles"] == collector["profiles"] == ["service-logs"]
assert web["environment"]["SERVICE_LOGS_SERVICES"] == collector["environment"]["SERVICE_LOGS_SERVICES"]
assert "SERVICE_LOGS_READER_EMAILS" not in collector["environment"]
assert collector["environment"]["SERVICE_LOGS_PROJECT"] == "service-logs-contract"
assert collector["network_mode"] == "none"
assert set(web["networks"]) == {"service-logs-ingress"}
assert {name for name, service in services.items() if "service-logs-ingress" in service.get("networks", {})} == {
    "service-proxy", "service-logs",
}
assert config["networks"]["service-logs-ingress"]["internal"] is True
assert "ports" not in web and "ports" not in collector
assert all(service["read_only"] and "ALL" in service["cap_drop"] for service in (web, collector))
assert [(v["source"], v["target"], v.get("read_only")) for v in web["volumes"]] == [
    ("service-logs-snapshots", "/snapshots", True)
]
assert {(v["source"], v["target"], v.get("read_only", False)) for v in collector["volumes"]} == {
    ("/var/run/docker.sock", "/var/run/docker.sock", True),
    ("service-logs-snapshots", "/snapshots", False),
}
assert config["volumes"]["service-logs-snapshots"]["driver_opts"]["type"] == "tmpfs"
print("Service logs collection, storage, and authenticated ingress wiring passed")
'
