"""Per-person service settings. All actions validate current server-side access."""
from time import time

from flask import abort, g, make_response, redirect, render_template, request, url_for

import github_store
from github_web import add_link_routes
import membership


def add_account_routes(app, audit, keycloak, lab, approver, origin, github_login, require_manager):
    add_link_routes(app, audit, keycloak, lab, approver, origin, github_login)

    def target_access(subject):
        own = subject == g.actor["id"]
        if not (own or g.approver):
            abort(403)
        target = keycloak.user(subject)
        if target is None or not keycloak.is_linked(subject):
            abort(404)
        groups = keycloak.user_groups(subject)
        return target, groups, own

    @app.get("/users/<uuid:subject>")
    def person(subject):
        subject = str(subject)
        target, groups, own = target_access(subject)
        with audit.connection() as db:
            archived = audit.is_archived(db, subject)
            profile = membership.lookup(db, subject)
            link = github_store.get(db, subject)
            owner_eligible = own and membership.can_link_owner(
                audit, db, subject, designated=approver in groups)
            uncertain = g.approver and (subject in audit.uncertain_admissions(db)
                                        or (lab in groups and profile.level == "revoked"))
        admitted = lab in groups
        active = admitted and not archived and membership.verified(target)
        full = active and profile.level == "full"
        response = make_response(render_template(
            "person.html", target=target, admitted=admitted, self_view=own, archived=archived,
            uncertain=uncertain, lab=lab,
            level=profile.level if admitted or profile.level != "legacy" else None,
            management_note=profile.note(approver in groups) if active else "",
            can_change_level=active and not own and g.approver and profile.level != "revoked",
            github_enabled=g.github_enabled, github=github_store.describe(
                link, enabled=g.github_enabled, full=full, manager=g.approver, self_view=own,
                designated=g.designated, grants_paused=g.github_paused,
                owner_eligible=active and owner_eligible),
        ))
        # Poll only the clean detail URL for a short time. Never reload the
        # OAuth callback or keep refreshing an offline worker indefinitely.
        if (own and g.github_enabled and link and link["state"] == "owner_check"
                and link["due"] is not None and time() - link["due"] < 20):
            response.headers["Refresh"] = "3"
        return response

    def check_edit(subject):
        if not g.approver or g.actor["id"] == subject or request.headers.get("Origin") != origin:
            abort(403)
        target, groups, _ = target_access(subject)
        return target, lab in groups and membership.verified(target)

    @app.post("/users/<uuid:subject>/level")
    def change_level(subject):
        subject = str(subject)
        target, active = check_edit(subject)
        level = request.form.get("level")
        if level not in membership.LEVELS:
            abort(400)
        with audit.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            require_manager(db)
            previous = membership.lookup(db, subject).level
            if (not active or audit.is_archived(db, subject) or audit.has_pending_removal(db, subject)
                    or previous == "revoked" or request.form.get("previous") != previous
                    or not membership.admitted(keycloak, keycloak.user(subject), subject, lab)):
                abort(409)
            if level != previous:
                if level == "full" and github_store.unresolved(github_store.get(db, subject)):
                    abort(409)
                membership.set_level(db, subject, level, github=g.github_enabled and not github_store.paused(db))
                if level == "guest":
                    membership.invalidate_invitations(db, target)
                audit._record(db, g.actor, target, "Lab access", f"set level to {level}", "Applied")
        return redirect(url_for("person", subject=subject), code=303)

    @app.post("/users/<uuid:subject>/github")
    def github_change(subject):
        subject = str(subject)
        target, active = check_edit(subject)
        action = request.form.get("action")
        with audit.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            designated = require_manager(db)
            if audit.is_archived(db, subject) or audit.has_pending_removal(db, subject):
                abort(409)
            full = (active and membership.lookup(db, subject).level == "full"
                    and membership.admitted(keycloak, keycloak.user(subject), subject, lab))
            row = github_store.get(db, subject)
            enabled = g.github_enabled and not github_store.paused(db)
            available = github_store.describe(row, enabled=enabled, full=full, manager=True, self_view=False,
                                              designated=designated)
            if (request.form.get("revision") != str(available["revision"])
                    or action not in dict(available["actions"])):
                abort(409)
            if action in ("grant", "remove"):
                github_store.request(db, subject, action == "grant")
                if action == "remove":
                    membership.invalidate_invitations(db, target, github_only=True)
            elif action == "check":
                # Scheduling an observation does not change approval or
                # invalidate evidence of a write already in flight.
                db.execute("UPDATE github_access SET due=? WHERE subject=?", (int(time()), subject))
            else:
                state = {"retry": "check", "adopt": "adopting"}[action]
                db.execute("""
                    UPDATE github_access SET state=?, due=?, revision=revision+1
                    WHERE subject=?
                """, (state, int(time()), subject))
            audit._record(db, g.actor, target, "GitHub", f"request {action}", "Queued")
        return redirect(url_for("person", subject=subject), code=303)
