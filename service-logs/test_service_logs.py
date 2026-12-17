import http.client
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import collect
import web


def frame(stream, text):
    return bytes((stream, 0, 0, 0)) + len(text).to_bytes(4, "big") + text


class CollectorTest(unittest.TestCase):
    def test_docker_inventory_discovers_project_services_and_excludes_one_offs(self):
        labels = {"com.docker.compose.project": "test", "com.docker.compose.service": "uploader"}
        containers = [
            {"Id": "a" * 64, "Created": 1, "Labels": labels},
            {"Id": "b" * 64, "Created": 2, "Labels": {**labels, "com.docker.compose.oneoff": "True"}},
            {"Id": "c" * 64, "Created": 3, "Labels": {**labels, "com.docker.compose.project": "other"}},
            {"Id": "d" * 64, "Created": 4, "State": "exited",
             "Labels": {**labels, "com.docker.compose.service": "new-service"}},
            {"Id": "e" * 64, "Created": 5, "Labels": {**labels, "com.docker.compose.service": "../private"}},
            {"Id": "f" * 64, "Created": 6, "Labels": labels},
        ]
        with patch.object(collect, "docker_get", return_value=("application/json", json.dumps(containers))) as get:
            self.assertEqual(collect.containers_by_service("test"), {
                "uploader": ["f" * 64, "a" * 64], "new-service": ["d" * 64],
            })
            self.assertEqual(get.call_args.args[1]["all"], 1)

    def test_inventory_failure_preserves_catalog_and_success_prunes_obsolete_snapshots(self):
        grouped = {f"app-{index}": ["a" * 64] for index in range(10)}
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as pool:
            snapshots = Path(directory)
            obsolete = snapshots / "old-service.json"
            obsolete.write_text("{}")
            with patch.object(collect, "SNAPSHOT_DIR", snapshots), patch.object(
                collect, "containers_by_service", side_effect=(ValueError("offline"), grouped)
            ), patch.object(collect, "collect_service") as snapshot:
                collect.collect_generation("test", pool)
                self.assertTrue(obsolete.exists())
                snapshot.assert_not_called()
                collect.collect_generation("test", pool)
                self.assertFalse(obsolete.exists())
                self.assertEqual({call.args[0] for call in snapshot.call_args_list}, set(grouped))
                self.assertLessEqual(
                    sum(call.args[2] for call in snapshot.call_args_list), collect.SNAPSHOT_GENERATION_MAX_BYTES
                )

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
        self.assertEqual(
            collect.clean_message(b"GET /oauth2/callback?code=example&state=example HTTP/2"),
            "GET /oauth2/callback?[redacted] HTTP/2",
        )
        self.assertEqual(
            collect.clean_message(b"URL /object?X-Amz-Signature=example&partNumber=1"),
            "URL /object?X-Amz-Signature=[redacted]&partNumber=1",
        )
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

    def test_keycloak_queries_are_masked_in_access_and_error_snapshots(self):
        timestamp = b"2026-12-01T01:02:03.123456789Z "
        broker = "/realms/braingeneers-web/broker/cilogon/endpoint"
        login = "/realms/braingeneers-web/login-actions/first-broker-login"
        discovery = "/realms/braingeneers-web/.well-known/openid-configuration"
        body = frame(
            1, timestamp + f'"GET {broker}?code=fixture&state=fixture HTTP/2.0" 302\n'.encode(),
        )
        body += frame(
            2,
            timestamp + (
                f'upstream closed, request: "POST {login}?session_code=fixture&execution=fixture HTTP/2.0", '
                f'referrer: "https://broker.example{broker}?code=fixture&state=fixture"\n'
            ).encode(),
        )
        body += frame(1, timestamp + f'"GET {discovery}?probe=fixture HTTP/2.0" 200\n'.encode())

        with tempfile.TemporaryDirectory() as directory, patch.object(
            collect, "SNAPSHOT_DIR", Path(directory),
        ), patch.object(collect, "docker_get", return_value=("application/vnd.docker.multiplexed-stream", body)):
            rows, reduced = collect.read_logs("a" * 64)
            collect.publish("service-proxy", "ready", rows)
            snapshot = json.loads((Path(directory) / "service-proxy.json").read_bytes())

        self.assertFalse(reduced)
        self.assertEqual([(entry["stream"], entry["message"]) for entry in snapshot["entries"]], [
            ("stdout", f'"GET {broker}?[redacted] HTTP/2.0" 302'),
            ("stderr", f'upstream closed, request: "POST {login}?[redacted] HTTP/2.0", '
                       f'referrer: "https://broker.example{broker}?[redacted]"'),
            ("stdout", f'"GET {discovery}?probe=fixture HTTP/2.0" 200'),
        ])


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
        result = json.loads(data)
        self.assertEqual(result["entries"], self.entries[:1])
        self.assertEqual(result["highlights"], [[[0, 5]]])
        self.assertEqual(self.request(self.logs_path + "&limit=50000")[0], 400)
        self.assertEqual(self.request(self.logs_path + "&service=other")[0], 400)
        self.assertEqual(self.request("/api/logs?service=../private")[0], 404)

    def test_context_respects_filters_and_prioritizes_matches_within_limit(self):
        now = datetime.now(timezone.utc)
        self.entries = [
            {
                "timestamp": (now - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z",
                "stream": stream,
                "container": "a" * 12,
                "message": message,
            }
            for minutes, stream, message in (
                (0, "stdout", "far newer"),
                (1, "stderr", "different stream"),
                (2, "stdout", "near newer"),
                (3, "stdout", "Match one"),
                (4, "stdout", "between"),
                (5, "stdout", "Match two"),
                (6, "stdout", "near older"),
                (16, "stdout", "outside time range"),
            )
        ]
        self.snapshot()
        path = self.logs_path + "&q=match&stream=stdout&minutes=15&context=2"
        for limit, indices in ((10, [0, 2, 3, 4, 5, 6]), (4, [2, 3, 4, 5]), (1, [3])):
            with self.subTest(limit=limit):
                code, _, data = self.request(f"{path}&limit={limit}")
                self.assertEqual(code, 200)
                result = json.loads(data)
                self.assertEqual(result["matched"], 2)
                self.assertEqual(result["entries"], [self.entries[index] for index in indices])
                self.assertEqual(result["highlights"], [[[0, 5]] if index in (3, 5) else [] for index in indices])

    def test_context_requires_one_value_from_one_to_ten(self):
        for value in ("", "0", "-1", "11", "1.5", "one", "%EF%BC%91", "1&context=2"):
            with self.subTest(value=value):
                self.assertEqual(self.request(self.logs_path + "&context=" + value)[0], 400)
        code, _, data = self.request(self.logs_path + "&q=&context=10")
        self.assertEqual(code, 200)
        result = json.loads(data)
        self.assertEqual(result["matched"], len(self.entries))
        self.assertEqual(result["entries"], self.entries)
        self.assertNotIn("highlights", result)

    def test_highlights_map_casefold_expansion_to_original_code_points(self):
        self.entries = [
            {**self.entries[0], "message": "🙂Straße STRASSE"},
            {**self.entries[1], "message": "ß" + "s" * web.MAX_HIGHLIGHTS},
        ]
        self.snapshot()
        code, _, data = self.request(self.logs_path + "&q=STRASSE")
        self.assertEqual(code, 200)
        result = json.loads(data)
        self.assertEqual(result["entries"], self.entries[:1])
        self.assertEqual(result["highlights"], [[[1, 7], [8, 15]]])

        code, _, data = self.request(self.logs_path + "&q=s")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["highlights"][1], [[index, index + 1] for index in range(web.MAX_HIGHLIGHTS)])

    def test_service_catalog_follows_published_snapshots(self):
        path = self.directory / "new-service.json"
        path.write_text(json.dumps({"collected_at": time.time(), "status": "ready", "entries": self.entries}))
        (self.directory / "bad directory.json").write_text(path.read_text())
        (self.directory / ".readers.json").write_text(json.dumps({"collected_at": time.time(), "readers": {}}))
        code, _, data = self.request("/api/services")
        self.assertEqual(code, 200)
        self.assertEqual([service["name"] for service in json.loads(data)["services"]], ["new-service", self.service])
        self.assertEqual(self.request("/api/logs?service=new-service")[0], 200)
        path.unlink()
        self.assertEqual(self.request("/api/logs?service=new-service")[0], 404)

    def test_missing_and_stale_snapshots_return_no_logs(self):
        (self.directory / f"{self.service}.json").unlink()
        self.assertEqual(self.request(self.logs_path)[0], 404)
        self.snapshot(age=web.SNAPSHOT_MAX_AGE + 1)
        code, _, data = self.request(self.logs_path)
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(data)["entries"], [])


if __name__ == "__main__":
    unittest.main()
