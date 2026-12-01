"""Publish bounded, vetted console log snapshots. This process has no listener."""
import http.client
import json
import os
import re
import socket
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode

from common import (
    MAX_ENTRIES,
    READER_POLICY_FILE,
    READER_POLICY_MAX_BYTES,
    SERVICES,
    SNAPSHOT_DIR,
    SNAPSHOT_MAX_BYTES,
    read_policy_json,
    validate_readers,
)

DOCKER_SOCKET = "/var/run/docker.sock"
DOCKER_API = "/v1.42"
CENTRAL_READER_POLICY = Path("/secrets/service-logs-access/readers.json")
MAX_RESPONSE = 2 * 1024 * 1024
MAX_REPLICAS = 4
MAX_MESSAGE = 2048
INTERVAL = 30
TIMESTAMP = rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z"
LOG_LINE = re.compile(rb"^(" + TIMESTAMP + rb") (.*)$")
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
BEARER = re.compile(r"(?i)\b(?:Bearer|Basic)[ \t]+[a-z0-9._~+/=-]+")
JWT = re.compile(r"\beyJ[\w-]+\.eyJ[\w-]+\.[\w-]+\b")
COOKIE_LINE = re.compile(r"(?i)(\b(?:set-)?cookie:\s*).+")
URI_PASSWORD = re.compile(r"(://[^\s/:]+:)[^\s/@]+(@)")
LABELED_SECRET = re.compile(
    r"""(?i)(["']?\b(?:password|passwd|aws_secret_access_key|client_secret|"""
    r"""access_token|refresh_token|id_token|api[-_]key|cookie|set-cookie)["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;&}]+)"""
)


class DockerConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(DOCKER_SOCKET)


class OversizedResponse(ValueError):
    pass


def docker_get(path, params):
    connection = DockerConnection("localhost", timeout=6)
    try:
        connection.request("GET", f"{DOCKER_API}{path}?{urlencode(params)}")
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError(f"Docker returned HTTP {response.status}")
            body = response.read(MAX_RESPONSE + 1)
            if len(body) > MAX_RESPONSE:
                raise OversizedResponse("Docker response exceeded collection budget")
            return response.getheader("Content-Type", "").split(";")[0], body
    finally:
        connection.close()


def containers_by_service(project, services):
    filters = {"label": [f"com.docker.compose.project={project}"]}
    _, body = docker_get("/containers/json", {"all": 1, "filters": json.dumps(filters)})
    matches = {service: [] for service in services}
    for item in sorted(json.loads(body), key=lambda item: (item["Created"], item["Id"]), reverse=True):
        labels = item["Labels"] or {}
        service = labels.get("com.docker.compose.service")
        if (
            service in matches
            and labels.get("com.docker.compose.project") == project
            and labels.get("com.docker.compose.oneoff", "").lower() != "true"
            and CONTAINER_ID.fullmatch(item["Id"])
        ):
            matches[service].append(item["Id"])
    return matches


def frames(content_type, body):
    if content_type == "application/vnd.docker.raw-stream":
        yield "combined", body
        return
    if content_type != "application/vnd.docker.multiplexed-stream":
        raise ValueError("unexpected Docker log format")
    offset = 0
    while offset < len(body):
        header = body[offset:offset + 8]
        if len(header) != 8 or header[0] not in (1, 2) or header[1:4] != b"\0\0\0":
            raise ValueError("invalid Docker log frame")
        end = offset + 8 + int.from_bytes(header[4:], "big")
        if end > len(body):
            raise ValueError("incomplete Docker log frame")
        yield ("stdout" if header[0] == 1 else "stderr"), body[offset + 8:end]
        offset = end


def clean_message(message):
    message = CONTROLS.sub("", ANSI.sub("", message.decode("utf-8", "replace")))
    message = COOKIE_LINE.sub(r"\1[redacted]", message)
    message = BEARER.sub("[redacted]", message)
    message = JWT.sub("[redacted]", message)
    message = URI_PASSWORD.sub(r"\1[redacted]\2", message)
    message = LABELED_SECRET.sub(r"\1[redacted]", message)
    if len(message) > MAX_MESSAGE:
        return message[:MAX_MESSAGE] + "…"
    return message


