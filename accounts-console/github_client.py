"""Restricted GitHub OAuth and organization administration transports."""

import re
import threading
import time
from datetime import datetime
from urllib.parse import urlencode

import requests
from joserfc import jwt
from joserfc.jwk import RSAKey


API = "https://api.github.com"
ORG = "braingeneers"
ORG_PATH = f"/orgs/{ORG}"
API_VERSION = "2026-03-10"
TIMEOUT = (5, 15)


class GitHubError(Exception):
    """Provider errors intentionally omit URLs, response payloads and credentials."""

    def __init__(self, status=None, retry_after=None):
        super().__init__("GitHub request or response could not be verified.")
        self.status = status
        self.retry_after = retry_after


def validate_login(text: str) -> str:
    if (
        not isinstance(text, str)
        or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}", text)
    ):
        raise ValueError("Invalid GitHub username.")
    return text


def _valid_id(value):
    return type(value) is int and value > 0


def _require_id(value):
    if not _valid_id(value):
        raise ValueError("Invalid GitHub numeric ID.")
    return value


def _retry_after(response):
    value = response.headers.get("Retry-After")
    if value and re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    if response.headers.get("X-RateLimit-Remaining") == "0":
        reset = response.headers.get("X-RateLimit-Reset", "")
        if re.fullmatch(r"[0-9]{1,10}", reset):
            return max(0, int(reset) - int(time.time()))
    return None


def _request(method, url, expected, *, token=None, oauth=False, **kwargs):
    headers = {"Accept": "application/json" if oauth else "application/vnd.github+json"}
    if not oauth:
        headers["X-GitHub-Api-Version"] = API_VERSION
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with requests.Session() as session:
            # Do not substitute netrc credentials or implicit environment proxies.
            session.trust_env = False
            response = session.request(
                method, url, headers=headers, timeout=TIMEOUT,
                allow_redirects=False, **kwargs,
            )
    except requests.RequestException:
        raise GitHubError() from None
    if response.status_code != expected:
        raise GitHubError(response.status_code, _retry_after(response))
    return response


def _json(response, expected_type):
    try:
        data = response.json()
    except ValueError:
        raise GitHubError() from None
    if not isinstance(data, expected_type):
        raise GitHubError()
    return data


def _identity(value):
    if not isinstance(value, dict) or not _valid_id(value.get("id")):
        raise GitHubError()
    try:
        login = validate_login(value.get("login"))
    except ValueError:
        raise GitHubError() from None
    return {"id": value["id"], "login": login}


def _secret(value):
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value):
        raise GitHubError()
    return value


