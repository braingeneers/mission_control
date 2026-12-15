#!/usr/bin/env python3
"""Enroll one workstation's public key for scoped Keycloak maintenance."""

import argparse
import json
import os
import re
import ssl
import stat
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener


HOST = "oauth2.braingeneers.gi.ucsc.edu"
REALM = "braingeneers-web"
ISSUER = f"https://{HOST}/realms/{REALM}"
ADMIN = f"/admin/realms/{REALM}"
MARKER = "mission-control-maintenance"
BOOTSTRAP = "mission-control-bootstrap"
SCOPES = {"kc-admin-api", "roles"}


class EnrollmentError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_bootstrap_secret(path):
    path = Path(path).expanduser()
    with path.open() as source:
        metadata = os.fstat(source.fileno())
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077):
            raise EnrollmentError("The bootstrap secret must be an owner-only regular file")
        secret = source.read(1025).strip()
    if not secret or len(secret) > 1024:
        raise EnrollmentError("The bootstrap secret file has an invalid length")
    return secret


def read_public_key(path):
    with Path(path).expanduser().open() as source:
        key = source.read(4097).strip()
    if not re.fullmatch(r"-----BEGIN PUBLIC KEY-----\n[A-Za-z0-9+/=\n]+\n-----END PUBLIC KEY-----", key):
        raise EnrollmentError("Provide only the PEM public key")
    return key


class AdminClient:
    def __init__(self, issuer, ca_file, secret):
        url = urlsplit(issuer)
        if issuer != ISSUER or ca_file:
            if (url.scheme != "https" or url.path != f"/realms/{REALM}" or url.query or url.fragment
                    or url.hostname not in {"127.0.0.1", "::1"} or not url.port
                    or url.netloc not in {f"127.0.0.1:{url.port}", f"[::1]:{url.port}"}):
                raise EnrollmentError("Use the hosted issuer or the exact HTTPS loopback test issuer")
        self.origin = f"https://{url.netloc}"
        context = ssl.create_default_context(cafile=ca_file)
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())
        self.token = None
        response = self.send("POST", url.path + "/protocol/openid-connect/token", 200, form={
            "grant_type": "client_credentials", "client_id": BOOTSTRAP, "client_secret": secret,
        })
        token = response.get("access_token")
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", token):
            raise EnrollmentError("Keycloak did not return a usable bootstrap access token")
        self.token = token

    def send(self, method, path, expected, payload=None, form=None):
        headers = {"Accept": "application/json"}
        data = None
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urlencode(form).encode()
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        request = Request(self.origin + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=10) as response:
                if response.status != expected:
                    raise EnrollmentError(f"{method} {urlsplit(path).path} returned HTTP {response.status}")
                return json.load(response) if expected == 200 else None
        except HTTPError as error:
            error.close()
            if path.endswith("/token") and error.code in (400, 401):
                raise EnrollmentError("Keycloak rejected the bootstrap client. Check that the operator enabled it and selected its current secret.") from None
            raise EnrollmentError(f"{method} {urlsplit(path).path} returned HTTP {error.code}") from None
        except (URLError, OSError, ValueError):
            raise EnrollmentError(f"{method} {urlsplit(path).path} did not complete over HTTPS") from None

    def get(self, path):
        return self.send("GET", ADMIN + path, 200)

    def post(self, path, payload, expected=201):
        return self.send("POST", ADMIN + path, expected, payload)


