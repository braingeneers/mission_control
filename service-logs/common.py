import os
import re
from pathlib import Path

SNAPSHOT_DIR = Path("/snapshots")
SNAPSHOT_MAX_AGE = 180
MAX_ENTRIES = 1000
SNAPSHOT_MAX_BYTES = 1024 * 1024
SERVICE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}")


def csv_env(name):
    return tuple(dict.fromkeys(item.strip() for item in os.getenv(name, "").split(",") if item.strip()))


def configured_services():
    services = csv_env("SERVICE_LOGS_SERVICES")
    if len(services) > 12 or any(not SERVICE_NAME.fullmatch(name) for name in services):
        raise SystemExit("SERVICE_LOGS_SERVICES must contain up to 12 Compose service names")
    return tuple(sorted(services))
