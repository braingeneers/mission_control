import re
from pathlib import Path

SNAPSHOT_DIR = Path("/snapshots")
SNAPSHOT_MAX_AGE = 180
MAX_ENTRIES = 1000
SNAPSHOT_MAX_BYTES = 1024 * 1024
SNAPSHOT_GENERATION_MAX_BYTES = 7 * 1024 * 1024
SERVICE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,250}")


def valid_service_name(name):
    return isinstance(name, str) and name not in (".", "..") and SERVICE_NAME.fullmatch(name) is not None
