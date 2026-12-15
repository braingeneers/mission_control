from datetime import datetime, timedelta, timezone
import hmac
import os
from pathlib import Path
from uuid import UUID

from authlib.integrations.base_client import OAuthError
from authlib.integrations.flask_client import OAuth
from email_validator import EmailNotValidError, validate_email
from flask import Blueprint, abort, g, redirect, render_template, request, session, url_for
from joserfc.errors import JoseError
import requests

from invitations import Invitations, InvitationUnavailable, token_digest


def normalize_email(value):
    return validate_email(value.strip(), check_deliverability=False).normalized.lower()


def browser_secret(path):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    [secret] = [line.partition("=")[2] for line in lines if line.startswith("OAUTH2_PROXY_CLIENT_SECRET=")]
    if not secret:
        raise ValueError("Web OAuth client secret is empty")
    return secret


class NotificationDeliveryError(Exception):
    def __init__(self, *, uncertain):
        self.uncertain = uncertain


def send_email(url, email, link):
    fields = {
        "to": email,
        "subject": "Your Braingeneers access invitation",
        "text": (
            "You have been approved for Braingeneers lab access.\n\n"
            "Open the link and sign in with CILogon to accept the invitation. "
            "Use this email address if Keycloak asks you to complete your profile.\n\n"
            f"{link}\n\n"
            "This link expires after seven days and can be used once.\n"
        ),
    }
    try:
        with requests.post(url, files={name: (None, value) for name, value in fields.items()},
                           allow_redirects=False, timeout=(3, 8)) as reply:
            if reply.status_code != 202:
                raise NotificationDeliveryError(uncertain=reply.status_code >= 500)
    except requests.RequestException:
        raise NotificationDeliveryError(uncertain=True) from None


def add_invitation_routes(app, audit, keycloak, lab, origin, login=None, sender=None):
    secret_file = os.environ.get("ACCOUNTS_INVITATION_CLIENT_ENV_FILE")
    if login is None and secret_file is None:
        return False

    secret = browser_secret(secret_file) if login is None else "test-only-invitation-session"
    app.config.update(
        SECRET_KEY=hmac.digest(secret.encode(), b"accounts-invitation-session-v1", "sha256"),
        SESSION_COOKIE_NAME="__Host-accounts-invitation",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_PATH="/",
        PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
    )
    client_id = "mission-control-web"
    if login is None:
        oauth = OAuth(app)
        login = oauth.register(
            "keycloak_invitation",
            client_id=client_id,
            client_secret=secret,
            server_metadata_url=keycloak.issuer + "/.well-known/openid-configuration",
            client_kwargs={"scope": "openid email", "code_challenge_method": "S256", "default_timeout": 8},
        )
    if sender is None:
        notify_url = os.environ["ACCOUNTS_NOTIFICATION_EMAIL_URL"]

        def sender(email, link):
            send_email(notify_url, email, link)

    invites = Invitations(audit)
    bp = Blueprint("invitation", __name__)
    callback_url = origin + "/invite/callback"

    def notice(title, detail, status):
        return render_template("error.html", title=title, detail=detail), status

    @bp.get("/invitations")
    def pending():
        if not g.approver:
            abort(403)
        rows = [
            dict(item, expires=datetime.fromtimestamp(item["expires_at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
            for item in invites.pending()
        ]
        return render_template("invitations.html", invitations=rows)

    @bp.post("/invitations/<digest>/revoke")
    def revoke(digest):
        if not g.approver or request.headers.get("Origin") != origin:
            abort(403)
        if not invites.revoke(digest):
            return notice("Invitation unavailable", "The invitation is already used, expired, or revoked.", 410)
        return redirect(url_for("invitation.pending"), code=303)

    @bp.post("/invitations")
    def send():
        if not g.approver or request.headers.get("Origin") != origin:
            abort(403)
        try:
            email = normalize_email(request.form.get("email", ""))
        except EmailNotValidError:
            return notice("Check the email address", "Enter the full email address for the invitation.", 400)
        try:
            token = invites.create(email, g.actor)
        except InvitationUnavailable:
            return notice("Invitation unavailable", "An invitation for this address is already active.", 409)
        digest = token_digest(token)
        try:
            sender(email, origin + url_for("invitation.accept", token=token))
        except NotificationDeliveryError as error:
            invites.mark_delivery(digest, queued=False, uncertain=error.uncertain)
            if error.uncertain:
                return notice("Email delivery is unconfirmed", "The email may still arrive. Check with the recipient.", 503)
            return notice("The invitation email was rejected", "Try sending the invitation again later.", 503)
        invites.mark_delivery(digest, queued=True)
        return redirect(url_for("directory", invited=1), code=303)

    @bp.get("/invite/accept")
    def accept():
        token = request.args.get("token", "")
        if len(token) != 43 or not invites.lookup(token_digest(token)):
            return notice("Invitation unavailable", "Ask a lab approver for a new invitation.", 410)
        session.clear()
        session["invitation"] = token_digest(token)
        try:
            return login.authorize_redirect(
                callback_url, kc_idp_hint="cilogon", kc_action="VERIFY_EMAIL", prompt="login",
            )
        except (OAuthError, requests.RequestException):
            session.clear()
            return notice("Sign-in is temporarily unavailable", "Open the invitation again in a few minutes.", 503)

    @bp.get("/invite/callback")
    def callback():
        digest = session.pop("invitation", None)
        if not digest or not invites.lookup(digest):
            return notice("Invitation unavailable", "Open the original invitation email to try again.", 410)
        try:
            identity = login.authorize_access_token().get("userinfo", {})
            subject_id = str(UUID(identity.get("sub", "")))
            if identity.get("iss") != keycloak.issuer or identity.get("email_verified") is not True:
                raise ValueError("Unverified identity")
            signed_email = normalize_email(identity["email"])
        except (OAuthError, JoseError, requests.RequestException, ValueError, TypeError, KeyError):
            return notice("Sign-in could not be verified", "Open the invitation again and verify your email in Keycloak.", 403)
        finally:
            session.clear()
        user = keycloak.user(subject_id)
        try:
            if (not user or user.get("enabled") is not True or user.get("emailVerified") is not True
                    or normalize_email(user.get("email") or "") != signed_email or not keycloak.is_linked(subject_id)):
                raise ValueError("Unverified account")
        except ValueError:
            return notice("Sign-in could not be verified", "Use the CILogon account with the invited email address.", 403)

        def grant():
            if lab in keycloak.user_groups(subject_id):
                return False
            keycloak.set_membership(subject_id, lab, True)
            return True

        try:
            invites.redeem(digest, dict(user, email=signed_email), grant)
        except InvitationUnavailable:
            return notice("Invitation unavailable", "Use the CILogon account with the invited email address or ask for a new invitation.", 403)
        return redirect(origin + "/", code=303)

    app.register_blueprint(bp)
    return True
