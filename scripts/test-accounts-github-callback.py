#!/usr/bin/env python3
"""Verify callback redaction using the deployed vhost and an isolated gateway stub."""
import json
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class CallbackRedactionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        command = ["docker", "compose", "--profile", "keycloak-pilot", "-f", "docker-compose.yaml"]
        for overlay in ("keycloak-browser", "keycloak-service-logs", "keycloak-machine"):
            command += ["-f", f"docker-compose.{overlay}.yaml"]
        config = json.loads(subprocess.check_output(command + ["config", "--format", "json"], cwd=ROOT))
        cls.gateway = config["services"]["oauth2-proxy-keycloak"]["image"]
        cls.edge = config["services"]["service-proxy"]["image"]

    def test_gateway_rejects_unauthenticated_callback_without_login_redirect(self):
        script = r'''
set -eu
sed -e 's|https://oauth2.braingeneers.gi.ucsc.edu|https://oidc.example.test|g' \
    -e 's|http://accounts-console-ingress:8000|http://127.0.0.1:8750|g' /tmp/base.cfg >/tmp/stub.cfg
/bin/oauth2-proxy --config=/tmp/stub.cfg --client-secret=fixture \
    --cookie-secret=abcdefghijklmnopqrstuvwxyz123456 --http-address=127.0.0.1:4180 >/tmp/log 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true' EXIT
for i in $(seq 1 30); do
    if wget -q -O /dev/null http://127.0.0.1:4180/ping 2>/dev/null; then break; fi
    sleep 0.1
done
for target in '/connect/github/callback?code=synthetic-oauth-code&state=synthetic-oauth-state' '/connect/github/callback'; do
    wget -S -O /dev/null --header 'X-Forwarded-Proto: https' --header 'Host: accounts.example.test' \
        "http://127.0.0.1:4180$target" >/tmp/response 2>&1 || true
    grep -q 'HTTP/1.1 401 Unauthorized' /tmp/response
    if grep -Eq 'Location:|synthetic-oauth-' /tmp/response; then exit 1; fi
done
if grep -q 'synthetic-oauth-' /tmp/log; then exit 1; fi
'''
        result = subprocess.run([
            "docker", "run", "--rm", "--network", "none", "-i", "--entrypoint", "sh",
            "--volume", f"{ROOT / 'oauth2-proxy/keycloak.cfg'}:/tmp/base.cfg:ro", self.gateway, "-s",
        ], input=script, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_edge_logs_and_referrer_headers(self):
        # Start only Nginx and a synthetic upstream, with no network access.
        # The upstream closes the connection on demand so nginx logs a real
        # upstream failure at error severity. Its own logs are disabled.
        script = r'''
set -eu
cat >/tmp/accounts-edge.conf <<'NGINX'
events {}
http {
    access_log /tmp/accounts-edge-access.log combined;
    error_log /tmp/accounts-edge-error.log;
    upstream accounts.braingeneers.gi.ucsc.edu { server 127.0.0.1:8081; }
    server {
        listen 127.0.0.1:8081;
        access_log off;
        error_log /dev/null;
        location / {
            if ($http_x_fixture_mode = fail) { return 444; }
            if ($http_x_fixture_mode = unauthenticated) { return 401; }
            if ($uri = /connect/github/callback) {
                return 303 /users/fixture;
            }
            add_header Referrer-Policy strict-origin;
            return 200 "$request_uri";
        }
    }
    server {
        listen 127.0.0.1:8080;
        server_name accounts.braingeneers.gi.ucsc.edu;
        access_log /tmp/accounts-edge-access.log combined;
        include /etc/nginx/vhost.d/accounts.braingeneers.gi.ucsc.edu;
        location / { proxy_pass http://accounts.braingeneers.gi.ucsc.edu; }
    }
}
NGINX
nginx -t -c /tmp/accounts-edge.conf
nginx -c /tmp/accounts-edge.conf
trap 'nginx -s quit -c /tmp/accounts-edge.conf' EXIT
failure=0
callback='http://127.0.0.1:8080/connect/github/callback?code=synthetic-oauth-code&state=synthetic-oauth-state'
for mode in success unauthenticated fail; do
    case "$mode" in
        success) expected=303 ;;
        unauthenticated) expected=401 ;;
        fail) expected=502 ;;
    esac
    actual=$(curl -sS --max-time 5 -o /tmp/accounts-body -D /tmp/accounts-headers -w '%{http_code}' \
        -H 'Host: accounts.braingeneers.gi.ucsc.edu' -H "X-Fixture-Mode: $mode" "$callback")
    if [ "$actual" != "$expected" ]; then
        echo "$mode: expected response $expected, got $actual" >&2
        failure=1
    fi
    if ! grep -qi '^Referrer-Policy: no-referrer' /tmp/accounts-headers; then
        echo "$mode: callback response lacks no-referrer policy" >&2
        failure=1
    fi
    if grep -Eq 'synthetic-oauth-(code|state)' /tmp/accounts-headers /tmp/accounts-body; then
        echo "$mode: callback response contains sensitive query values" >&2
        failure=1
    fi
done
# The callback policy must not override the Origin behavior of existing forms.
curl -fsS -o /dev/null -D /tmp/accounts-headers \
    -H 'Host: accounts.braingeneers.gi.ucsc.edu' http://127.0.0.1:8080/
if grep -qi '^Referrer-Policy: no-referrer' /tmp/accounts-headers ||
        ! grep -qi '^Referrer-Policy: strict-origin' /tmp/accounts-headers; then
    echo 'Edge unexpectedly changes normal page referrer policy' >&2
    failure=1
fi
for logfile in /tmp/accounts-edge-access.log /tmp/accounts-edge-error.log; do
    if grep -Eq 'synthetic-oauth-(code|state)' "$logfile"; then
        echo "Callback query values leaked to $logfile" >&2
        failure=1
    fi
done
exit "$failure"
'''
        result = subprocess.run([
            "docker", "run", "--rm", "--network", "none", "-i", "--entrypoint", "sh",
            "--volume", f"{ROOT / 'service-proxy'}:/etc/nginx/vhost.d:ro",
            self.edge, "-s",
        ], input=script, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
