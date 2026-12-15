#!/usr/bin/env python3
"""Authenticate to the Keycloak web maintenance API with a workstation RSA key."""

import argparse
import base64
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
from uuid import uuid4


HOST = "oauth2.braingeneers.gi.ucsc.edu"
REALM = "braingeneers-web"
REALM_PATH = f"/realms/{REALM}"
DEFAULT_ISSUER = f"https://{HOST}{REALM_PATH}"
DEFAULT_KEY_FILE = "~/.ssh/keycloak-web-maintenance.pem"
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
ASSERTION_LIFETIME = 45
TIMEOUT = 8
MAX_RESPONSE_BYTES = 1024 * 1024
LOGIN_THEMES = ("", "braingeneers", "keycloak", "keycloak.v2")
USERNAME_POLICIES = {"admin-only": ["admin"], "admin-and-user": ["admin", "user"]}


class MaintenanceError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def issuer_origin(issuer, ca_file):
    try:
        parsed = urlsplit(issuer)
        port = parsed.port
    except ValueError:
        raise MaintenanceError("Invalid Keycloak issuer URL") from None
    if (parsed.scheme != "https" or parsed.path != REALM_PATH or parsed.query or parsed.fragment
            or parsed.username is not None or parsed.password is not None):
        raise MaintenanceError(f"Use an HTTPS issuer ending in {REALM_PATH}")
    if parsed.netloc == HOST and ca_file is None:
        return f"https://{HOST}"
    if parsed.hostname in {"127.0.0.1", "::1", "localhost"} and port:
        host = "[::1]" if parsed.hostname == "::1" else parsed.hostname
        if parsed.netloc == f"{host}:{port}":
            return f"https://{parsed.netloc}"
    raise MaintenanceError("Use the hosted issuer or an explicit HTTPS loopback port. A custom CA is for loopback only.")


def private_key_file(path):
    try:
        key = Path(path).expanduser().resolve(strict=True)
        metadata = key.stat()
    except (OSError, RuntimeError, ValueError):
        raise MaintenanceError("Could not find the workstation signing key") from None
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise MaintenanceError("The signing key must be an owner-only regular file owned by the current user")
    return key


def base64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def sign_assertion(client_id, audience, key_file):
    now = int(time.time())
    claims = {"iss": client_id, "sub": client_id, "aud": audience, "iat": now,
              "exp": now + ASSERTION_LIFETIME, "jti": str(uuid4())}
    signing_input = b".".join(
        base64url(json.dumps(part, separators=(",", ":")).encode("ascii"))
        for part in ({"alg": "RS256", "typ": "JWT"}, claims)
    )
    try:
        signature = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(key_file), "-passin", "pass:",
             "-sigopt", "rsa_padding_mode:pkcs1"],
            input=signing_input, capture_output=True, check=True, timeout=TIMEOUT,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise MaintenanceError("Could not sign the client assertion with the local RSA PEM key") from None
    return (signing_input + b"." + base64url(signature)).decode("ascii")


class MaintenanceClient:
    """Call the realm's maintenance resource through its HTTPS origin."""

    def __init__(self, issuer, client_id, key_file, ca_file=None):
        origin = issuer_origin(issuer, ca_file)
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", client_id):
            raise MaintenanceError("Use the registered maintenance client ID containing letters, digits, dots, underscores or hyphens")
        self.client_id = client_id
        self.key_file = private_key_file(key_file)
        self.token_url = f"{origin}{REALM_PATH}/protocol/openid-connect/token"
        self.maintenance_url = f"{origin}/admin/realms/{REALM}/mission-control-maintenance"
        try:
            context = ssl.create_default_context(cafile=Path(ca_file).expanduser() if ca_file else None)
        except (OSError, ValueError):
            raise MaintenanceError("Could not load TLS trust settings") from None
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())

    def _request_json(self, request):
        endpoint = urlsplit(request.full_url).path
        label = f"{request.get_method()} {endpoint}"
        try:
            with self.opener.open(request, timeout=TIMEOUT) as response:
                if response.status == 204:
                    return None
                if response.headers.get_content_type() != "application/json":
                    raise MaintenanceError(f"{label} returned an unexpected content type")
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            error.close()
            raise MaintenanceError(f"{label} returned HTTP {error.code}", error.code) from None
        except (URLError, OSError, HTTPException):
            raise MaintenanceError(f"{label} failed over HTTPS") from None
        if len(body) > MAX_RESPONSE_BYTES:
            raise MaintenanceError(f"{label} returned more data than expected")
        try:
            reply = json.loads(body)
        except (UnicodeError, ValueError):
            raise MaintenanceError(f"{label} returned invalid JSON") from None
        if not isinstance(reply, dict):
            raise MaintenanceError(f"{label} returned an unexpected JSON value")
        return reply

    def _token(self):
        form = urlencode({
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_assertion_type": ASSERTION_TYPE,
            "client_assertion": sign_assertion(self.client_id, self.token_url, self.key_file),
        }).encode("ascii")
        reply = self._request_json(Request(
            self.token_url, data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        ))
        token = reply.get("access_token") if reply is not None else None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
            raise MaintenanceError("Keycloak's token response did not contain a usable access token")
        return token

    def _maintenance_request(self, method, route, payload=None):
        if not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)+", route):
            raise MaintenanceError("Use a path within the Keycloak maintenance resource")
        headers = {"Authorization": "Bearer " + self._token(), "Accept": "application/json"}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        return self._request_json(Request(
            self.maintenance_url + route, data=data, headers=headers, method=method,
        ))

    def get(self, route):
        return self._maintenance_request("GET", route)

    def post(self, route, payload):
        return self._maintenance_request("POST", route, payload)


