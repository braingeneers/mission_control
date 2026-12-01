import http.client
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import collect
import web


def frame(stream, text):
    return bytes((stream, 0, 0, 0)) + len(text).to_bytes(4, "big") + text


class CollectorTest(unittest.TestCase):
    def test_docker_inventory_filters_project_services_and_one_offs(self):
        labels = {"com.docker.compose.project": "test", "com.docker.compose.service": "uploader"}
        containers = [
            {"Id": "a" * 64, "Created": 1, "Labels": labels},
            {"Id": "b" * 64, "Created": 2, "Labels": {**labels, "com.docker.compose.oneoff": "True"}},
            {"Id": "c" * 64, "Created": 3, "Labels": {**labels, "com.docker.compose.project": "other"}},
            {"Id": "d" * 64, "Created": 4, "Labels": {**labels, "com.docker.compose.service": "private"}},
        ]
        with patch.object(collect, "docker_get", return_value=("application/json", json.dumps(containers))):
            self.assertEqual(collect.containers_by_service("test", ["uploader"]), {"uploader": ["a" * 64]})

    def test_bounds_streams_and_masks_common_secrets(self):
        timestamp = b"2026-12-01T01:02:03.123456789Z "
        body = frame(1, timestamp + b"\x1b[31mAuthorization: Bearer example.token\x1b[0m\n")
        body += frame(2, timestamp + b'{"api_key": "sensitive value", "cookie": "multiple=value"}\n')
        with patch.object(collect, "docker_get", side_effect=[
            collect.OversizedResponse(), ("application/vnd.docker.multiplexed-stream", body)
        ]) as get:
            rows, reduced = collect.read_logs("a" * 64)
        self.assertTrue(reduced)
        self.assertEqual(get.call_args.args[1]["tail"], 100)
        self.assertEqual([row["stream"] for row in rows], ["stdout", "stderr"])
        self.assertEqual(rows[0]["message"], "Authorization: [redacted]")
        self.assertEqual(rows[1]["message"], '{"api_key": [redacted], "cookie": [redacted]}')
        with self.assertRaises(ValueError):
            list(collect.frames("application/vnd.docker.multiplexed-stream", body[:9]))
        self.assertEqual(list(collect.frames("application/vnd.docker.raw-stream", body)), [("combined", body)])

    def test_snapshot_byte_budget_is_visible(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(collect, "SNAPSHOT_DIR", Path(directory)):
            rows = [{"message": "x" * 2048}] * 1000
            collect.publish("uploader", "ready", rows)
            snapshot = Path(directory) / "uploader.json"
            self.assertLessEqual(snapshot.stat().st_size, collect.SNAPSHOT_MAX_BYTES)
            contents = json.loads(snapshot.read_bytes())
            self.assertEqual(contents["status"], "partial")
            self.assertLess(len(contents["entries"]), len(rows))


class WebTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(web, "SNAPSHOT_DIR", self.directory))
        self.service = "workflows-backend"
        self.logs_path = f"/api/logs?service={self.service}"
        self.server = self.enterContext(web.LogServer(("127.0.0.1", 0), proxy_name="localhost"))
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.entries = [
            {"timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z",
             "stream": "stderr", "container": "a" * 12, "message": "Error at <script>"},
            {"timestamp": "2026-01-01T01:02:03.123456789Z",
             "stream": "stdout", "container": "a" * 12, "message": "Startup ready"},
        ]
        self.snapshot()

    def snapshot(self, age=0):
        contents = {"entries": self.entries, "status": "ready", "collected_at": time.time() - age}
        (self.directory / f"{self.service}.json").write_text(json.dumps(contents))

    def request(self, path, headers=None, method="GET"):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        try:
            connection.request(method, path, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_proxy_requests_can_read_without_identity_headers(self):
        for path in ("/", "/app.js", "/style.css", "/api/services", self.logs_path):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 200)
        self.assertEqual(self.request("/api/logs", method="POST")[0], 405)

    def test_nonproxy_peers_and_unresolved_proxy_cannot_read(self):
        for proxy_addresses in (["192.0.2.1"], []):
            with patch.object(web.socket, "gethostbyname_ex", return_value=("proxy", [], proxy_addresses)):
                headers = {"X-Email": "reader@example.edu", "X-User": "service@clients"}
                self.assertEqual(self.request("/api/services", headers)[0], 403)
                self.assertEqual(self.request(self.logs_path, headers, method="HEAD")[0], 403)
                self.assertEqual(self.request("/healthz")[0], 200)
        with patch.object(web.socket, "gethostbyname_ex", side_effect=OSError):
            self.assertEqual(self.request("/")[0], 403)

    def test_literal_search_limit_stream_and_time(self):
        code, headers, data = self.request(self.logs_path + "&q=ERROR&stream=stderr&limit=1&minutes=15")
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(json.loads(data)["entries"], self.entries[:1])
        self.assertEqual(self.request(self.logs_path + "&limit=50000")[0], 400)
        self.assertEqual(self.request(self.logs_path + "&service=other")[0], 400)
        self.assertEqual(self.request("/api/logs?service=../private")[0], 404)

    def test_missing_and_stale_snapshots_return_no_logs(self):
        (self.directory / f"{self.service}.json").unlink()
        self.assertEqual(self.request(self.logs_path)[0], 503)
        self.snapshot(age=web.SNAPSHOT_MAX_AGE + 1)
        code, _, data = self.request(self.logs_path)
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(data)["entries"], [])


if __name__ == "__main__":
    unittest.main()
