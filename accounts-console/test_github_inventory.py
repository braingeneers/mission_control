import sqlite3
import unittest
from unittest.mock import Mock

import github_store
from github_client import GitHubError, GitHubOrg
from github_inventory import compare


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        github_store.initialize(self.db)
        self.db.executemany(
            """INSERT INTO github_access(subject, account_id, login, wanted, managed, state)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                ("linked-member", 11, "old-login", 1, 1, "active"),
                ("linked-owner", 12, "owner", 1, 0, "protected"),
                ("linked-absent", 14, "same-login", 1, 0, "pending"),
                ("unlinked", None, None, 1, 0, "link"),
            ],
        )
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        self.github = Mock(spec=GitHubOrg)

    def test_inventory_matches_only_by_numeric_id(self):
        owner = {"id": 12, "login": "owner"}
        self.github.members.side_effect = [
            [
                {"id": 13, "login": "same-login"},
                {"id": 11, "login": "new-login"},
                owner,
            ],
            [owner],
        ]
        self.assertEqual(compare(self.github, self.db), [
            dict(account_id=11, login="new-login", role="member", match="matched",
                 subject="linked-member", state="active", wanted=True, managed=True),
            dict(account_id=12, login="owner", role="owner", match="matched",
                 subject="linked-owner", state="protected", wanted=True, managed=False),
            dict(account_id=13, login="same-login", role="member", match="unmatched",
                 subject=None, state=None, wanted=None, managed=None),
            dict(account_id=14, login="same-login", role=None, match="missing",
                 subject="linked-absent", state="pending", wanted=True, managed=False),
        ])
        self.assertEqual(self.github.members.call_count, 2)
        self.github.members.assert_called_with(role="admin")
        self.assertEqual(len(self.github.mock_calls), 2)
        self.assertEqual(github_store.get(self.db, "linked-member")["login"], "old-login")

    def test_provider_failure_does_not_return_partial_inventory(self):
        self.github.members.side_effect = [
            [{"id": 11, "login": "new-login"}],
            GitHubError(403),
        ]
        with self.assertRaises(GitHubError):
            compare(self.github, self.db)

    def test_owner_missing_from_member_list_is_inconsistent(self):
        self.github.members.side_effect = [[], [{"id": 12, "login": "owner"}]]
        with self.assertRaises(GitHubError):
            compare(self.github, self.db)


if __name__ == "__main__":
    unittest.main()