def read_logs(container):
    params = {"stdout": 1, "stderr": 1, "timestamps": 1, "tail": MAX_ENTRIES}
    reduced = False
    try:
        content_type, body = docker_get(f"/containers/{container}/logs", params)
    except OversizedResponse:
        params["tail"] = 100
        content_type, body = docker_get(f"/containers/{container}/logs", params)
        reduced = True
    entries = []
    for stream, payload in frames(content_type, body):
        for line in payload.split(b"\n"):
            match = LOG_LINE.fullmatch(line)
            if match:
                entries.append({
                    "timestamp": match[1].decode("ascii"),
                    "stream": stream,
                    "container": container[:12],
                    "message": clean_message(match[2]),
                })
    # An unexpected encoding must surface as an incomplete view.
    if body and not entries:
        raise ValueError("no timestamped Docker records")
    return entries, reduced


def write_snapshot(name, contents):
    with tempfile.NamedTemporaryFile(dir=SNAPSHOT_DIR, prefix=".snapshot-", delete=False) as staging:
        try:
            staging.write(contents)
            staging.flush()
            os.fchmod(staging.fileno(), 0o644)
            os.replace(staging.name, SNAPSHOT_DIR / name)
        finally:
            Path(staging.name).unlink(missing_ok=True)


def refresh_reader_policy():
    projection = SNAPSHOT_DIR / READER_POLICY_FILE
    try:
        readers = validate_readers(read_policy_json(CENTRAL_READER_POLICY))
        if any(readers.values()):
            contents = json.dumps(
                {"collected_at": time.time(), "readers": readers},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(contents) > READER_POLICY_MAX_BYTES:
                raise ValueError("normalized reader policy exceeds size limit")
            write_snapshot(READER_POLICY_FILE, contents)
            return True
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        print("Could not publish the Service Logs reader policy", flush=True)
    projection.unlink(missing_ok=True)
    return False


def publish(service, status, entries):
    records = []
    remaining = SNAPSHOT_MAX_BYTES - 256
    for entry in entries:
        record = json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        remaining -= len(record) + 1
        if remaining < 0:
            status = "partial"
            break
        records.append(record)
    metadata = json.dumps({"collected_at": time.time(), "status": status}).encode("ascii")
    write_snapshot(f"{service}.json", metadata[:-1] + b',"entries":[' + b",".join(records) + b"]}")


def collect_service(service, containers):
    try:
        partial = len(containers) > MAX_REPLICAS
        successful_reads = 0
        entries = []
        for container in containers[:MAX_REPLICAS]:
            try:
                records, reduced = read_logs(container)
            except (OSError, ValueError, http.client.HTTPException):
                partial = True
                continue
            successful_reads += 1
            partial |= reduced
            entries.extend(records)
        if not containers:
            status = "no_container"
        elif not successful_reads:
            status = "unavailable"
        else:
            status = "partial" if partial else "ready"
        # Docker emits RFC3339 with a fixed nine-digit fractional field.
        entries.sort(key=lambda entry: entry["timestamp"], reverse=True)
        publish(service, status, entries[:MAX_ENTRIES])
    except OSError:
        print(f"Could not publish snapshot for {service}", flush=True)


def main():
    project = os.environ["SERVICE_LOGS_PROJECT"]
    if not project:
        raise SystemExit("SERVICE_LOGS_PROJECT must be the active Compose project")
    # Invalidate the old reader policy until it is reloaded. Discard interrupted
    # writes and snapshots for services removed from the image's source list.
    for path in SNAPSHOT_DIR.iterdir():
        if path.name.startswith(".snapshot-") or (path.suffix == ".json" and path.stem not in SERVICES):
            path.unlink(missing_ok=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        while True:
            started = time.monotonic()
            if refresh_reader_policy():
                try:
                    grouped = containers_by_service(project, SERVICES)
                except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                    print("Could not list Compose containers", flush=True)
                else:
                    list(pool.map(collect_service, grouped, grouped.values()))
            time.sleep(max(1, INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
