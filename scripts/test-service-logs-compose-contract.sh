#!/usr/bin/env bash
set -euo pipefail

docker compose --profile service-logs -p service-logs-contract config --format json |
    python3 -c '
import json
import os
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
trial_command = [*command, "-f", "docker-compose.keycloak-service-logs.yaml"]
trial = json.loads(subprocess.check_output([*trial_command, "config", "--format", "json"]))
browser = Path("service-proxy/service-logs.braingeneers.gi.ucsc.edu").resolve()
assert edge_policy(trial) == browser

test_image = "example.invalid/service-proxy@sha256:" + "0" * 64
environment = dict(os.environ, MISSION_CONTROL_KEYCLOAK_EDGE_IMAGE=test_image)
machine_command = [*trial_command, "-f", "docker-compose.keycloak-machine.yaml"]

def machine_model(*args):
    return json.loads(subprocess.check_output(
        [*machine_command, *args, "config", "--format", "json"], env=environment,
    ))

machine_prepared = machine_model()
active = machine_model("-f", "docker-compose.keycloak-service-logs-machine.yaml")
default_environment = dict(os.environ)
default_environment.pop("MISSION_CONTROL_KEYCLOAK_EDGE_IMAGE", None)
default_environment.pop("MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE", None)
published = json.loads(subprocess.check_output(
    [*machine_command, "config", "--format", "json"], env=default_environment,
))
assert re.fullmatch(r"braingeneers/service-proxy:[\w.-]+@sha256:[0-9a-f]{64}",
                    published["services"]["service-proxy"]["image"])
assert edge_policy(machine_prepared) == browser
assert edge_policy(active) == Path("service-proxy/service-logs-machine.conf").resolve()
assert active["services"]["service-proxy"]["image"] == test_image
assert all(machine_prepared["services"][name] == definition for name, definition in trial["services"].items()
           if name != "service-proxy")
assert all(active["services"][name] == definition for name, definition in machine_prepared["services"].items()
           if name != "service-proxy")
prepared_edge = machine_prepared["services"]["service-proxy"]
active_edge = active["services"]["service-proxy"]
assert {key: value for key, value in active_edge.items() if key != "volumes"} == {
    key: value for key, value in prepared_edge.items() if key != "volumes"
}
before = {volume["target"]: volume for volume in prepared_edge["volumes"]}
after = {volume["target"]: volume for volume in active_edge["volumes"]}
assert all(after[key] == value for key, value in before.items() if key != target)
assert set(after) - set(before) == {
    "/etc/nginx/vhost.d/keycloak-bearer-dispatch.js",
    "/etc/nginx/vhost.d/keycloak-machine-validator-headers.conf",
}
network = "keycloak-machine-validation"
validator_name = "oauth2-proxy-keycloak-machine"
validator = active["services"][validator_name]
assert active["networks"][network]["internal"] is True
assert {name for name, service in active["services"].items() if network in service.get("networks", {})} == {
    "service-proxy", validator_name,
}
assert active_edge["networks"][network]["aliases"] == ["oauth2.braingeneers.gi.ucsc.edu"]
assert validator["read_only"] and set(validator["networks"]) == {network}
assert not any(validator.get(key) for key in ("ports", "environment", "env_file", "secrets"))

rollback_image = "nginxproxy/nginx-proxy@sha256:" + "1" * 64
rollback_environment = dict(os.environ, MISSION_CONTROL_KEYCLOAK_ROLLBACK_IMAGE=rollback_image)
rollback = json.loads(subprocess.check_output(
    [*trial_command, "-f", "docker-compose.keycloak-edge-rollback.yaml", "config", "--format", "json"],
    env=rollback_environment,
))
stock = json.loads(subprocess.check_output(
    [*trial_command, "-f", "docker-compose.keycloak-edge-rollback.yaml", "config", "--format", "json"],
    env=default_environment,
))
assert re.fullmatch(r"nginxproxy/nginx-proxy@sha256:[0-9a-f]{64}",
                    stock["services"]["service-proxy"]["image"])
trial["services"]["service-proxy"]["image"] = rollback_image
assert rollback == trial, "Stock edge rollback must restore the browser trial with only the image changed"
print("Service logs collection, storage, and authenticated ingress wiring passed")
'
