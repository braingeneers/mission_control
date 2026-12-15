import json
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class KeycloakError(Exception):
    def __init__(self, status=None):
        self.status = status
        super().__init__(f"Keycloak HTTP {status}" if status else "Keycloak unavailable")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Keycloak:
    page_size = 100

    def __init__(self, issuer, client_id, secret_path):
        url = urlsplit(issuer.rstrip("/"))
        if (
            url.scheme != "https" or not url.netloc or url.username or url.password
            or url.path != "/realms/braingeneers-web" or url.query or url.fragment
        ):
            raise ValueError("Expected the HTTPS braingeneers-web issuer")
        self.issuer = url.geturl()
        self.admin_url = f"{url.scheme}://{url.netloc}/admin{url.path}"
        self.client_id = client_id
        self.client_secret = Path(secret_path).read_text(encoding="utf-8").strip()
        if not self.client_secret:
            raise ValueError("Keycloak Admin API client secret is empty")
        self.opener = build_opener(NoRedirect())
        self.token_lock = Lock()
        self.token = ""
        self.token_deadline = 0

    def request(self, url, *, method="GET", token=None, form=None, payload=None):
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urlencode(form).encode()
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        try:
            with self.opener.open(Request(url, data, headers, method=method), timeout=8) as response:
                return None if response.status == 204 else json.load(response)
        except HTTPError as error:
            error.close()
            raise KeycloakError(error.code) from None
        except (OSError, ValueError):
            raise KeycloakError() from None

    def access_token(self, rejected=None):
        with self.token_lock:
            if self.token != rejected and monotonic() < self.token_deadline:
                return self.token
            start = monotonic()
            credentials = self.request(
                self.issuer + "/protocol/openid-connect/token",
                method="POST",
                form={"grant_type": "client_credentials", "client_id": self.client_id,
                      "client_secret": self.client_secret},
            )
            if not isinstance(credentials, dict):
                raise KeycloakError()
            token = credentials.get("access_token")
            lifetime = credentials.get("expires_in")
            if not isinstance(token, str) or not token or not isinstance(lifetime, int) or lifetime <= 0:
                raise KeycloakError()
            self.token = token
            self.token_deadline = start + max(0, lifetime - 15)
            return token

    def admin(self, path, *, method="GET", payload=None):
        token = self.access_token()
        try:
            return self.request(self.admin_url + path, method=method, token=token, payload=payload)
        except KeycloakError as error:
            if error.status != 401:
                raise
        return self.request(self.admin_url + path, method=method, token=self.access_token(rejected=token), payload=payload)

    def pages(self, path, **filters):
        start = 0
        while True:
            query = urlencode(dict(filters, first=start, max=self.page_size))
            page = self.admin(f"{path}?{query}")
            if not isinstance(page, list):
                raise KeycloakError()
            yield from page
            if len(page) < self.page_size:
                return
            start += len(page)

    def user(self, user_id):
        try:
            return self.admin(f"/users/{user_id}")
        except KeycloakError as error:
            if error.status == 404:
                return None
            raise

    def users(self):
        return self.pages("/users", idpAlias="cilogon", briefRepresentation="true")

    def is_linked(self, user_id):
        links = self.admin(f"/users/{user_id}/federated-identity")
        return any(link["identityProvider"] == "cilogon" and link.get("userId") for link in links)

    def user_groups(self, user_id):
        # Keycloak filters hidden groups after pagination on the per-user endpoint.
        groups = self.admin(f"/users/{user_id}/groups?briefRepresentation=true")
        return {group["id"] for group in groups}

    def group_members(self, group_id):
        return {user["id"] for user in self.pages(f"/groups/{group_id}/members", briefRepresentation="true")}

    def set_membership(self, user_id, group_id, add):
        self.admin(f"/users/{user_id}/groups/{group_id}", method="PUT" if add else "DELETE")

    def verify_invited_email(self, user_id, email, session_id):
        self.admin("/invitation-email-proof", method="POST",
                   payload={"subject": user_id, "email": email, "session": session_id})

    def delete_pending_account(self, user_id, email):
        self.admin("/pending-account-removal", method="POST", payload={"subject": user_id, "email": email})
