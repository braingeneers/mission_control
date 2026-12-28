"""Verify the signed-in person's GitHub ID for membership or an owner link."""
import base64
import hashlib
import os
from pathlib import Path
import re
import secrets
from time import time

from flask import abort, g, redirect, render_template, request, url_for

from github_client import GitHubError, GitHubLogin, validate_login
import github_store
import membership


COOKIE = "__Host-accounts-github"
CALLBACK = "/connect/github/callback"
TTL = 600


def configured_login():
    paths = [os.environ.get(name) for name in ("ACCOUNTS_GITHUB_CLIENT_ID_FILE", "ACCOUNTS_GITHUB_CLIENT_SECRET_FILE")]
    if paths == [None, None]:
        return None
    if not all(paths):
        raise ValueError("GitHub login settings are incomplete")
    # The fetcher preserves the final newline of each operator-supplied file.
    values = [Path(path).read_bytes().rstrip(b"\r\n") for path in paths]
    if not all(re.fullmatch(rb"[!-~]{1,512}", value) for value in values):
        raise ValueError("Expected a single nonempty line for each GitHub login setting")
    return GitHubLogin(*(value.decode("ascii") for value in values))


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def add_link_routes(app, audit, keycloak, lab, approver, origin, login):
    def check_eligible(db, subject, *, designated, purpose=None):
        if github_store.paused(db) or audit.is_archived(db, subject) or audit.has_pending_removal(db, subject):
            abort(403)
        row = github_store.get(db, subject)
        # Only the initial POST selects a purpose. Callbacks are bound to the
        # stored state and revision, never to a query parameter or user ID.
        if purpose == "owner" or (purpose is None and row and row["state"] == "owner_link"):
            if not membership.can_link_owner(audit, db, subject, designated=designated):
                abort(403)
            if not github_store.can_start_owner_link(row):
                abort(409)
            return row
        if membership.lookup(db, subject).level != "full":
            abort(403)
        if not row or not row["wanted"] or row["state"] != "link" or row["account_id"] is not None:
            abort(409)
        return row

    @app.post("/connect/github")
    def github_connect():
        if not login or request.headers.get("Origin") != origin:
            abort(403)
        purpose = request.form.get("purpose", "membership")
        if (purpose not in ("membership", "owner") or len(request.form.getlist("purpose")) > 1
                or len(request.form.getlist("login")) > 1):
            abort(400)
        try:
            handle = validate_login(request.form.get("login", "").strip())
        except ValueError:
            return render_template("error.html", title="Check the GitHub username",
                                   detail="Enter the username alone, without an @ sign or a profile URL."), 400
        subject = g.actor["id"]
        browser, state, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        with audit.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            github_store.expire_owner_checks(audit, db)
            row = check_eligible(db, subject, designated=g.designated, purpose=purpose)
            if purpose == "owner":
                github_store.start_owner_link(db, subject)
                row = github_store.get(db, subject)
            now = int(time())
            db.execute("DELETE FROM github_authorizations WHERE expires<=? OR subject=?", (now, subject))
            db.execute("""
                INSERT INTO github_authorizations
                    (subject, revision, state_digest, browser_digest, login, verifier, expires)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (subject, row["revision"], digest(state), digest(browser), handle, verifier, now + TTL))
        response = redirect(login.authorize_url(handle, origin + CALLBACK, state, challenge), code=303)
        response.set_cookie(COOKIE, browser, max_age=TTL, secure=True, httponly=True, samesite="Lax")
        return response

    @app.get(CALLBACK)
    def github_callback():
        subject = g.actor["id"]
        state = request.args.get("state", "")
        browser = request.cookies.get(COOKIE)
        if not login or not browser or len(request.args.getlist("state")) != 1 or not state:
            abort(403)
        # Consume the one-time binding before exchanging the code. An unrelated
        # browser or signed-in user cannot consume the legitimate callback.
        with audit.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = check_eligible(db, subject, designated=g.designated)
            flow = db.execute("""
                SELECT * FROM github_authorizations WHERE subject=? AND revision=?
                  AND state_digest=? AND browser_digest=? AND expires>?
            """, (subject, row["revision"], digest(state), digest(browser), int(time()))).fetchone()
            if not flow:
                abort(403)
            db.execute("DELETE FROM github_authorizations WHERE subject=?", (subject,))
        code = request.args.get("code", "")
        if ("error" in request.args or len(request.args.getlist("code")) != 1
                or not re.fullmatch(r"[A-Za-z0-9._~-]{1,512}", code)):
            return render_template("error.html", title="GitHub connection cancelled",
                                   detail="Return to My access to try again."), 400
        try:
            identity = login.identify(code, origin + CALLBACK, flow["verifier"])
        except GitHubError:
            return render_template("error.html", title="Could not verify GitHub",
                                   detail="Start again from My access. No invitation was requested."), 502
        if identity["login"].lower() != flow["login"].lower():
            return render_template("error.html", title="Different GitHub account",
                                   detail="Sign in with the username you entered and try again."), 409

        user = keycloak.user(subject)
        groups = keycloak.user_groups(subject) if membership.verified(user) and user.get("id") == subject else set()
        if lab not in groups or not keycloak.is_linked(subject):
            abort(403)
        with audit.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = check_eligible(db, subject, designated=approver in groups)
            if row["revision"] != flow["revision"] or flow["expires"] <= time():
                abort(409)
            github_store.expire_owner_checks(audit, db)
            existing = db.execute("SELECT state FROM github_access WHERE account_id=?", (identity["id"],)).fetchone()
            if existing and existing["state"] == "owner_check":
                return render_template("error.html", title="GitHub verification in progress",
                                       detail="Wait for the previous check to finish before trying again."), 409
            if existing:
                return render_template("error.html", title="GitHub account already linked",
                                       detail="Ask a lab administrator to review the existing link."), 409
            owner = row["state"] == "owner_link"
            db.execute("""
                UPDATE github_access SET account_id=?, login=?, state=?, revision=revision+1, due=?
                WHERE subject=?
            """, (identity["id"], identity["login"], "owner_check" if owner else "check", int(time()), subject))
            if owner:
                audit._record(db, g.actor, g.actor, "GitHub", "verify owner", "Queued")
            else:
                audit._record(db, g.actor, g.actor, "GitHub", "link account", "Applied")
        response = redirect(url_for("person", subject=subject), code=303)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="Lax")
        return response
