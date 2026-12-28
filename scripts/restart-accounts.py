#!/usr/bin/env python3
"""Operator only. Move the staged pilot once, then update the active Accounts services."""
import argparse
import fcntl
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import subprocess
import time


ROOT = Path(__file__).resolve().parents[1]
CONSOLE = "accounts-console"
WORKER = "accounts-github-worker"
GATEWAY = "oauth2-proxy-keycloak"
EDGE = "service-proxy"
UP = ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", "--wait"]
RUN = ["run", "--rm", "--no-deps", "-T"]
BASE = ROOT / "docker-compose.yaml"
GITHUB = ROOT / "docker-compose.accounts-github.yaml"


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def run(*args):
    subprocess.run(args, check=True)


def live_config(container):
    labels = json.loads(output("docker", "inspect", "--format", "{{json .Config.Labels}}", container))
    files = [Path(path).resolve() for path in labels["com.docker.compose.project.config_files"].split(",")]
    if files[0] != BASE or any(path.parent != ROOT for path in files):
        raise SystemExit(f"Run from the checkout that owns {container}.")
    return labels["com.docker.compose.project"], files


def compose(project, files):
    return ["docker", "compose", "-p", project, "--profile", "keycloak-pilot",
            *(arg for path in files for arg in ("-f", str(path)))]


def proxy_commands(project):
    # The shared edge must retain every other site's live overlay and image.
    edge_project, files = live_config(EDGE)
    if edge_project != project:
        raise SystemExit("Accounts and service-proxy belong to different projects.")
    base, edge = compose(project, [BASE]), compose(project, files)
    for command, service in ((edge, EDGE), (base, GATEWAY)):
        image = json.loads(output(*command, "config", "--format", "json", service))["services"][service]["image"]
        container = output(*command, "ps", "-q", service)
        if (not container or output("docker", "inspect", "-f", "{{.Image}}", container)
                != output("docker", "image", "inspect", "-f", "{{.Id}}", image)):
            raise SystemExit(f"Cannot preserve the running {service} image. Check the active Compose configuration.")
    return base, edge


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


def activate(project, accounts, container, legacy):
    base, edge = proxy_commands(project)
    print("First GitHub activation updates both sign-in proxies and starts the membership worker.", flush=True)
    run(*accounts, "pull", CONSOLE)
    mount = ["-v", f"{legacy}:/legacy:ro"] if legacy else []
    run(*accounts, *RUN, *mount, CONSOLE, "python", "-m", "accounts_storage", "check")
    # Both consumers share an immutable pin. GI Compose 2.18 supports --pull
    # never on up, not run. The provider preflight makes only read requests.
    run(*accounts, *RUN, WORKER, "python", "-m", "github_worker", "--check")
    run(*base, *UP, GATEWAY)
    run(*edge, *UP, EDGE)
    check_callback()
    if legacy:
        # Quiesce the only writer before copying. Preserve the original volume.
        run("docker", "stop", "--time", "35", container)
        try:
            run(*accounts, *RUN, "--user", "0:0", *mount, CONSOLE, "python", "-m", "accounts_storage", "migrate")
        except subprocess.CalledProcessError:
            run("docker", "start", container)
            raise
    run(*accounts, *UP, CONSOLE)
    run(*accounts, *UP, WORKER)
    check_callback()
    print("Accounts is ready for the owner test at https://accounts.braingeneers.gi.ucsc.edu/ → My access.")


def update(activate_github):
    container = output("docker", "compose", "--profile", "keycloak-pilot", "-f", str(BASE), "ps", "-q", CONSOLE)
    if len(container.splitlines()) != 1:
        raise SystemExit("Expected one running Accounts console. Check the deployment before updating.")
    project, files = live_config(container)
    mounts = {m["Destination"]: m.get("Name") for m in
              json.loads(output("docker", "inspect", "--format", "{{json .Mounts}}", container))}
    legacy = mounts.get("/state")
    if legacy:
        if legacy != f"{project}_accounts-console-state" or files != [BASE]:
            raise SystemExit("Unexpected legacy Accounts configuration. Check the source volume and overlays.")
    elif mounts.get("/local") != f"{project}_local":
        raise SystemExit("Unexpected Accounts data volume. Check it before updating.")
    enabled = GITHUB in files
    accounts = compose(project, files if enabled else [*files, GITHUB])
    worker = output(*accounts, "ps", "-aq", WORKER)
    if legacy or activate_github:
        if worker or enabled:
            raise SystemExit("A GitHub worker or overlay already exists. Review it before activation.")
        activate(project, accounts, container, legacy)
        services = [CONSOLE, WORKER]
    else:
        # A stopped worker may be an intentional withdrawal. Never enable it
        # or opt a base-only console into GitHub on an ordinary restart.
        accounts = compose(project, files)
        services = [CONSOLE]
        if worker and output("docker", "inspect", "-f", "{{.State.Running}}", worker) == "true":
            if not enabled or live_config(worker) != (project, files):
                raise SystemExit("The running worker and console have different Compose configurations.")
            services.append(WORKER)
        elif enabled:
            print("GitHub worker is not running. Leaving it stopped.", flush=True)
        run(*accounts, "pull", CONSOLE)
        run(*accounts, *UP, *services)
    return accounts, services


def main(*, activate_github=False, follow=False):
    os.chdir(ROOT)
    # Serialize the cutover in the live checkout. NFS requires write access
    # for an exclusive lock. Release it before streaming logs.
    with Path(__file__).open("r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another Accounts update is in progress.") from None
        accounts, services = update(activate_github)
    if follow:
        # Give Ctrl-C directly to Compose, as in the regular host wrapper.
        os.execvp(accounts[0], [*accounts, "logs", "--tail", "80", "-f", *services])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--activate-github", action="store_true", help="First GitHub activation after fresh provisioning")
    main(**vars(parser.parse_args()))