class GitHubLogin:
    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self._client_secret = client_secret

    def authorize_url(self, login, redirect_uri, state, challenge) -> str:
        params = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "login": validate_login(login),
            "state": state,
            "scope": "",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return "https://github.com/login/oauth/authorize?" + urlencode(params)

    def identify(self, code, redirect_uri, verifier) -> dict:
        response = _request(
            "POST", "https://github.com/login/oauth/access_token", 200, oauth=True,
            data={
                "client_id": self.client_id,
                "client_secret": self._client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        data = _json(response, dict)
        if (
            "error" in data
            or data.get("scope") != ""
            or str(data.get("token_type", "")).lower() != "bearer"
        ):
            raise GitHubError()
        token = _secret(data.get("access_token"))
        profile = _request("GET", API + "/user", 200, token=token)
        if profile.headers.get("X-OAuth-Scopes", "").strip():
            raise GitHubError()
        return _identity(_json(profile, dict))


def _allowed_permissions(permissions, members="write"):
    return permissions in ({"members": members}, {"members": members, "metadata": "read"})


def _invitation(value):
    if not isinstance(value, dict) or not _valid_id(value.get("id")):
        raise GitHubError()
    if "login" not in value or value.get("role") not in (
        "direct_member", "admin", "billing_manager", "hiring_manager",
    ):
        raise GitHubError()
    login = value["login"]
    if login is not None:
        try:
            login = validate_login(login)
        except ValueError:
            raise GitHubError() from None
    return {"id": value["id"], "login": login, "role": value["role"]}


class GitHubOrg:
    def __init__(self, app_id: int, installation_id: int, organization_id: int, private_key: bytes):
        self.app_id = _require_id(app_id)
        self.installation_id = _require_id(installation_id)
        self.organization_id = _require_id(organization_id)
        try:
            self._key = RSAKey.import_key(private_key)
            if not self._key.is_private:
                raise ValueError()
        except (ValueError, TypeError):
            raise GitHubError() from None
        self._token_lock = threading.Lock()
        self._token = None
        self._expires = 0.0

    def _check_org(self, value):
        identity = _identity(value)
        if identity["id"] != self.organization_id or identity["login"].lower() != ORG:
            raise GitHubError()

    def _installation_token(self, *, read_only=False):
        with self._token_lock:
            # Owner proofs use a separate, downscoped token. Never give the
            # proof a cached write token or use its read token for a mutation.
            permission = "read" if read_only else "write"
            if not read_only and self._token and self._expires > time.time() + 60:
                return self._token
            now = int(time.time())
            assertion = jwt.encode(
                {"alg": "RS256"},
                {"iat": now - 60, "exp": now + 540, "iss": str(self.app_id)},
                self._key,
            )
            path = f"/app/installations/{self.installation_id}"
            installation = _json(_request("GET", API + path, 200, token=assertion), dict)
            if (
                not _valid_id(installation.get("id"))
                or installation["id"] != self.installation_id
                or not _valid_id(installation.get("app_id"))
                or installation["app_id"] != self.app_id
                or not _valid_id(installation.get("target_id"))
                or installation["target_id"] != self.organization_id
                or installation.get("target_type") != "Organization"
                or "suspended_at" not in installation
                or installation["suspended_at"] is not None
                or not _allowed_permissions(installation.get("permissions"))
            ):
                raise GitHubError()
            self._check_org(installation.get("account"))
            data = _json(_request(
                "POST", API + path + "/access_tokens", 201, token=assertion,
                json={"permissions": {"members": permission}},
            ), dict)
            if not _allowed_permissions(data.get("permissions"), permission):
                raise GitHubError()
            try:
                expires = datetime.fromisoformat(data["expires_at"])
                if expires.tzinfo is None or expires.timestamp() <= time.time() + 60:
                    raise ValueError()
                # The documented token lifetime is one hour.
                if expires.timestamp() > time.time() + 3660:
                    raise ValueError()
            except (KeyError, ValueError, TypeError, OverflowError, OSError):
                raise GitHubError() from None
            token = _secret(data.get("token"))
            if read_only:
                return token
            self._token = token
            self._expires = expires.timestamp()
            return self._token

    def _api(self, method, path, expected=200, *, token=None, **kwargs):
        if token is None:
            token = self._installation_token()
        try:
            return _request(method, API + path, expected, token=token, **kwargs)
        except GitHubError as exc:
            if exc.status == 401:
                # Let the next operation refresh the token. Never replay a write.
                with self._token_lock:
                    if self._token == token:
                        self._token = None
            raise

    def user(self, account_id: int) -> dict:
        identity = _identity(_json(self._api("GET", f"/user/{_require_id(account_id)}"), dict))
        if identity["id"] != account_id:
            raise GitHubError()
        return identity

    def membership(self, login: str, *, read_only=False) -> dict | None:
        login = validate_login(login)
        token = self._installation_token(read_only=read_only)
        try:
            response = self._api("GET", f"{ORG_PATH}/memberships/{login}", token=token)
        except GitHubError as exc:
            # An owner proof needs a positive match. Never look at anyone
            # else's invitations or infer absence from a masked 404 for it.
            if exc.status != 404 or read_only:
                raise
            # GitHub masks permission failures as 404. Verify both organization
            # identity and working nonpublic Members access before accepting it.
            self._check_org(_json(self._api("GET", ORG_PATH, token=token), dict))
            page = _json(self._api(
                "GET", f"{ORG_PATH}/invitations", params={"per_page": 1}, token=token,
            ), list)
            for value in page:
                _invitation(value)
            return None
        data = _json(response, dict)
        self._check_org(data.get("organization"))
        identity = _identity(data.get("user"))
        if (
            identity["login"].lower() != login.lower()
            or data.get("state") not in ("active", "pending")
            or data.get("role") not in ("member", "admin")
            or type(data.get("direct_membership")) is not bool
        ):
            raise GitHubError()
        indirect = data.get("enterprise_teams_providing_indirect_membership", [])
        if not isinstance(indirect, list) or any(not isinstance(team, str) for team in indirect):
            raise GitHubError()
        return {
            "state": data["state"], "role": data["role"], "user": identity,
            "direct_membership": data["direct_membership"],
            "enterprise_teams_providing_indirect_membership": indirect,
        }

    def members(self, role="all", *, read_only=False) -> list[dict]:
        """Read organization membership, including nonpublic members."""
        if role not in ("all", "admin"):
            raise ValueError("Invalid GitHub membership role filter.")
        members = []
        ids = set()
        token = self._installation_token(read_only=True) if read_only else None
        for page in range(1, 1001):
            response = self._api(
                "GET", f"{ORG_PATH}/members", token=token,
                params={"role": role, "page": page, "per_page": 100},
            )
            for raw in _json(response, list):
                member = _identity(raw)
                if member["id"] in ids:
                    raise GitHubError()
                ids.add(member["id"])
                members.append(member)
            if "next" not in response.links:
                return members
        raise GitHubError()

    def invitations(self) -> list[dict]:
        invitations = []
        ids = set()
        for page in range(1, 1001):
            response = self._api("GET", f"{ORG_PATH}/invitations", params={"page": page, "per_page": 100})
            for raw in _json(response, list):
                invitation = _invitation(raw)
                if invitation["id"] in ids:
                    raise GitHubError()
                ids.add(invitation["id"])
                invitations.append(invitation)
            # Construct the next URL ourselves. No external pagination targets.
            if "next" not in response.links:
                return invitations
        raise GitHubError()

    def invite(self, account_id: int) -> int:
        data = _json(self._api(
            "POST", f"{ORG_PATH}/invitations", 201,
            json={"invitee_id": _require_id(account_id), "role": "direct_member"},
        ), dict)
        invitation = _invitation(data)
        if invitation["role"] != "direct_member" or invitation["login"] is None:
            raise GitHubError()
        return invitation["id"]

    def cancel(self, invitation_id: int) -> None:
        self._api("DELETE", f"{ORG_PATH}/invitations/{_require_id(invitation_id)}", 204)

    def remove(self, login: str) -> None:
        self._api("DELETE", f"{ORG_PATH}/memberships/{validate_login(login)}", 204)
