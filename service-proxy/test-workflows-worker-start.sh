#!/usr/bin/env sh
set -eu

openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -subj /CN=localhost -addext subjectAltName=DNS:localhost -days 1 \
    -keyout /tmp/workflows-test.key -out /tmp/workflows-test.pem 2>/dev/null
nginx -t -c /test/test-workflows-worker-start.conf
nginx -c /test/test-workflows-worker-start.conf
trap 'nginx -s quit -c /test/test-workflows-worker-start.conf' EXIT

base=https://localhost:8080
endpoint=/api/heartbeat/worker-start/v1

expect_status() {
    expected="$1"
    shift
    status="$(curl -sS --max-time 5 --path-as-is --cacert /tmp/workflows-test.pem \
        -D /tmp/headers -o /tmp/body -w '%{http_code}' "$@")"
    if [ "$status" != "$expected" ]; then
        printf 'Expected %s, observed %s for %s\n' "$expected" "$status" "$*" >&2
        cat /tmp/body >&2
        exit 1
    fi
}

for path in / /api/config "${endpoint}/" "${endpoint}-other"; do
    expect_status 302 "${base}${path}"
    grep -qi '^Location: https://auth.braingeneers.gi.ucsc.edu/oauth2/start' /tmp/headers
    expect_status 200 -H 'Authorization: Bearer test-browser' -H 'X-Email: spoofed@example.org' "${base}${path}"
    grep -qx 'portal' /tmp/body
    grep -qi '^Observed-Email: fixture@example.org' /tmp/headers
    if grep -Eqi '^(Observed-Authorization:|Cache-Control: no-store)' /tmp/headers; then exit 1; fi
done

for token in '' 'Bearer test-browser'; do
    expect_status 401 -H "Authorization: ${token}" -d '{}' "${base}${endpoint}"
    grep -qx 'invalid pod token' /tmp/body
    grep -qi '^Cache-Control: no-store' /tmp/headers
    grep -qi '^Strict-Transport-Security:' /tmp/headers
    if grep -Eqi '^(Location:|Set-Cookie:|Cache-Control: public)' /tmp/headers; then exit 1; fi
done

expect_status 200 \
    -H 'Authorization: Bearer test-pod' -H 'Content-Type: application/json' \
    -H 'Cookie: fixture=cookie' -H 'X-Email: spoofed@example.org' \
    -H 'X-User: spoofed' -H 'X-Groups: spoofed' -H 'X-Name: spoofed' \
    -H 'X-Given-Name: spoofed' -H 'X-Family-Name: spoofed' \
    -H 'X-Preferred-Username: spoofed' -H 'X-Subject: spoofed' \
    -H 'X-Forwarded-For: 192.0.2.1' -H 'X-Unexpected: spoofed' \
    -d '{}' "${base}${endpoint}"
grep -qx 'worker start' /tmp/body
grep -qi '^Observed-Type: application/json' /tmp/headers
grep -qi '^Observed-Length: 2' /tmp/headers

for path in "${endpoint}?" "${endpoint}?extra=1" /api/heartbeat/worker%2dstart/v1 \
    /api/heartbeat//worker-start/v1 /api/heartbeat/./worker-start/v1; do
    expect_status 404 -H 'Authorization: Bearer test-pod' -d '{}' --request-target "$path" "${base}${endpoint}"
done
for method in GET PUT OPTIONS; do
    expect_status 405 -X "$method" "${base}${endpoint}"
done
expect_status 404 -H 'Authorization: Bearer test-pod' -d '{}' "http://localhost:8081${endpoint}"

head -c 1024 /dev/zero > /tmp/worker-start-body
expect_status 200 -H 'Authorization: Bearer test-pod' \
    --data-binary @/tmp/worker-start-body "${base}${endpoint}"
printf 'x' >> /tmp/worker-start-body
for encoding in 'Expect:' 'Transfer-Encoding: chunked'; do
    expect_status 413 -H 'Authorization: Bearer test-pod' -H "$encoding" \
        --data-binary @/tmp/worker-start-body "${base}${endpoint}"
done

echo 'Workflows worker start transport and ordinary portal authentication verified.'
