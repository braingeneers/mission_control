#!/usr/bin/env python3
"""Check Accounts credential and deployment wiring without provisioning any credentials."""
import json
from pathlib import Path
import re
import subprocess


def render(*overrides):
    command = ["docker", "compose", "--profile", "keycloak-pilot", "-p", "accounts-contract"]
    for name in ("docker-compose.yaml", *overrides):
        command += ["-f", name]
    return json.loads(subprocess.check_output(command + ["config", "--format", "json"],
                                              cwd=Path(__file__).resolve().parents[1]))


def mounts(service):
    return {m["target"]: (m["source"], m.get("read_only", False)) for m in service.get("volumes", [])}


base = render()
service = "accounts-console"
worker = "accounts-github-worker"
assert worker not in base["services"]
assert not any("GITHUB" in k for k in base["services"][service]["environment"])
assert "accounts-console-state" not in base["volumes"]
assert mounts(base["services"][service]) == {
    "/local": ("local", False), "/replicated": ("replicated", False), "/secrets": ("secrets", True),
}
assert "accounts-github-login" not in base["volumes"]
assert "accounts-github-members" not in base["volumes"]
assert re.fullmatch(r"braingeneers/accounts-console:\d{8}-[a-f0-9]{12}@sha256:[a-f0-9]{64}",
                    base["services"][service]["image"])

overlays = (
    "keycloak-browser", "keycloak-service-logs", "keycloak-machine", "keycloak-service-logs-machine",
    "keycloak-workstation", "keycloak-service-logs-workstation", "keycloak-token-portal",
)
for prior in ([], [f"docker-compose.{name}.yaml" for name in overlays]):
    model = render(*prior, "docker-compose.accounts-github.yaml")
    services = model["services"]
    web, job = services[service], services[worker]
    assert web["image"] == job["image"] == base["services"][service]["image"]
    assert "build" not in web and "build" not in job
    assert web["profiles"] == job["profiles"] == ["keycloak-pilot"]
    assert job["command"] == ["python", "-m", "github_worker", "--run"]
    assert "ports" not in job and "expose" not in job and job["read_only"]
    assert job["cap_drop"] == ["ALL"]
    assert "healthcheck" in job
    for consumer in (web, job):
        assert consumer["depends_on"]["secret-fetcher"]["condition"] == "service_healthy"
    assert mounts(web) == mounts(base["services"][service])
    assert mounts(job) == {"/local": ("local", False), "/secrets": ("secrets", True)}
    assert "accounts_storage import LIVE" in job["healthcheck"]["test"][-1]
    assert model["volumes"]["secrets"]["driver_opts"]["type"] == "tmpfs"
    assert set(job["networks"]) == {"accounts-github-egress"}
    assert not any("accounts-github-egress" in s.get("networks", {})
                   for name, s in services.items() if name != worker)
    assert "accounts-console-state" not in model["volumes"]
    assert not {"accounts-worker-session", "accounts-github-login", "accounts-github-members"} & set(model["volumes"])
    for key in ("ACCOUNTS_ADMIN_CLIENT_ID", "ACCOUNTS_KEYCLOAK_ISSUER",
                "ACCOUNTS_ADMIN_SECRET_FILE", "ACCOUNTS_GROUPS_FILE"):
        assert job["environment"][key] == web["environment"][key]
    assert job["environment"]["ACCOUNTS_ADMIN_SECRET_FILE"] == "/secrets/accounts-console/client-secret"
    assert job["environment"]["ACCOUNTS_GROUPS_FILE"] == "/secrets/accounts-console/groups.json"
    assert {k: v for k, v in web["environment"].items() if k.startswith("ACCOUNTS_GITHUB_")} == {
        "ACCOUNTS_GITHUB_CLIENT_ID_FILE": "/secrets/accounts-github/oauth-client-id",
        "ACCOUNTS_GITHUB_CLIENT_SECRET_FILE": "/secrets/accounts-github/oauth-client-secret",
    }
    assert {k: v for k, v in job["environment"].items() if k.startswith("ACCOUNTS_GITHUB_")} == {
        "ACCOUNTS_GITHUB_APP_ID": "6370276",
        "ACCOUNTS_GITHUB_INSTALLATION_ID": "196750759",
        "ACCOUNTS_GITHUB_KEY_FILE": "/secrets/accounts-github/private-key.pem",
    }
    assert "ACCOUNTS_WORKER_SESSION_DIR" not in web["environment"]
    assert job["environment"].get("VIRTUAL_HOST") is None

print("Accounts base and both GitHub pilot configurations passed secret-fetcher wiring checks.")