def login_settings(client):
    reply = client.get("/login-settings")
    if reply is None:
        raise MaintenanceError("The login-settings resource returned no settings")
    theme = reply.get("loginTheme")
    roles = reply.get("usernameEditRoles")
    admin_events = reply.get("adminEventsEnabled")
    if (not isinstance(theme, str) or not re.fullmatch(r"[A-Za-z0-9._-]{0,80}", theme)
            or not isinstance(roles, list) or any(role not in ("admin", "user") for role in roles)
            or not isinstance(admin_events, bool)):
        raise MaintenanceError("Keycloak returned unexpected login settings")
    return {"loginTheme": theme, "usernameEditRoles": sorted(roles), "adminEventsEnabled": admin_events}


def change_setting(client, route, before, after, setting, desired):
    if client.post(route, {"expected": before, "value": after}) is not None:
        raise MaintenanceError("Keycloak returned an unexpected change response. Check current settings before retrying.")
    try:
        settings = login_settings(client)
    except MaintenanceError as error:
        raise MaintenanceError(f"Keycloak accepted the change but current settings could not be verified. {error}") from None
    if settings[setting] != desired:
        raise MaintenanceError("Keycloak accepted the change but the current setting differs. Check current settings before retrying.")
    return settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-id", required=True, help="registered Keycloak maintenance client ID")
    parser.add_argument("--key-file", default=DEFAULT_KEY_FILE, help=f"owner-only RSA PEM file (default: {DEFAULT_KEY_FILE})")
    parser.add_argument("--issuer", default=DEFAULT_ISSUER, help=f"web realm issuer (default: {DEFAULT_ISSUER})")
    parser.add_argument("--ca-file", help="CA certificate file for an HTTPS loopback test issuer")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="check read access to the login settings")
    commands.add_parser("show", help="display the current login settings")
    theme = commands.add_parser("set-login-theme", help="change the login theme if its current value matches")
    theme.add_argument("--expected", required=True, choices=LOGIN_THEMES, help="current theme, or an empty string for the default")
    theme.add_argument("--value", required=True, choices=LOGIN_THEMES, help="new theme, or an empty string for the default")
    username = commands.add_parser("set-username-edit", help="change who can edit usernames if the current policy matches")
    username.add_argument("--expected", required=True, choices=USERNAME_POLICIES, help="current username editor policy")
    username.add_argument("--value", required=True, choices=USERNAME_POLICIES, help="new username editor policy")
    args = parser.parse_args()
    try:
        client = MaintenanceClient(args.issuer, args.client_id, args.key_file, args.ca_file)
        if args.command == "set-login-theme":
            settings = change_setting(client, "/login-theme", args.expected, args.value, "loginTheme", args.value)
        elif args.command == "set-username-edit":
            settings = change_setting(client, "/username-edit", args.expected, args.value, "usernameEditRoles",
                                      USERNAME_POLICIES[args.value])
        else:
            settings = login_settings(client)
    except MaintenanceError as error:
        print(f"Keycloak maintenance {args.command} failed. {error}", file=sys.stderr)
        return 1
    if args.command == "check":
        print("Keycloak maintenance login settings are readable.")
    else:
        print(json.dumps(settings, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
