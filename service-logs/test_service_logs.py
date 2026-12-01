import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import collect
import web
from common import READER_POLICY_FILE, READER_POLICY_MAX_BYTES


def frame(stream, text):
    return bytes((stream, 0, 0, 0)) + len(text).to_bytes(4, "big") + text


class CollectorTest(unittest.TestCase):
    def test_projects_only_current_valid_readers(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "central.json"
        projection = directory / READER_POLICY_FILE
        self.enterContext(patch.object(collect, "CENTRAL_READER_POLICY", source))
        self.enterContext(patch.object(collect, "SNAPSHOT_DIR", directory))
        self.assertFalse(collect.refresh_reader_policy())
        allowed = '{"emails":["Reader@example.edu","reader@example.edu"],"subjects":["service@clients"]}'
        for invalid in [None, '{"emails":[],"subjects":[]}', '{"emails":[7],"subjects":[]}',
                        '{"emails":[],"subjects":[],"token":"dummy"}', "{" * (READER_POLICY_MAX_BYTES + 1)]:
            with self.subTest(invalid=(invalid or "")[:80]):
                source.write_text(allowed)
                self.assertTrue(collect.refresh_reader_policy())
                published = json.loads(projection.read_text())
                self.assertEqual(published["readers"], {
                    "emails": ["reader@example.edu"], "subjects": ["service@clients"],
                })
                self.assertEqual(projection.stat().st_mode & 0o777, 0o644)
                if invalid is None:
                    source.unlink()
                else:
                    source.write_text(invalid)
                self.assertFalse(collect.refresh_reader_policy())
                self.assertFalse(projection.exists())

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
        self.policy_path = self.directory / READER_POLICY_FILE
        self.policy()
        self.server = self.enterContext(web.LogServer(("127.0.0.1", 0), proxy_name="localhost"))
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.headers = {"X-Email": "Reader@example.edu"}
        self.entries = [
            {"timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z",
             "stream": "stderr", "container": "a" * 12, "message": "Error at <script>"},
            {"timestamp": "2026-01-01T01:02:03.123456789Z",
             "stream": "stdout", "container": "a" * 12, "message": "Startup ready"},
        ]
        self.snapshot()

    def policy(self, age=0, emails=None):
        policy = {
            "collected_at": time.time() - age,
            "readers": {"emails": ["reader@example.edu"] if emails is None else emails,
                        "subjects": ["service@clients"]},
        }
        self.policy_path.write_text(json.dumps(policy))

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

    def test_only_allowed_proxy_identities_can_read(self):
        self.assertEqual(self.request("/api/services")[0], 403)
        self.assertEqual(self.request("/api/services", {"X-Email": "different@example.edu"})[0], 403)
        self.assertEqual(self.request("/api/services", {"X-User": "service@clients"})[0], 200)
        with patch.object(self.server, "from_proxy", return_value=False):
            self.assertEqual(self.request("/api/services", self.headers)[0], 403)
        self.assertEqual(self.request("/api/logs", self.headers, method="POST")[0], 405)

    def test_revoked_stale_and_invalid_policy_deny_existing_sessions(self):
        self.assertEqual(self.request(self.logs_path, self.headers)[0], 200)
        self.policy(emails=["replacement@example.edu"])
        self.assertEqual(self.request(self.logs_path, self.headers)[0], 403)
        self.assertEqual(self.request(self.logs_path, {"X-Email": "replacement@example.edu"})[0], 200)
        for age in (web.SNAPSHOT_MAX_AGE + 1, -60):
            self.policy(age=age)
            self.assertEqual(self.request(self.logs_path, self.headers)[0], 403)
        self.policy_path.write_text("broken policy")
        self.assertEqual(self.request(self.logs_path, self.headers)[0], 403)
        self.policy_path.unlink()
        with patch.dict(os.environ, {"SERVICE_LOGS_READER_EMAILS": "reader@example.edu"}):
            self.assertEqual(self.request(self.logs_path, self.headers)[0], 403)

    def test_literal_search_limit_stream_and_time(self):
        code, headers, data = self.request(self.logs_path + "&q=ERROR&stream=stderr&limit=1&minutes=15",
                                           self.headers)
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(json.loads(data)["entries"], self.entries[:1])
        self.assertEqual(self.request(self.logs_path + "&limit=50000", self.headers)[0], 400)
        self.assertEqual(self.request(self.logs_path + "&service=other", self.headers)[0], 400)
        self.assertEqual(self.request("/api/logs?service=../private", self.headers)[0], 404)

    def test_missing_and_stale_snapshots_return_no_logs(self):
        (self.directory / f"{self.service}.json").unlink()
        self.assertEqual(self.request(self.logs_path, self.headers)[0], 503)
        self.snapshot(age=web.SNAPSHOT_MAX_AGE + 1)
        code, _, data = self.request(self.logs_path, self.headers)
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(data)["entries"], [])


if __name__ == "__main__":
    unittest.main()
