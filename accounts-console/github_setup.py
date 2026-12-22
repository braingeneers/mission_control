"""Operator-only installation of isolated login and membership credentials."""
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
import warnings


DIRECTORIES = {"login": "/run/github-login", "members": "/run/github-members"}


def install(directory, kind, values, *, replace=False):
    """Run inside a network-disabled container mounting only one private volume."""
    if kind == "login":
        if not all(isinstance(values.get(k), str) and re.fullmatch(r"[!-~]{1,512}", values[k])
                   for k in ("client_id", "client_secret")):
            raise ValueError("The OAuth settings are incomplete.")
        files = {"login.json": json.dumps({k: values[k] for k in ("client_id", "client_secret")}).encode()}
    else:
        from github_client import GitHubOrg
        from github_worker import ORG_ID

        settings = {k: values[k] for k in ("app_id", "installation_id")}
        key = values["private_key"].encode("ascii")
        GitHubOrg(settings["app_id"], settings["installation_id"], ORG_ID, key)
        files = {"app.json": json.dumps(settings).encode(), "private-key.pem": key}
    if any((directory / name).is_symlink() for name in files):
        raise ValueError("Refusing a symlink in the credential directory.")
    if not replace and any((directory / name).exists() and (directory / name).read_bytes() != data
                           for name, data in files.items()):
        raise ValueError("Credentials already exist. An intentional rotation requires --replace.")
    for name, data in files.items():
        with NamedTemporaryFile(dir=directory, delete=False) as f:
            f.write(data)
        os.replace(f.name, directory / name)


def receive(kind, replace):
    try:
        values = json.loads(sys.stdin.buffer.read(32 * 1024))
        install(Path(DIRECTORIES[kind]), kind, values, replace=replace)
    except Exception:
        # Never print a Python traceback, raw provider data, private keys or
        # parser exceptions from the incoming credential stream.
        raise SystemExit(f"Could not install {kind}. Check the input and volume, or use --replace for rotation.") from None


def pinned_image():
    root = Path(__file__).resolve().parents[1]
    config = json.loads(subprocess.check_output([
        "docker", "compose", "--profile", "keycloak-pilot", "-f", "docker-compose.yaml",
        "-f", "docker-compose.accounts-github.yaml", "config", "--format", "json",
    ], cwd=root))
    image = config["services"]["accounts-github-worker"]["image"]
    if (config["services"]["accounts-console"]["image"] != image
            or not re.fullmatch(r"braingeneers/accounts-console:\d{8}-[a-f0-9]{12}@sha256:[a-f0-9]{64}", image)):
        raise ValueError("Expected matching pinned Accounts images.")
    return image


def provision(image, kind, data, *, replace):
    volume = f"braingeneers-accounts-github-{kind}"
    command = [
        "docker", "--host", "ssh://braingeneers", "run", "--rm", "--pull", "never",
        "--network", "none", "--read-only", "--cap-drop", "ALL", "--interactive",
        "--volume", f"{volume}:{DIRECTORIES[kind]}", image,
        "python", "-m", "github_setup", "receive", kind,
    ]
    if replace:
        command.append("--replace")
    subprocess.run(command, input=json.dumps(data).encode(), check=True)
    print(f"Installed private {kind} credentials on GI.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    setup = actions.add_parser("install", help="Install credentials on GI from this workstation over Docker SSH")
    setup.add_argument("--client-id", required=True)
    setup.add_argument("--app-id", type=int, required=True)
    setup.add_argument("--installation-id", type=int, required=True)
    setup.add_argument("--private-key", type=Path, required=True)
    setup.add_argument("--replace", action="store_true", help="Rotate existing files with services stopped")
    sink = actions.add_parser("receive", help="Container-side installer for a single private volume")
    sink.add_argument("kind", choices=DIRECTORIES)
    sink.add_argument("--replace", action="store_true")
    args = parser.parse_args()
    if args.action == "receive":
        receive(args.kind, args.replace)
        return
    if not sys.stdin.isatty():
        parser.error("Run from a private interactive terminal.")
    info = args.private_key.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_size > 16 * 1024):
        parser.error("Use an owner-only private key file (chmod 600).")
    image = pinned_image()
    private_key = args.private_key.read_text(encoding="ascii")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        secret = getpass.getpass("GitHub OAuth client secret (hidden): ")
    if not secret or not secret.isascii() or not secret.isprintable() or " " in secret:
        parser.error("Check the OAuth client secret.")
    try:
        provision(image, "members", dict(app_id=args.app_id, installation_id=args.installation_id,
                                         private_key=private_key), replace=args.replace)
        provision(image, "login", dict(client_id=args.client_id, client_secret=secret), replace=args.replace)
    except subprocess.CalledProcessError:
        parser.error("Provisioning is incomplete. Keep GitHub paused and re-run with the same settings after repair.")
    print("No service was restarted and no membership was changed.")


if __name__ == "__main__":
    main()
