#!/usr/bin/env bash
set -euo pipefail

docker compose --profile service-logs -p service-logs-contract config --format json |
    python3 -c '
import json
from pathlib import Path
import re
import subprocess
import sys

config = json.load(sys.stdin)
services = config["services"]
web = services["service-logs"]
collector = services["service-logs-collector"]
assert web["image"] == collector["image"]
assert re.fullmatch(r"braingeneers/service-logs:[\w.-]+@sha256:[0-9a-f]{64}", web["image"])
assert "build" not in web and "build" not in collector
assert web["profiles"] == collector["profiles"] == ["service-logs"]
assert not any(key.startswith("SERVICE_LOGS_") for key in web["environment"])
assert collector["environment"] == {"SERVICE_LOGS_PROJECT": "service-logs-contract"}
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

target = "/etc/nginx/vhost.d/service-logs.braingeneers.gi.ucsc.edu"

def edge_policy(model):
    mounts = [volume for volume in model["services"]["service-proxy"]["volumes"] if volume["target"] == target]
    assert len(mounts) == 1, "Service Logs requires one explicit vhost policy mount"
    [mount] = mounts
    assert mount["type"] == "bind" and mount["read_only"]
    return Path(mount["source"]).resolve()

baseline = Path("service-proxy/default").resolve()
assert edge_policy(config) == baseline
command = [
    "docker", "compose", "--profile", "service-logs", "-p", "service-logs-contract",
    "-f", "docker-compose.yaml", "-f", "docker-compose.keycloak-browser.yaml",
]
prepared = json.loads(subprocess.check_output([*command, "config", "--format", "json"]))
assert edge_policy(prepared) == baseline
trial = json.loads(subprocess.check_output([
    *command, "-f", "docker-compose.keycloak-service-logs.yaml", "config", "--format", "json",
]))
assert edge_policy(trial) == Path("service-proxy/service-logs.braingeneers.gi.ucsc.edu").resolve()
print("Service logs collection, storage, and authenticated ingress wiring passed")
'
