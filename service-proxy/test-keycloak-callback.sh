#!/bin/sh
set -eu

# Model a split OAuth2 Proxy session. Each cookie fits the browser limit,
# while the combined response headers exceed nginx's default buffer.
awk 'BEGIN {
    for (cookie = 0; cookie < 3; cookie++) {
        printf "add_header Set-Cookie \"__Host-braingeneers-keycloak_%d=", cookie
        for (byte = 0; byte < 3300; byte++) printf "a"
        print "; Path=/; Secure; HttpOnly; SameSite=Lax\";"
    }
}' > /tmp/test-keycloak-cookies.conf

nginx -t -c /test/test-keycloak-callback.conf
nginx -c /test/test-keycloak-callback.conf
trap 'nginx -s quit -c /test/test-keycloak-callback.conf' EXIT

for host in accounts.braingeneers.gi.ucsc.edu auth-keycloak.braingeneers.gi.ucsc.edu; do
    status=$(curl -sS --max-time 5 -D /tmp/callback-headers -o /dev/null -w '%{http_code}' \
        -H "Host: ${host}" http://127.0.0.1:8080/oauth2/callback)
    if [ "${status}" != 302 ]; then
        printf '%s callback returned HTTP %s, expected 302\n' "${host}" "${status}" >&2
        exit 1
    fi
    test "$(grep -ic '^Set-Cookie: __Host-braingeneers-keycloak_' /tmp/callback-headers)" -eq 3
done
echo 'Both Keycloak pilot callbacks forward the complete split session.'
