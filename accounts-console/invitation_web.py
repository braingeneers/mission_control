from datetime import timedelta
import hmac
import os
from pathlib import Path
import re
import secrets
from uuid import UUID

from authlib.integrations.base_client import OAuthError
from authlib.integrations.flask_client import OAuth
from email_validator import EmailNotValidError, validate_email
from flask import Blueprint, abort, g, redirect, render_template, request, session, url_for
from joserfc.errors import JoseError
import requests

from invitations import Invitations, InvitationUnavailable, token_digest
from keycloak import KeycloakError
from membership import LEVELS


TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")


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


def add_invitation_routes(app, audit, keycloak, lab, origin, require_manager, login=None, sender=None):
    secret_file = os.environ.get("ACCOUNTS_INVITATION_CLIENT_ENV_FILE")
    if login is None and secret_file is None:
        return None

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
    mailbox_proof_enabled = os.environ.get("ACCOUNTS_INVITATION_MAILBOX_PROOF") == "true"
    bp = Blueprint("invitation", __name__)
    callback_url = origin + "/invite/callback"

    def notice(title, detail, status):
        return render_template("error.html", title=title, detail=detail), status

    @bp.get("/invitations")
    def pending():
        if not g.approver:
            abort(403)
        return redirect(url_for("directory", tab="invitations"), code=303)

    @bp.post("/invitations/<digest>/revoke")
    def revoke(digest):
        if not g.approver or request.headers.get("Origin") != origin:
            abort(403)
        if not invites.revoke(digest, authorize=require_manager):
            return notice("Invitation unavailable", "The invitation is already used, expired, or revoked.", 410)
        return redirect(url_for("directory", tab="invitations"), code=303)

    @bp.post("/invitations")
    def send():
        if not g.approver or request.headers.get("Origin") != origin:
            abort(403)
        level = request.form.get("level", "full")
        if level not in LEVELS:
            abort(400)
        try:
            email = normalize_email(request.form.get("email", ""))
        except EmailNotValidError:
            return notice("Check the email address", "Enter the full email address for the invitation.", 400)
        try:
            token = invites.create(email, g.actor, mailbox_proof=mailbox_proof_enabled,
                                   level=level, github=g.github_enabled, authorize=require_manager)
        except InvitationUnavailable:
            return notice("Invitation unavailable", "An invitation for this address is already active.", 409)
        digest = token_digest(token)
        try:
            if mailbox_proof_enabled:
                link = url_for("invitation.accept", _anchor=token)
            else:
                link = url_for("invitation.accept", token=token)
            sender(email, origin + link)
        except NotificationDeliveryError as error:
            invites.mark_delivery(digest, queued=False, uncertain=error.uncertain)
            if error.uncertain:
                return notice("Email delivery is unconfirmed", "The email may still arrive. Check with the recipient.", 503)
            return notice("The invitation email was rejected", "Try sending the invitation again later.", 503)
        invites.mark_delivery(digest, queued=True)
        return redirect(url_for("directory", tab="invitations", invited=1), code=303)

    @bp.route("/invite/accept", methods=("GET", "POST"))
    def accept():
        if request.method == "POST":
            if request.headers.get("Origin") != origin:
                abort(403)
            token = request.form.get("token", "")
        else:
            token = request.args.get("token")
            if token is None:
                g.invitation_script_nonce = secrets.token_urlsafe(18)
                return render_template("invitation_landing.html", nonce=g.invitation_script_nonce)

        digest = token_digest(token) if TOKEN_PATTERN.fullmatch(token) else None
        invitation = invites.lookup(digest) if digest else None
        if invitation is None or bool(invitation["mailbox_proof"]) != (request.method == "POST"):
            return notice("Invitation unavailable", "Ask a lab approver for a new invitation.", 410)
        session.clear()
        session["invitation"] = digest
        options = {"kc_idp_hint": "cilogon", "prompt": "login"}
        if not mailbox_proof_enabled or not invitation["mailbox_proof"]:
            options["kc_action"] = "VERIFY_EMAIL"
        try:
            authorization = login.authorize_redirect(callback_url, **options)
            if request.method == "POST":
                return {"location": authorization.location}
            return authorization
        except (OAuthError, requests.RequestException):
            session.clear()
            return notice("Sign-in is temporarily unavailable", "Open the invitation again in a few minutes.", 503)

    @bp.get("/invite/callback")
    def callback():
        digest = session.pop("invitation", None)
        invitation = invites.lookup(digest) if digest else None
        if invitation is None:
            return notice("Invitation unavailable", "Open the original invitation email to try again.", 410)
        mailbox_proof = mailbox_proof_enabled and invitation["mailbox_proof"]
        try:
            identity = login.authorize_access_token().get("userinfo") or {}
            if identity.get("iss") != keycloak.issuer:
                raise ValueError("Unexpected issuer")
            subject, email = identity["sub"], identity["email"]
            if not isinstance(subject, str) or not isinstance(email, str):
                raise ValueError("Unexpected identity claims")
            subject_id = str(UUID(subject))
            signed_email = normalize_email(email)
            session_id = identity.get("sid")
            if mailbox_proof and (not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id)):
                raise ValueError("Invalid login session identifier")
        except (OAuthError, JoseError, requests.RequestException, ValueError, TypeError, KeyError):
            return notice("Sign-in could not be verified", "Open the original invitation email to try again.", 403)
        finally:
            session.clear()

        if not mailbox_proof and identity.get("email_verified") is not True:
            return notice("Verify your email", "Open the invitation again and verify your email in Keycloak.", 403)
        user = keycloak.user(subject_id)

        def matches_signed_address(account):
            try:
                return (account and account.get("enabled") is True
                        and normalize_email(account.get("email") or "") == signed_email)
            except ValueError:
                return False

        if (not matches_signed_address(user) or not keycloak.is_linked(subject_id)
                or (not mailbox_proof and user.get("emailVerified") is not True)):
            return notice("Sign-in could not be verified", "Use the CILogon account with the invited email address.", 403)

        def grant():
            if mailbox_proof:
                try:
                    keycloak.verify_invited_email(subject_id, user["email"], session_id)
                except KeycloakError as error:
                    if error.status == 409:
                        raise InvitationUnavailable() from error
                    raise
                current = keycloak.user(subject_id)
                if not matches_signed_address(current) or current.get("emailVerified") is not True:
                    raise InvitationUnavailable()
            if lab in keycloak.user_groups(subject_id):
                return False
            keycloak.set_membership(subject_id, lab, True)
            return True

        try:
            invites.redeem(digest, dict(user, email=signed_email), grant,
                           new_member=lambda: lab not in keycloak.user_groups(subject_id))
        except InvitationUnavailable:
            return notice("Invitation unavailable", "Use the CILogon account with the invited email address or ask for a new invitation.", 403)
        if mailbox_proof:
            return redirect(origin + "/oauth2/start?rd=%2F", code=303)
        return redirect(origin + "/", code=303)

    app.register_blueprint(bp)
    return invites
