import json
import os
import socket
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from flask import Flask, Response, abort, g, redirect, render_template, request, url_for

from audit import AccountArchived, AccountRemovalPending, Audit
from invitation_web import add_invitation_routes
from keycloak import Keycloak, KeycloakError


HOST = "accounts.braingeneers.gi.ucsc.edu"
PILOT_HOST = "auth-keycloak.braingeneers.gi.ucsc.edu"
ORIGIN = "https://" + HOST


def group_settings():
    settings = json.loads(Path(os.environ["ACCOUNTS_GROUPS_FILE"]).read_text(encoding="utf-8"))
    lab = str(UUID(settings["lab"]))
    approver = str(UUID(settings["approver"]))
    roles = {str(UUID(group_id)): name for group_id, name in settings.get("roles", {}).items()}
    return lab, approver, roles


def verified(user):
    return bool(user and user.get("enabled") is True and user.get("emailVerified") is True and user.get("email"))


def create_app(keycloak=None, audit=None, groups=None, invitation_login=None, send_invitation=None):
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=8192, TRUSTED_HOSTS=[HOST, PILOT_HOST, "localhost"])
    trusted_proxy = None
    if keycloak is None:
        trusted_proxy = os.environ["ACCOUNTS_TRUSTED_PROXY"]
        keycloak = Keycloak(os.environ["ACCOUNTS_KEYCLOAK_ISSUER"], os.environ["ACCOUNTS_ADMIN_CLIENT_ID"],
                            os.environ["ACCOUNTS_ADMIN_SECRET_FILE"])
    if audit is None:
        audit = Audit(os.environ.get("ACCOUNTS_AUDIT_FILE", "/state/audit.sqlite"))
    lab, approver, roles = group_settings() if groups is None else groups
    if lab == approver or {lab, approver}.intersection(roles):
        raise ValueError("Lab access, approver and assignable roles must be distinct groups")
    if any(not isinstance(name, str) or not name.strip() for name in roles.values()):
        raise ValueError("Each assignable role needs a display name")
    managed = {lab: "Lab access", **roles}
    invites = add_invitation_routes(
        app, audit, keycloak, lab, ORIGIN, invitation_login, send_invitation,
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

        g.actor = keycloak.user(actor)
        if not verified(g.actor) or not keycloak.is_linked(actor):
            abort(403)
        memberships = keycloak.user_groups(actor)
        if lab not in memberships:
            abort(403)
        with audit.connection() as connection:
            if audit.is_archived(connection, actor):
                abort(403)
        g.approver = approver in memberships

    @app.after_request
    def response_headers(response):
        response.headers["Cache-Control"] = "no-store"
        csp = "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        nonce = g.get("invitation_script_nonce")
        if nonce:
            csp += f"; script-src 'nonce-{nonce}'; connect-src 'self'"
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Native form POSTs need their Origin for the CSRF check. Invitation URLs
        # retain no-referrer because they can carry an invitation or OIDC code.
        shows_forms = (request.endpoint in {"directory", "delete_pending_account"} or nonce) and response.status_code == 200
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
                                      previously_approved=user_id in approval_history,
                                      roles=[group_id for group_id, members in role_members.items() if user_id in members]))
        users.sort(key=lambda user: (user["name"].casefold(), user["id"]))
        return render_template("directory.html", users=users, lab=lab, roles=roles, tab=tab, query=query,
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
            if audit.is_archived(connection, subject_id) != archive:
                if (audit.has_unresolved_access_change(connection, subject_id) or keycloak.user_groups(subject_id)
                        or (archive and not audit.has_admission_history(connection, subject_id))):
                    return render_template(
                        "error.html", title="This account cannot be moved",
                        detail="Clear its access and roles, and resolve any pending access changes before trying again.",
                    ), 409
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

        event_id = audit.start(g.actor, target, "Lab access", "delete pending account")
        try:
            with audit.connection() as connection:
                # Creation of an approval's audit event must happen before its write.
                # Keep the lock from the last history check through Keycloak removal.
                connection.execute("BEGIN IMMEDIATE")
                blocked = audit.has_admission_history(connection, subject_id)
                if not blocked:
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
        if (add and (not verified(target) or (group_id != lab and lab not in currently))
                or (not add and subject_id == g.actor["id"] and group_id == lab)):
            abort(409)

        try:
            event_id = audit.start(g.actor, target, managed[group_id], action)
        except AccountArchived:
            return render_template("error.html", title="Account is archived",
                                   detail="Restore the account from Deleted accounts before changing access."), 409
        except AccountRemovalPending:
            return render_template("error.html", title="Account removal is unresolved",
                                   detail="Reload the directory and review the pending account before granting access."), 409
        if add == (group_id in currently):
            audit.finish(event_id, "Already applied")
        else:
            try:
                keycloak.set_membership(subject_id, group_id, add)
            except KeycloakError as error:
                if error.status is not None and 400 <= error.status < 500:
                    audit.finish(event_id, "Rejected")
                raise
            audit.finish(event_id, "Applied")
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
    def conflict(error):
        return render_template("error.html", title="This access change is unavailable",
                               detail="Reload the directory and check the account and its current access."), 409

    return app
