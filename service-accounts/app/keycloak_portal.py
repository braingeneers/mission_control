"""Optional personal-token issuance during Auth0 compatibility."""

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlencode, urlsplit

import requests
from flask import redirect, request
from werkzeug.serving import WSGIRequestHandler


ISSUER = "https://oauth2.braingeneers.gi.ucsc.edu/realms/braingeneers-web"
AUDIENCE = "mission-control-workstation-api"
CALLBACK_PATH = "/generate_token/keycloak/callback"
COOKIE = "__Host-braingeneers-token-flow"
FLOW_SECONDS = 600


class TokenServiceRequestHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        if unquote(self.path.partition("?")[0]) != CALLBACK_PATH:
            super().log_request(code, size)


def _https_url(url):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.hostname and parts.username is None
            and "?" not in url and "#" not in url and not any(char.isspace() for char in url))


def _token_claims(access_token):
    _, payload, _ = access_token.split(".")
    claims = json.loads(base64.b64decode(payload + "=" * (-len(payload) % 4), b"-_", validate=True))
    if not isinstance(claims, dict):
        raise ValueError("Invalid JWT claims.")
    return claims


def register_keycloak_portal(app, json_response, format_utc):
    client_id = os.environ.get("PORTAL_KEYCLOAK_CLIENT_ID")
    secret = os.environ.get("PORTAL_KEYCLOAK_CLIENT_SECRET")
    secret_file = os.environ.get("PORTAL_KEYCLOAK_CLIENT_SECRET_FILE")
    callback = os.environ.get("PORTAL_KEYCLOAK_CALLBACK")
    if not any((client_id, secret, secret_file, callback)):
        return
    if secret_file:
        if secret:
            raise ValueError("Configure one Keycloak token portal client secret source.")
        try:
            secret = Path(secret_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ValueError("Could not read the Keycloak token portal client secret file.") from None
        if not secret:
            raise ValueError("The Keycloak token portal client secret file is empty.")
    issuer = os.environ.get("PORTAL_KEYCLOAK_ISSUER", ISSUER).rstrip("/")
    if (not all((client_id, secret, callback)) or not _https_url(issuer)
            or not _https_url(callback) or urlsplit(callback).path != CALLBACK_PATH):
        raise ValueError("The Keycloak token portal requires a trusted HTTPS issuer and exact callback.")
    oidc = issuer + "/protocol/openid-connect/"

    @app.get("/generate_token/keycloak")
    def personal_start():
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        response = redirect(oidc + "auth?" + urlencode({
            "client_id": client_id, "response_type": "code", "scope": "openid profile email",
            "redirect_uri": callback, "state": state, "code_challenge": challenge,
            "code_challenge_method": "S256", "kc_idp_hint": "cilogon",
        }))
        response.set_cookie(
            COOKIE, state + "." + verifier, max_age=FLOW_SECONDS, secure=True, httponly=True, samesite="Lax",
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get(CALLBACK_PATH)
    def personal_callback():
        state, _, verifier = request.cookies.get(COOKIE, "").partition(".")
        returned_state, code = request.args.get("state", ""), request.args.get("code")
        if (not code or not verifier or not state.isascii() or not returned_state.isascii()
                or not hmac.compare_digest(state, returned_state)):
            response = json_response({"error": "Start again from the Keycloak token page."}, status=400)
        else:
            response = issue_personal_token(code, verifier)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="Lax")
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def issue_personal_token(code, verifier):
        try:
            reply = requests.post(
                oidc + "token", auth=(client_id, secret), timeout=10, allow_redirects=False,
                data={"grant_type": "authorization_code", "redirect_uri": callback,
                      "code": code, "code_verifier": verifier},
            )
            if reply.status_code != 200:
                raise ValueError("Authorization code was rejected.")
            data = reply.json()
            access_token = data["access_token"]
            claims = _token_claims(access_token)
            exp = claims.get("exp")
            aud = claims.get("aud")
            subject = claims.get("sub")
            if (str(data.get("token_type")).lower() != "bearer" or claims.get("iss") != issuer
                    or claims.get("azp") != client_id or not isinstance(subject, str) or not subject
                    or not (aud == AUDIENCE or isinstance(aud, list) and AUDIENCE in aud)
                    or type(exp) is not int or exp <= datetime.now(timezone.utc).timestamp()):
                raise ValueError("Invalid workstation token.")
            expires_at = format_utc(datetime.fromtimestamp(exp, timezone.utc))
        except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError, requests.RequestException):
            return json_response({"error": "Keycloak could not issue an access token. Start again."}, status=502)

        groups = claims.get("groups")
        email = claims.get("email")
        if (claims.get("email_verified") is not True or not isinstance(email, str) or not email.strip()
                or not isinstance(groups, list) or "/lab-web" not in groups):
            return json_response({"error": "A verified lab member account is required."}, status=403)
        # Return the existing wrapper without persisting the refresh grant.
        return json_response({"access_token": access_token, "expires_at": expires_at})
