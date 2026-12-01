import json
from pathlib import Path

SERVICES = ("workflows-backend",)
SNAPSHOT_DIR = Path("/snapshots")
SNAPSHOT_MAX_AGE = 180
MAX_ENTRIES = 1000
SNAPSHOT_MAX_BYTES = 1024 * 1024
READER_POLICY_FILE = ".readers.json"
READER_POLICY_MAX_BYTES = 64 * 1024


def read_policy_json(path):
    with path.open("rb") as policy:
        contents = policy.read(READER_POLICY_MAX_BYTES + 1)
    if len(contents) > READER_POLICY_MAX_BYTES:
        raise ValueError("reader policy exceeds size limit")
    return json.loads(contents)


def validate_readers(policy):
    if not isinstance(policy, dict) or set(policy) != {"emails", "subjects"}:
        raise ValueError("reader policy must contain emails and subjects")
    readers = {}
    for key, values in policy.items():
        if not isinstance(values, list) or len(values) > 100:
            raise ValueError("reader lists must contain up to 100 identities")
        if any(
            not isinstance(value, str)
            or not 1 <= len(value) <= 256
            or not value.isprintable()
            or any(character.isspace() for character in value)
            for value in values
        ):
            raise ValueError("invalid reader identity")
        readers[key] = sorted({value.casefold() if key == "emails" else value for value in values})
    return readers
