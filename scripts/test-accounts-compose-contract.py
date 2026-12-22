#!/usr/bin/env python3
"""Check Accounts deployment isolation without provisioning any credentials."""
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


def users(services, source):
    return {name for name, settings in services.items()
            if any(m.get("source") == source for m in settings.get("volumes", []))}


base = render()
service = "accounts-console"
worker = "accounts-github-worker"
assert worker not in base["services"]
assert not any("GITHUB" in k for k in base["services"][service]["environment"])
assert users(base["services"], "accounts-console-state") == {service}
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
    assert job["depends_on"][service]["condition"] == "service_healthy"
    assert set(job["networks"]) == {"accounts-github-egress"}
    assert not any("accounts-github-egress" in s.get("networks", {})
                   for name, s in services.items() if name != worker)
    assert users(services, "accounts-github-login") == {service}
    assert users(services, "accounts-github-members") == {worker}
    assert users(services, "accounts-console-state") == {service, worker}
    assert users(services, "accounts-worker-session") == {service, worker}
    for name in ("accounts-github-login", "accounts-github-members"):
        assert model["volumes"][name]["external"] and model["volumes"][name]["name"] == f"braingeneers-{name}"
    tmpfs = model["volumes"]["accounts-worker-session"]["driver_opts"]
    assert tmpfs["type"] == "tmpfs" and "mode=0700" in tmpfs["o"]
    assert mounts(job) == {
        "/state": ("accounts-console-state", False),
        "/run/github-members": ("accounts-github-members", True),
        "/run/accounts-worker": ("accounts-worker-session", True),
    }
    assert mounts(web)["/run/github-login"] == ("accounts-github-login", True)
    assert mounts(web)["/run/accounts-worker"] == ("accounts-worker-session", False)
    assert mounts(web)["/state"] == ("accounts-console-state", False)
    for key in ("ACCOUNTS_ADMIN_CLIENT_ID", "ACCOUNTS_KEYCLOAK_ISSUER"):
        assert job["environment"][key] == web["environment"][key]
    assert web["environment"]["ACCOUNTS_GITHUB_LOGIN_FILE"] == "/run/github-login/login.json"
    assert "ACCOUNTS_GITHUB_LOGIN_FILE" not in job["environment"]
    assert "ACCOUNTS_GITHUB_KEY_FILE" not in web["environment"]
    assert job["environment"]["ACCOUNTS_GITHUB_KEY_FILE"] == "/run/github-members/private-key.pem"
    assert job["environment"]["ACCOUNTS_GITHUB_APP_FILE"] == "/run/github-members/app.json"
    assert job["environment"]["ACCOUNTS_ADMIN_SECRET_FILE"] == "/run/accounts-worker/client-secret"
    assert job["environment"]["ACCOUNTS_GROUPS_FILE"] == "/run/accounts-worker/groups.json"
    assert job["environment"].get("VIRTUAL_HOST") is None

print("Accounts base and both GitHub pilot configurations passed isolation checks.")
