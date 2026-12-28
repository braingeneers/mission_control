"""Read-only comparison of the organization roster and verified Accounts links."""

from github_client import GitHubError


def compare(github, db):
    """Return a review inventory joined exclusively on stable numeric account IDs."""
    members = github.members()
    member_ids = {member["id"] for member in members}
    owner_ids = {member["id"] for member in github.members(role="admin")}
    if not owner_ids <= member_ids:
        # Membership can change between requests. Do not present an inconsistent
        # listing as a complete inventory.
        raise GitHubError()

    linked = {
        row["account_id"]: dict(row)
        for row in db.execute(
            """SELECT account_id, login, subject, state, wanted, managed
               FROM github_access WHERE account_id IS NOT NULL AND state != 'owner_check'"""
        )
    }
    inventory = []
    for member in sorted(members, key=lambda item: item["id"]):
        account_id = member["id"]
        local = linked.get(account_id)
        inventory.append({
            "account_id": account_id,
            "login": member["login"],
            "role": "owner" if account_id in owner_ids else "member",
            "match": "matched" if local else "unmatched",
            "subject": local["subject"] if local else None,
            "state": local["state"] if local else None,
            "wanted": bool(local["wanted"]) if local else None,
            "managed": bool(local["managed"]) if local else None,
        })
    for account_id in sorted(linked.keys() - member_ids):
        local = linked[account_id]
        inventory.append({
            "account_id": account_id,
            "login": local["login"],
            "role": None,
            "match": "missing",
            "subject": local["subject"],
            "state": local["state"],
            "wanted": bool(local["wanted"]),
            "managed": bool(local["managed"]),
        })
    return inventory
