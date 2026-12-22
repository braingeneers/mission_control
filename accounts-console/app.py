import json
import os
import socket
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from flask import Flask, Response, abort, g, redirect, render_template, request, url_for

from audit import AccountArchived, AccountRemovalPending, Audit
from account_web import add_account_routes
import github_store
from github_web import configured_login
from invitation_web import add_invitation_routes
from keycloak import Keycloak, KeycloakError
import membership as access
from membership import verified


HOST = "accounts.braingeneers.gi.ucsc.edu"
PILOT_HOST = "auth-keycloak.braingeneers.gi.ucsc.edu"
ORIGIN = "https://" + HOST


def group_settings():
    settings = json.loads(Path(os.environ["ACCOUNTS_GROUPS_FILE"]).read_text(encoding="utf-8"))
    lab = str(UUID(settings["lab"]))
    approver = str(UUID(settings["approver"]))
    roles = {str(UUID(group_id)): name for group_id, name in settings.get("roles", {}).items()}
    return lab, approver, roles


def configured_keycloak():
    return Keycloak(os.environ["ACCOUNTS_KEYCLOAK_ISSUER"], os.environ["ACCOUNTS_ADMIN_CLIENT_ID"],
                    os.environ["ACCOUNTS_ADMIN_SECRET_FILE"])


def configured_audit():
    return Audit(os.environ.get("ACCOUNTS_AUDIT_FILE", "/state/audit.sqlite"))


def share_worker_settings(directory, client, lab, approver):
    """Publish only the existing Accounts client settings to worker-only tmpfs."""
    for name, value in (
        ("client-secret", client.client_secret),
        ("groups.json", json.dumps({"lab": lab, "approver": approver})),
    ):
        with NamedTemporaryFile(mode="w", dir=directory, delete=False, encoding="utf-8") as f:
            f.write(value)
        os.replace(f.name, Path(directory) / name)


