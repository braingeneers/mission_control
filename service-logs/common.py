from pathlib import Path

SERVICES = ("workflows-backend",)
SNAPSHOT_DIR = Path("/snapshots")
SNAPSHOT_MAX_AGE = 180
MAX_ENTRIES = 1000
SNAPSHOT_MAX_BYTES = 1024 * 1024
