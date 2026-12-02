"""Read-only HTTP access to collected console logs."""
import json
import socket
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from common import MAX_ENTRIES, SNAPSHOT_DIR, SNAPSHOT_MAX_AGE, valid_service_name

STATIC = Path(__file__).with_name("static")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
STREAMS = ("stdout", "stderr", "combined")
MAX_HIGHLIGHTS = 64


def read_snapshot(service):
    try:
        with (SNAPSHOT_DIR / f"{service}.json").open(encoding="utf-8") as snapshot_file:
            snapshot = json.load(snapshot_file)
        if snapshot["status"] not in {"ready", "partial", "unavailable", "no_container"} or not isinstance(
            snapshot["entries"], list
        ):
            return None
        if 0 <= time.time() - snapshot["collected_at"] <= SNAPSHOT_MAX_AGE:
            return snapshot
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {"collected_at": None, "status": "waiting", "entries": []}


def describe(service, snapshot):
    stamp = snapshot["collected_at"]
    return {
        "name": service,
        "status": snapshot["status"],
        "collected_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else None,
        "retained_entries": len(snapshot["entries"]),
    }


def service_catalog():
    services = []
    for path in sorted(SNAPSHOT_DIR.glob("*.json")):
        service = path.stem
        if valid_service_name(service) and (snapshot := read_snapshot(service)) is not None:
            services.append(describe(service, snapshot))
    return services


def bounded_int(params, key, default, maximum):
    value = params.get(key)
    if value is None:
        return default
    if not value.isascii() or not value.isdecimal() or len(value) > len(str(maximum)):
        raise ValueError(f"{key} must be an integer from 1 to {maximum}")
    result = int(value)
    if not 1 <= result <= maximum:
        raise ValueError(f"{key} must be an integer from 1 to {maximum}")
    return result


def highlight_ranges(message, query):
    folded = message.casefold()
    positions = None
    if len(folded) != len(message):
        # A character such as ß contributes multiple characters to the folded text.
        positions = [index for index, char in enumerate(message) for _ in char.casefold()]
    ranges = []
    offset = 0
    while len(ranges) < MAX_HIGHLIGHTS:
        start = folded.find(query, offset)
        if start == -1:
            break
        offset = start + len(query)
        original_start, original_end = start, offset
        if positions is not None:
            original_start, original_end = positions[start], positions[offset - 1] + 1
        if ranges and original_start < ranges[-1][1]:
            ranges[-1][1] = original_end
        else:
            ranges.append([original_start, original_end])
    return ranges


def search(snapshot, params):
    query = params.get("q", "")
    if len(query) > 200:
        raise ValueError("q must be at most 200 characters")
    stream = params.get("stream", "")
    if stream and stream not in STREAMS:
        raise ValueError("stream must be stdout, stderr or combined")
    limit = bounded_int(params, "limit", 200, MAX_ENTRIES)
    minutes = bounded_int(params, "minutes", None, 7 * 24 * 60)
    context = bounded_int(params, "context", 0, 10)
    cutoff = ""
    if minutes is not None:
        since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        cutoff = since.strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"
    query = query.casefold()
    filtered = [
        row for row in snapshot["entries"]
        if (not stream or stream == row["stream"])
        and row["timestamp"] >= cutoff
    ]
    if not query:
        return {"matched": len(filtered), "entries": filtered[:limit]}

    matched = [
        index for index, row in enumerate(filtered)
        if query in row["message"].casefold()
    ]
    selected = set(matched[:limit])
    if len(selected) < limit:
        for distance in range(1, context + 1):
            neighbors = {
                neighbor for index in matched
                for neighbor in (index - distance, index + distance)
                if 0 <= neighbor < len(filtered)
            }
            selected.update(sorted(neighbors - selected)[:limit - len(selected)])
            if len(selected) == limit:
                break
    indices = sorted(selected)
    entries = [filtered[index] for index in indices]
    matching_indices = set(matched)
    return {
        "matched": len(matched),
        "entries": entries,
        "highlights": [
            highlight_ranges(row["message"], query) if index in matching_indices else []
            for index, row in zip(indices, entries)
        ],
    }


class LogServer(HTTPServer):
    def __init__(self, address, proxy_name="service-proxy"):
        self.proxy_name = proxy_name
        super().__init__(address, Handler)

    def from_proxy(self, client_ip):
        try:
            return client_ip in socket.gethostbyname_ex(self.proxy_name)[2]
        except OSError:
            return False

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        # Query strings and log content must stay out of application logs.
        pass

    def send_content(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, data):
        self.send_content(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")

    def do_GET(self):
        if len(self.path) > 4096:
            self.send_json(414, {"error": "Request URI is too long"})
            return
        try:
            target = urlsplit(self.path)
        except ValueError:
            self.send_json(400, {"error": "Invalid request URI"})
            return
        if target.path == "/healthz":
            self.send_json(200, {"ok": True})
            return
        if not self.server.from_proxy(self.client_address[0]):
            message = "Service Logs requests must come through the Mission Control proxy."
            if target.path.startswith("/api/"):
                self.send_json(403, {"error": message})
            else:
                self.send_content(403, message.encode(), "text/plain; charset=utf-8")
            return
        if target.path in ASSETS:
            name, content_type = ASSETS[target.path]
            self.send_content(200, (STATIC / name).read_bytes(), content_type)
        elif target.path == "/api/services":
            self.send_json(200, {"services": service_catalog()})
        elif target.path == "/api/logs":
            self.get_logs(target.query)
        else:
            self.send_json(404, {"error": "Unknown endpoint"})

    do_HEAD = do_GET

    def get_logs(self, query):
        try:
            fields = parse_qs(query, keep_blank_values=True, max_num_fields=6)
            if fields.keys() - {"service", "q", "stream", "limit", "minutes", "context"}:
                raise ValueError("Unknown search parameter")
            if any(len(values) != 1 for values in fields.values()):
                raise ValueError("Each search parameter can appear only once")
            params = {name: values[0] for name, values in fields.items()}
            service = params.get("service")
            if not service:
                raise ValueError("service is required")
            snapshot = read_snapshot(service) if valid_service_name(service) else None
            if snapshot is None:
                self.send_json(404, {"error": "Unknown log service"})
                return
            results = search(snapshot, params)
        except ValueError as error:
            self.send_json(400, {"error": str(error)})
            return
        status = 503 if snapshot["status"] in {"waiting", "unavailable"} else 200
        self.send_json(status, {"service": describe(service, snapshot), **results})

    def method_not_allowed(self):
        self.send_json(405, {"error": "This endpoint accepts GET and HEAD"})

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = method_not_allowed


if __name__ == "__main__":
    with LogServer(("0.0.0.0", 8000)) as server:
        print(f"Service Logs viewer listening on port {server.server_port}", flush=True)
        server.serve_forever()
