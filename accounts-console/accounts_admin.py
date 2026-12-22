"""Audited, operator-only Accounts controls."""
import argparse
import re
import sqlite3
from uuid import UUID

from app import configured_audit, configured_keycloak, group_settings
from keycloak import KeycloakError
import membership


def selected_users(keycloak, identifiers):
    """Resolve exact, unambiguous emails or stable Keycloak UUIDs only."""
    users = None
    selected = set()
    for identifier in identifiers:
        try:
            subject = str(UUID(identifier))
        except ValueError:
            if "@" not in identifier:
                raise ValueError("Expected an exact email or a Keycloak user ID.") from None
            if users is None:
                users = list(keycloak.users())
            matches = [user["id"] for user in users
                       if (user.get("email") or "").lower() == identifier.lower()]
            if len(matches) != 1:
                raise ValueError("The email must match exactly one current lab member.") from None
            subject = matches[0]
        user = keycloak.user(subject)
        if (not membership.verified(user) or not keycloak.is_linked(subject)
                or ("@" in identifier and user["email"].lower() != identifier.lower())):
            raise ValueError("Expected an enabled, verified CILogon account.")
        if subject not in selected:
            yield user
            selected.add(subject)


def operator_actor(operator):
    if not re.fullmatch(r"[\w.@-]{1,128}", operator):
        raise ValueError("Use a single operator name or email.")
    return dict(id="operator/" + operator, email="")


def set_github_pause(audit, operator, pause):
    with audit.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        audit._record(db, operator_actor(operator), {"id": "braingeneers"}, "GitHub",
                      "pause grants" if pause else "resume grants", "Applied")


def change(audit, keycloak, lab, operator, identifiers, *, allow):
    actor = operator_actor(operator)
    selected = list(selected_users(keycloak, identifiers))
    with audit.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        for user in selected:
            subject = user["id"]
            profile = membership.lookup(db, subject)
            if (lab not in keycloak.user_groups(subject) or audit.is_archived(db, subject)
                    or audit.has_unresolved_access_change(db, subject)
                    or profile.level in ("guest", "revoked")):
                raise ValueError("Only current full or unclassified lab members with resolved access qualify.")
            if profile.level == "legacy":
                if not allow:
                    raise ValueError("This legacy member has no waiting-period exception.")
                # Explicit bootstrap for existing lab members, without
                # retroactively granting any external service access.
                membership.set_level(db, subject, "full")
            db.execute("UPDATE lab_membership SET early=? WHERE subject=?", (allow, subject))
            action = "waive waiting period" if allow else "restore waiting period"
            audit._record(db, actor, user, "Accounts management", action,
                          "Already applied" if profile.early == allow else "Applied")
    return len(selected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("allow-early", "clear-early", "pause-github", "resume-github"):
        command = actions.add_parser(name)
        command.add_argument("--by", required=True, help="Operator name for the Accounts audit history")
        if name.endswith("-early"):
            command.add_argument("members", nargs="+", help="Exact emails or Keycloak user IDs")
    args = parser.parse_args()
    try:
        if args.action.endswith("-github"):
            set_github_pause(configured_audit(), args.by, args.action == "pause-github")
            print(f"Applied {args.action}. Removals and previously submitted operations continue.")
            return
        count = change(configured_audit(), configured_keycloak(), group_settings()[0],
                       args.by, args.members, allow=args.action == "allow-early")
    except ValueError as exc:
        parser.error(str(exc))
    except (KeycloakError, sqlite3.Error):
        parser.error("Accounts could not verify or save the selection. Check the service before retrying.")
    print(f"Applied {args.action} to {count} member(s). No external permissions changed.")


if __name__ == "__main__":
    main()