def enroll(admin, client_id, public_key):
    if admin.get("/events/config").get("adminEventsEnabled") is not True:
        raise EnrollmentError("Enable Save admin events in the Braingeneers Web realm before enrollment")

    clients = "/clients"
    query = clients + "?" + urlencode({"clientId": client_id})
    definition = {
        "clientId": client_id, "protocol": "openid-connect", "clientAuthenticatorType": "client-jwt",
        "publicClient": False, "bearerOnly": False, "serviceAccountsEnabled": True,
        "standardFlowEnabled": False, "directAccessGrantsEnabled": False, "implicitFlowEnabled": False,
        "fullScopeAllowed": False,
    }
    attributes = {
        "jwt.credential.public.key": public_key,
        "token.endpoint.auth.signing.alg": "RS256",
        "access.token.lifespan": "300",
        "oauth2.device.authorization.grant.enabled": "false",
        "oidc.ciba.grant.enabled": "false",
    }

    def find_client():
        matches = admin.get(query)
        if len(matches) > 1 or any(match.get("clientId") != client_id for match in matches):
            raise EnrollmentError("The client lookup did not identify one exact enrollment")
        return matches[0] if matches else None

    client = find_client()
    if client is None:
        admin.post(clients, dict(definition, enabled=False, attributes=attributes,
                                  defaultClientScopes=sorted(SCOPES), optionalClientScopes=[]))
        client = find_client()
        if client is None:
            raise EnrollmentError("The created client could not be read back")
    client_path = f"{clients}/{quote(client['id'], safe='')}"
    client = admin.get(client_path)
    if any(client.get(k) != v for k, v in definition.items()) or any(
            client.get(prop) for prop in ("redirectUris", "webOrigins", "protocolMappers",
                                          "authorizationServicesEnabled", "authenticationFlowBindingOverrides")):
        raise EnrollmentError("The existing client has different authentication or broader access settings")
    actual_attrs = client.get("attributes") or {}
    if (str(actual_attrs.get("jwt.credential.public.key", "")).strip() != public_key
            or any(actual_attrs.get(k) != v for k, v in attributes.items() if k != "jwt.credential.public.key")
            or actual_attrs.get("use.jwks.url", "false") != "false"
            or actual_attrs.get("standard.token.exchange.enabled", "false") != "false"
            or actual_attrs.get("jwt.credential.certificate")):
        raise EnrollmentError("The existing client has a different key or credential configuration")
    # Keycloak optionally adds its built-in service-account claim mappers.
    if (set(client.get("defaultClientScopes") or ()) - {"service_account"} != SCOPES
            or client.get("optionalClientScopes")):
        raise EnrollmentError("The existing client has different token scopes")

    roles = "/roles"
    default_role = admin.get(f"{roles}/default-roles-{REALM}")
    marker = next((role for role in admin.get(roles + "?" + urlencode({"search": MARKER}))
                   if role["name"] == MARKER), None)
    if marker is None:
        admin.post(roles, {"name": MARKER, "description": "Scoped Keycloak web-realm maintenance operations"})
        marker = admin.get(f"{roles}/{MARKER}")
    if marker.get("clientRole") or marker.get("composite"):
        raise EnrollmentError("The maintenance marker must be a non-composite realm role")

    actor = admin.get(client_path + "/service-account-user")
    actor_path = "/users/" + quote(actor["id"], safe="")
    if not actor.get("enabled") or admin.get(actor_path + "/groups?max=1"):
        raise EnrollmentError("The service account is disabled or has group memberships")

    def check_maps(path, allowed):
        mappings = admin.get(path)
        if mappings.get("clientMappings"):
            raise EnrollmentError("The existing enrollment has additional client role mappings")
        assigned = {role["id"] for role in mappings.get("realmMappings") or ()}
        if not assigned.issubset(allowed):
            raise EnrollmentError("The existing enrollment has additional realm role mappings")
        return assigned

    actor_map = actor_path + "/role-mappings"
    client_map = client_path + "/scope-mappings"
    allowed = {marker["id"]}
    if not client.get("enabled"):
        # Default realm roles are normally applied when Keycloak creates the service account.
        assigned = check_maps(actor_map, allowed | {default_role["id"]})
        check_maps(client_map, allowed)
        if default_role["id"] in assigned:
            admin.send("DELETE", ADMIN + actor_map + "/realm", 204, [default_role])
        for path in (actor_map, client_map):
            if marker["id"] not in check_maps(path, allowed):
                admin.post(path + "/realm", [marker], 204)
    if any(check_maps(path, allowed) != allowed for path in (actor_map, client_map)):
        raise EnrollmentError("The maintenance role is missing from the actor or client scope")
    if not client.get("enabled"):
        admin.send("PUT", ADMIN + client_path, 204, {"enabled": True})
        if admin.get(client_path).get("enabled") is not True:
            raise EnrollmentError("Keycloak did not confirm that the maintenance client is enabled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--public-key", default="~/.ssh/keycloak-web-maintenance.pub.pem")
    parser.add_argument("--bootstrap-secret", default="~/.ssh/keycloak-web-bootstrap.secret")
    parser.add_argument("--issuer", default=ISSUER)
    parser.add_argument("--ca-file", help="CA for an HTTPS loopback test issuer")
    args = parser.parse_args()
    try:
        if not re.fullmatch(rf"{MARKER}-[a-z0-9][a-z0-9-]{{0,79}}", args.client_id):
            raise EnrollmentError(f"Use an individual client ID starting with {MARKER}-")
        public_key = read_public_key(args.public_key)
        admin = AdminClient(args.issuer, args.ca_file, read_bootstrap_secret(args.bootstrap_secret))
        enroll(admin, args.client_id, public_key)
    except (EnrollmentError, OSError, KeyError, TypeError, ValueError) as error:
        print(f"Keycloak maintenance enrollment failed. {error}" if isinstance(error, EnrollmentError)
              else "Keycloak maintenance enrollment failed. Check the input files and server response.", file=sys.stderr)
        return 1
    print(f"Keycloak maintenance client {args.client_id} is enrolled.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
