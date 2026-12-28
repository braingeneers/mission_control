#!/usr/bin/env python3
"""Operator only. Enable the staged Accounts GitHub pilot on GI for the first time."""
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
CONSOLE = "accounts-console"
WORKER = "accounts-github-worker"
GATEWAY = "oauth2-proxy-keycloak"
EDGE = "service-proxy"
UP = ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", "--wait"]
SNAPSHOT = """
import sqlite3, sys
source = sqlite3.connect("file:/state/audit.sqlite?mode=ro", uri=True)
snapshot = sqlite3.connect(":memory:")
source.backup(snapshot)
sys.stdout.buffer.write(snapshot.serialize())
"""


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def compose_commands():
    # Keep the shared edge's live overlay order, including unrelated routes.
    labels = json.loads(output("docker", "inspect", "--format", "{{json .Config.Labels}}", EDGE))
    files = [Path(path).resolve() for path in labels["com.docker.compose.project.config_files"].split(",")]
    if files[0] != ROOT / "docker-compose.yaml" or any(path.parent != ROOT for path in files):
        raise SystemExit("Run from the checkout that owns the running service-proxy.")
    compose = ["docker", "compose", "-p", labels["com.docker.compose.project"], "--profile", "keycloak-pilot"]
    edge = compose + [arg for path in files for arg in ("-f", str(path))]
    base = compose + ["-f", str(files[0])]
    accounts = base + ["-f", str(ROOT / "docker-compose.accounts-github.yaml")]
    if output(*accounts, "ps", "-aq", WORKER):
        raise SystemExit("A GitHub worker already exists. Review its state before any further changes.")
    for command, service in ((edge, EDGE), (base, GATEWAY)):
        image = json.loads(output(*command, "config", "--format", "json", service))["services"][service]["image"]
        container = output(*command, "ps", "-q", service)
        if (not container or output("docker", "inspect", "-f", "{{.Image}}", container)
                != output("docker", "image", "inspect", "-f", "{{.Id}}", image)):
            raise SystemExit(f"Cannot preserve the running {service} image. Check the active Compose configuration.")
    return base, edge, accounts


def backup(base):
    directory = Path.home() / ".local/state/mission-control/accounts-backups"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, prefix="before-github-", suffix=".sqlite", delete=False) as file:
        subprocess.run([*base, "exec", "-T", CONSOLE, "python", "-c", SNAPSHOT], stdout=file, check=True)
        os.fsync(file.fileno())
    with closing(sqlite3.connect(Path(file.name).as_uri() + "?mode=ro", uri=True)) as db:
        if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone()):
            raise SystemExit("Accounts backup failed integrity checks.")
        if db.execute("SELECT 1 FROM membership_events WHERE outcome='Unknown' LIMIT 1").fetchone():
            raise SystemExit("Resolve unfinished Accounts changes before activation.")
        if (db.execute("SELECT 1 FROM sqlite_master WHERE name='github_access'").fetchone()
                and db.execute("SELECT 1 FROM github_access LIMIT 1").fetchone()):
            raise SystemExit("GitHub state already exists. Review it before starting the worker.")
    print(f"Verified private Accounts backup at {file.name}", flush=True)


def check_callback():
    # Neither proxy has a Compose readiness check. Never follow a login redirect.
    for _ in range(20):
        connection = HTTPSConnection("accounts.braingeneers.gi.ucsc.edu", timeout=5)
        try:
            connection.request("GET", "/connect/github/callback")
            response = connection.getresponse()
            policy = response.getheader("Referrer-Policy", "").split(",")[-1].strip().lower()
            if response.status == 401 and response.getheader("Location") is None and policy == "no-referrer":
                return
        except (HTTPException, OSError):
            pass
        finally:
            connection.close()
        time.sleep(2)
    raise SystemExit("Expected 401, no redirect and Referrer-Policy no-referrer on the GitHub callback. "
                     "Check both proxies before continuing.")


def main():
    os.chdir(ROOT)
    base, edge, accounts = compose_commands()
    subprocess.run([*accounts, "pull", CONSOLE], check=True)
    backup(base)
    # Both consumers have the same immutable pin. The provider check only reads
    # GitHub. GI's Compose 2.18 accepts --pull never on up, not on run.
    subprocess.run([*accounts, "run", "--rm", "--no-deps", "-T", WORKER,
                    "python", "-m", "github_worker", "--check"], check=True)
    subprocess.run([*base, *UP, GATEWAY], check=True)
    subprocess.run([*edge, *UP, EDGE], check=True)
    check_callback()
    subprocess.run([*accounts, *UP, CONSOLE], check=True)
    subprocess.run([*accounts, *UP, WORKER], check=True)
    check_callback()
    print("Accounts is ready for the owner test at https://accounts.braingeneers.gi.ucsc.edu/ → My access.")


if __name__ == "__main__":
    main()
