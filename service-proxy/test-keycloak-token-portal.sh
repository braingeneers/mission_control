#!/usr/bin/env sh
set -eu

config=/test/test-keycloak-token-portal.conf
origin=http://127.0.0.1:8080
nginx -t -c "$config"
nginx -c "$config"
trap 'nginx -s quit -c "$config"' EXIT

for path in /generate_token /generate_token/keycloak/other; do
    code=$(curl -sS --max-time 5 -D /tmp/headers -o /dev/null -w '%{http_code}' "$origin$path")
    test "$code" = 302
    grep -qi '^Location: https://auth.braingeneers.gi.ucsc.edu/oauth2/start' /tmp/headers
done

body=$(curl -fsS --max-time 5 -H 'Authorization: Bearer fixture-legacy' "$origin/generate_token")
test "$body" = '/generate_token|fixture-user|'
for path in /generate_token/keycloak /generate_token/keycloak/callback; do
    body=$(curl -fsS --max-time 5 -H 'X-User: spoofed' -H 'Authorization: Bearer untrusted' "$origin$path")
    test "$body" = "$path||"
done

curl -fsS --max-time 5 "$origin/generate_token/keycloak/callback?code=callback-fixture" -o /dev/null
if grep -q 'callback-fixture' /tmp/portal-access.log; then
    echo 'The token callback query reached the access log.' >&2
    exit 1
fi
grep -q 'GET /generate_token/keycloak ' /tmp/portal-access.log
echo 'Only the two personal-token paths skip Auth0; the callback credential is excluded from access logs.'
