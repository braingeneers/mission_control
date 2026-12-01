"""Read-only HTTP access to collected console logs."""
import json
import socket
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from common import (
    MAX_ENTRIES,
    READER_POLICY_FILE,
    SERVICES,
    SNAPSHOT_DIR,
    SNAPSHOT_MAX_AGE,
    read_policy_json,
    validate_readers,
)

STATIC = Path(__file__).with_name("static")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
STREAMS = ("stdout", "stderr", "combined")


def read_snapshot(service):
    try:
        with (SNAPSHOT_DIR / f"{service}.json").open(encoding="utf-8") as snapshot_file:
            snapshot = json.load(snapshot_file)
        if 0 <= time.time() - snapshot["collected_at"] <= SNAPSHOT_MAX_AGE:
            return snapshot
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"collected_at": None, "status": "waiting", "entries": []}


def active_readers():
    try:
        policy = read_policy_json(SNAPSHOT_DIR / READER_POLICY_FILE)
        collected_at = policy["collected_at"]
        now = time.time()
        if now - SNAPSHOT_MAX_AGE <= collected_at <= now:
            return validate_readers(policy["readers"])
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return {"emails": (), "subjects": ()}


def describe(service, snapshot):
    stamp = snapshot["collected_at"]
    return {
        "name": service,
        "status": snapshot["status"],
        "collected_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp else None,
        "retained_entries": len(snapshot["entries"]),
    }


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


def search(snapshot, params):
    query = params.get("q", "")
    if len(query) > 200:
        raise ValueError("q must be at most 200 characters")
    stream = params.get("stream", "")
    if stream and stream not in STREAMS:
        raise ValueError("stream must be stdout, stderr or combined")
    limit = bounded_int(params, "limit", 200, MAX_ENTRIES)
    minutes = bounded_int(params, "minutes", None, 7 * 24 * 60)
    cutoff = ""
    if minutes is not None:
        since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        cutoff = since.strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"
    query = query.casefold()
    matched = [
        row for row in snapshot["entries"]
        if (not stream or stream == row["stream"])
        and (not query or query in row["message"].casefold())
        and row["timestamp"] >= cutoff
    ]
    return {"matched": len(matched), "entries": matched[:limit]}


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

    def permitted(self, header, readers, *, fold=False):
        values = self.headers.get_all(header, [])
        if len(values) != 1:
            return False
        identity = values[0]
        return (identity.casefold() if fold else identity) in readers

    def can_read_logs(self):
        if not self.server.from_proxy(self.client_address[0]):
            return False
        readers = active_readers()
        return (
            self.permitted("X-Email", readers["emails"], fold=True)
            or self.permitted("X-User", readers["subjects"])
        )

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
        if not self.can_read_logs():
            message = "Your account does not have access to Mission Control console logs."
            if target.path.startswith("/api/"):
                self.send_json(403, {"error": message})
            else:
                self.send_content(403, message.encode(), "text/plain; charset=utf-8")
            return
        if target.path in ASSETS:
            name, content_type = ASSETS[target.path]
            self.send_content(200, (STATIC / name).read_bytes(), content_type)
        elif target.path == "/api/services":
            self.send_json(200, {"services": [
                describe(service, read_snapshot(service)) for service in SERVICES
            ]})
        elif target.path == "/api/logs":
            self.get_logs(target.query)
        else:
            self.send_json(404, {"error": "Unknown endpoint"})

    do_HEAD = do_GET

    def get_logs(self, query):
        try:
            fields = parse_qs(query, keep_blank_values=True, max_num_fields=5)
            if fields.keys() - {"service", "q", "stream", "limit", "minutes"}:
                raise ValueError("Unknown search parameter")
            if any(len(values) != 1 for values in fields.values()):
                raise ValueError("Each search parameter can appear only once")
            params = {name: values[0] for name, values in fields.items()}
            service = params.get("service")
            if not service:
                raise ValueError("service is required")
            if service not in SERVICES:
                self.send_json(404, {"error": "Unknown log service"})
                return
            snapshot = read_snapshot(service)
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
        server.serve_forever()