def create_app(keycloak=None, audit=None, groups=None, invitation_login=None, send_invitation=None,
               github_login=None):
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=8192, TRUSTED_HOSTS=[HOST, PILOT_HOST, "localhost"])
    trusted_proxy = None
    if keycloak is None:
        trusted_proxy = os.environ["ACCOUNTS_TRUSTED_PROXY"]
        keycloak = configured_keycloak()
        github_login = configured_login()
    if audit is None:
        audit = configured_audit()
    lab, approver, roles = group_settings() if groups is None else groups
    if lab == approver or {lab, approver}.intersection(roles):
        raise ValueError("Lab access, approver and assignable roles must be distinct groups")
    if any(not isinstance(name, str) or not name.strip() for name in roles.values()):
        raise ValueError("Each assignable role needs a display name")
    managed = {lab: "Lab access", **roles}
    app.config["GITHUB_ENABLED"] = github_login is not None
    if github_login and os.environ.get("ACCOUNTS_WORKER_SESSION_DIR"):
        share_worker_settings(os.environ["ACCOUNTS_WORKER_SESSION_DIR"], keycloak, lab, approver)

    def require_manager(db):
        """Recheck the actor under the write lock at the point of approval."""
        actor = g.actor["id"]
        user = keycloak.user(actor)
        if not verified(user) or user["id"] != actor or not keycloak.is_linked(actor):
            abort(403)
        current = keycloak.user_groups(actor)
        designated = approver in current
        if (lab not in current or audit.is_archived(db, actor)
                or not access.lookup(db, actor).can_manage(designated)):
            abort(403)
        return designated

    add_account_routes(app, audit, keycloak, lab, approver, ORIGIN, github_login, require_manager)
    invites = add_invitation_routes(
        app, audit, keycloak, lab, ORIGIN, require_manager, invitation_login, send_invitation,
    )

    @app.before_request
    def identify():
        host = request.host.split(":")[0].lower()
        if host == "localhost":
            if request.method == "GET" and request.path == "/healthz":
                return Response("ok\n", mimetype="text/plain")
            abort(404)

        if trusted_proxy:
            try:
                peers = socket.getaddrinfo(trusted_proxy, None, type=socket.SOCK_STREAM)
            except socket.gaierror:
                abort(503)
            if request.remote_addr not in {peer[4][0] for peer in peers}:
                abort(403)

        if request.endpoint in {"invitation.accept", "invitation.callback"}:
            if host != HOST:
                abort(404)
            return

        try:
            actor = str(UUID(request.headers.get("X-Forwarded-User", "")))
        except ValueError:
            abort(401)

        if host == PILOT_HOST:
            if request.method == "GET" and request.path == "/":
                return Response("Authenticated\n", mimetype="text/plain")
            abort(404)
        if host != HOST:
            abort(404)

        with audit.connection() as connection:
            version = audit.last_lab_event(connection, actor)
        g.actor = keycloak.user(actor)
        linked = verified(g.actor) and g.actor["id"] == actor and keycloak.is_linked(actor)
        memberships = keycloak.user_groups(actor) if linked else set()
        if lab not in memberships:
            # An observed loss of admission ends even an unlinked member's
            # eligibility. Never overwrite a newer local grant from a stale read.
            with audit.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if (audit.last_lab_event(connection, actor) == version
                        and access.lookup(connection, actor).level in access.LEVELS
                        and not access.admitted(keycloak, keycloak.user(actor), actor, lab)):
                    access.retire_if_active(audit, connection, g.actor or {"id": actor},
                                            {"id": "accounts-console", "email": ""})
            abort(403)
        with audit.connection() as connection:
            if audit.is_archived(connection, actor):
                abort(403)
            member = access.lookup(connection, actor)
            g.github_paused = app.config["GITHUB_ENABLED"] and github_store.paused(connection)
            g.github_enabled = app.config["GITHUB_ENABLED"] and not g.github_paused
        if member.level == "guest":
            if request.endpoint == "static":
                return
            if request.endpoint == "directory" and request.method == "GET":
                return render_template("error.html", title="Guest access",
                                       detail="Your guest access is active. You can now open the lab web service you were invited to use. The Accounts directory is available to full members.",
                                       hide_return=True), 403
            abort(403)
        if member.level == "revoked":
            abort(403)
        g.designated = approver in memberships
        g.approver = member.can_manage(g.designated)

    @app.after_request
    def response_headers(response):
        response.headers["Cache-Control"] = "no-store"
        csp = "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        if request.endpoint == "person" and app.config["GITHUB_ENABLED"]:
            # The link form posts locally and redirects to GitHub for consent.
            csp = csp.replace("form-action 'self'", "form-action 'self' https://github.com")
        nonce = g.get("invitation_script_nonce")
        if nonce:
            csp += f"; script-src 'nonce-{nonce}'; connect-src 'self'"
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Native form POSTs need their Origin for the CSRF check. Invitation URLs
        # retain no-referrer because they can carry an invitation or OIDC code.
        shows_forms = (request.endpoint in {"directory", "delete_pending_account", "person"} or nonce) and response.status_code == 200
        response.headers["Referrer-Policy"] = "strict-origin" if shows_forms else "no-referrer"
        return response

    @app.get("/")
    def directory():
        tab = request.args.get("tab", "all")
        show_invites = g.approver and invites is not None
        if tab == "invitations" and not show_invites:
            abort(403)
        if tab == "deleted" and not g.approver:
            abort(403)
        if tab not in {"all", "members", "pending", "invitations", "deleted"}:
            abort(400)

        query = request.args.get("q", "").strip()[:160]
        invite_rows = invites.pending() if show_invites else []
        invitations = []
        if tab == "invitations":
            invitations = [
                dict(item, expires=datetime.fromtimestamp(item["expires_at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
                for item in invite_rows if query.casefold() in item["email"].casefold()
            ]

        active = keycloak.group_members(lab)
        archived = audit.archived_subjects()
        approval_history = audit.admitted_subjects() if g.approver and tab != "invitations" else set()
        role_members = {group_id: keycloak.group_members(group_id) for group_id in roles} if tab != "invitations" else {}
        levels = {}
        github_status = {}
        uncertain = set()
        own_github = None
        if g.github_enabled:
            with audit.connection() as connection:
                row = github_store.get(connection, g.actor["id"])
                if row and row["wanted"]:
                    own_github = row["state"]
        if g.approver:
            with audit.connection() as connection:
                uncertain = audit.uncertain_admissions(connection)
                levels = dict(connection.execute("SELECT subject,level FROM lab_membership"))
                uncertain.update(subject for subject in active if levels.get(subject) == "revoked")
                github_status = {row["subject"]: github_store.label(row)
                                 for row in connection.execute("SELECT subject,state,failures,wanted FROM github_access")}
        users = []
        counts = {"all": 0, "members": 0, "pending": 0, "invitations": len(invite_rows), "deleted": 0}
        for user in keycloak.users():
            user_id = user["id"]
            admitted = user_id in active
            status = "members" if admitted else "pending"
            if user_id in archived:
                status = "deleted"
            counts[status] += 1
            if status != "deleted":
                counts["all"] += 1
            if tab == status or (tab == "all" and status != "deleted"):
                name = " ".join(filter(None, (user.get("firstName"), user.get("lastName"))))
                name = name or user.get("email") or user["username"]
                if query.casefold() in f'{name} {user.get("email", "")}'.casefold():
                    users.append(dict(user, name=name, admitted=admitted, verified=verified(user),
                                      level=levels.get(user_id, "legacy" if admitted else None),
                                      github_label=github_status.get(user_id),
                                      uncertain=user_id in uncertain,
                                      previously_approved=user_id in approval_history,
                                      roles=[group_id for group_id, members in role_members.items() if user_id in members]))
        users.sort(key=lambda user: (user["name"].casefold(), user["id"]))
        return render_template("directory.html", users=users, lab=lab, roles=roles, tab=tab, query=query,
                               github_enabled=g.github_enabled, own_github=own_github,
                               uncertain=len(uncertain),
                               counts=counts, changed=request.args.get("changed") == "1",
                               deleted=request.args.get("deleted") == "1",
                               archived=request.args.get("archived") == "1",
                               restored=request.args.get("restored") == "1",
                               show_invites=show_invites, invitations=invitations,
                               invited=request.args.get("invited") == "1")

    @app.get("/activity")
    def activity():
        if not g.approver:
            abort(403)
        return render_template("activity.html", events=audit.latest())

    @app.post("/users/<uuid:subject>/archive")
    def account_archive(subject):
        subject_id = str(subject)
        if not g.approver or subject_id == g.actor["id"] or request.headers.get("Origin") != ORIGIN:
            abort(403)
        action = request.form.get("action")
        if action not in {"archive", "restore"}:
            abort(400)
        target = keycloak.user(subject_id)
        if target is None or not target.get("email") or not keycloak.is_linked(subject_id):
            abort(404)
        if request.form.get("email") != target["email"]:
            abort(409)
        archive = action == "archive"
        with audit.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            require_manager(connection)
            if audit.is_archived(connection, subject_id) != archive:
                if (audit.has_unresolved_access_change(connection, subject_id) or keycloak.user_groups(subject_id)
                        or github_store.unresolved(github_store.get(connection, subject_id))
                        or (archive and not audit.has_admission_history(connection, subject_id))):
                    return render_template(
                        "error.html", title="This account cannot be moved",
                        detail="Clear its access and roles, and resolve any pending access changes before trying again.",
                    ), 409
                if archive:
                    access.withdraw(connection, target)
                audit.record_archive_change(connection, g.actor, target, archive)
        if archive:
            return redirect(url_for("directory", tab="deleted", archived=1), code=303)
        return redirect(url_for("directory", tab="pending", restored=1), code=303)

    @app.route("/users/<uuid:subject>/delete", methods=("GET", "POST"))
    def delete_pending_account(subject):
        subject_id = str(subject)
        submitting = request.method == "POST"
        if (not g.approver or subject_id == g.actor["id"]
                or (submitting and request.headers.get("Origin") != ORIGIN)):
            abort(403)
        target = keycloak.user(subject_id)
        if target is None or not target.get("email") or not keycloak.is_linked(subject_id):
            abort(404)

        def conflict():
            return render_template(
                "error.html", title="Account cannot be deleted",
                detail="The account changed, has access, or has an approval on record. Return to the directory to review it.",
            ), 409

        with audit.connection() as connection:
            if audit.has_admission_history(connection, subject_id):
                return conflict()
        if keycloak.user_groups(subject_id):
            return conflict()

        if not submitting:
            return render_template("delete_pending_account.html", account=target)
        if request.form.get("email") != target["email"]:
            return conflict()

        event_id = audit.start(g.actor, target, "Lab access", "delete pending account", authorize=require_manager)
        try:
            with audit.connection() as connection:
                # Creation of an approval's audit event must happen before its write.
                # Keep the lock from the last history check through Keycloak removal.
                connection.execute("BEGIN IMMEDIATE")
                blocked = (audit.has_admission_history(connection, subject_id)
                           or github_store.unresolved(github_store.get(connection, subject_id)))
                if not blocked:
                    access.withdraw(connection, target)
                    keycloak.delete_pending_account(subject_id, target["email"])
        except KeycloakError as error:
            if error.status is not None and 400 <= error.status < 500:
                audit.finish(event_id, "Rejected")
            if error.status == 409:
                return conflict()
            raise
        audit.finish(event_id, "Rejected" if blocked else "Applied")
        if blocked:
            return conflict()
        return redirect(url_for("directory", tab="pending", deleted=1), code=303)

    @app.post("/users/<uuid:subject>/groups/<uuid:group>")
    def membership(subject, group):
        subject_id, group_id = str(subject), str(group)
        if not g.approver or request.headers.get("Origin") != ORIGIN or group_id not in managed:
            abort(403)
        action = request.form.get("action")
        if action not in {"grant", "revoke"}:
            abort(400)
        target = keycloak.user(subject_id)
        if target is None or not keycloak.is_linked(subject_id):
            abort(404)
        currently = keycloak.user_groups(subject_id)
        add = action == "grant"
        level = request.form.get("level", "full")
        if level not in access.LEVELS:
            abort(400)
        if (add and (not verified(target) or (group_id != lab and lab not in currently))
                or (not add and subject_id == g.actor["id"] and group_id == lab)):
            abort(409)

        def authorize(connection):
            require_manager(connection)
            if add and group_id == lab and lab not in keycloak.user_groups(subject_id):
                access.prepare(connection, subject_id)

        try:
            event_id = audit.start(g.actor, target, managed[group_id], action,
                                   authorize=authorize, withdrawal=group_id == lab and not add)
        except AccountArchived:
            return render_template("error.html", title="Account is archived",
                                   detail="Restore the account from Deleted accounts before changing access."), 409
        except AccountRemovalPending:
            return render_template("error.html", title="Account removal is unresolved",
                                   detail="Reload the directory and review the pending account before granting access."), 409
        try:
            with audit.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                if audit.superseded(connection, subject_id, managed[group_id], event_id):
                    audit.complete(connection, event_id, "Rejected")
                    return conflict()
                current = keycloak.user_groups(subject_id)
                if add:
                    current_user = keycloak.user(subject_id)
                    if (not verified(current_user) or current_user["email"] != target["email"]
                            or not keycloak.is_linked(subject_id)
                            or (group_id != lab and lab not in current)):
                        audit.complete(connection, event_id, "Rejected")
                        return conflict()
                    if group_id == lab and (lab not in current or access.lookup(connection, subject_id).level == "revoked"):
                        if github_store.unresolved(github_store.get(connection, subject_id)):
                            audit.complete(connection, event_id, "Rejected")
                            return render_template("error.html", title="GitHub removal pending",
                                                   detail="Resolve the earlier GitHub removal before granting lab access again."), 409
                if add == (group_id in current):
                    outcome = "Already applied"
                else:
                    keycloak.set_membership(subject_id, group_id, add)
                    outcome = "Applied"
                if group_id == lab and add and (
                    outcome == "Applied" or access.lookup(connection, subject_id).level == "revoked"
                ):
                    access.set_level(connection, subject_id, level,
                                     github=g.github_enabled and not github_store.paused(connection))
                audit.complete(connection, event_id, outcome)
                if group_id == lab:
                    audit.resolve_prior_lab_changes(connection, subject_id, event_id)
        except KeycloakError as error:
            if error.status is not None and 400 <= error.status < 500:
                audit.finish(event_id, "Rejected")
            raise
        return redirect(url_for("directory", changed=1), code=303)

    @app.errorhandler(KeycloakError)
    @app.errorhandler(sqlite3.Error)
    def unavailable(error):
        app.logger.warning("Accounts request failed: %s", type(error).__name__)
        return render_template("error.html", title="Accounts is temporarily unavailable",
                               detail="Reload the directory to confirm the current access before retrying a change."), 503

    @app.errorhandler(403)
    def forbidden(error):
        return render_template("error.html", title="Access denied",
                               detail="This action requires current lab access and the appropriate role."), 403

    @app.errorhandler(409)
    def conflict(error=None):
        return render_template("error.html", title="This access change is unavailable",
                               detail="Reload the directory and check the account and its current access."), 409

    return app
