"""Production audit 5 (v1.23) regression tests: pagination allowlist,
refresh-with-API-key rejection, config validation as ValueError."""
import os
import tempfile
import unittest

from api.pagination import validate_paginate
from common.config import load_config, validate
from common.errors import RagosError
from security.auth import AuthContext, AuthService, AuthError
from storage.store import Store


def fresh_store():
    return Store(os.path.join(tempfile.mkdtemp(), "t.db"))


class PaginateValidationTests(unittest.TestCase):
    def test_allowed_tables_and_orders(self):
        for t in ("jobs", "sessions", "workflow_runs", "feedback", "reviews", "audit"):
            validate_paginate(t, "created_at DESC")
            validate_paginate(t, "id ASC")

    def test_unknown_table_rejected(self):
        for bad in ("users", "documents", "jobs; DROP TABLE jobs--", "jobs WHERE 1=1"):
            with self.assertRaises(RagosError) as cm:
                validate_paginate(bad, "created_at DESC")
            self.assertEqual(cm.exception.status, 400)

    def test_bad_order_rejected(self):
        for bad in ("created_at DESC, (SELECT 1)", "created_at; DROP TABLE jobs",
                    "created_at", "id DESC LIMIT 1", "", None):
            with self.assertRaises(RagosError) as cm:
                validate_paginate("jobs", bad)
            self.assertEqual(cm.exception.status, 400)


class RefreshApiKeyTests(unittest.TestCase):
    def setUp(self):
        self.store = fresh_store()
        self.auth = AuthService(self.store)
        self.auth.register("admin1", "Password123", "t1", "admin", by_admin=True)

    def test_refresh_rejects_api_key(self):
        from administration.enterprise import create_api_key
        row = self.store.query_one("SELECT id FROM users WHERE username=?", ("admin1",))
        ctx = AuthContext(row["id"], "admin1", "admin", "t1")
        _, raw = create_api_key(self.store, ctx, "ci", ["query", "read"])
        # The key itself must authenticate, or the test proves nothing.
        self.assertEqual(self.auth.authenticate("Bearer " + raw).username, "admin1")
        with self.assertRaises(AuthError) as cm:
            self.auth.refresh("Bearer " + raw)
        self.assertIn("session token", str(cm.exception))

    def test_refresh_rotates_session_token(self):
        tok, _ = self.auth.login("admin1", "Password123")
        tok2, _ = self.auth.refresh("Bearer " + tok)
        self.assertNotEqual(tok, tok2)
        with self.assertRaises(AuthError):
            self.auth.authenticate("Bearer " + tok)  # old token consumed
        ctx = self.auth.authenticate("Bearer " + tok2)
        self.assertEqual(ctx.username, "admin1")


class ConfigValidationTests(unittest.TestCase):
    def test_bad_config_raises_value_error_not_assert(self):
        # Audit 5: config validation must fail fast even under
        # `python -O`, where assert statements are stripped.
        cfg = load_config()
        cfg["retrieval"]["top_k"] = 999
        with self.assertRaises(ValueError):
            validate(cfg)
        cfg = load_config()
        cfg["embedding"]["dim"] = 100
        with self.assertRaises(ValueError):
            validate(cfg)


if __name__ == "__main__":
    unittest.main()
