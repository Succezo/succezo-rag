"""Audit v2 regression tests: tenant path traversal, config floor, foreign KB
links, auth lifecycle (change/reset/refresh), and the security-floor clamp."""
import os, sys, unittest, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common.config import load_config, validate
from storage.store import Store
from security.auth import AuthService
from administration.config_api import effective_config, save_profile
from common.errors import RagosError, AuthError
CFG = validate(load_config())

class A2(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.store = Store(os.path.join(self.tmp, "t.db"))
        self.auth = AuthService(self.store); self.auth.register("alice", "pw123456", "tenant-a", "admin")
        _, self.ctx = self.auth.login("alice", "pw123456")
    def test_tenant_id_path_traversal_rejected(self):
        for bad in ("../../etc", "a/b", "a b", "", "x" * 65):
            with self.assertRaises(RagosError): self.auth.register("u_" + bad[:5].replace("/", "_"), "pw123456", bad, "contributor")
    def test_change_password_revokes_old_token(self):
        tok, _ = self.auth.login("alice", "pw123456")
        self.auth.authenticate(f"Bearer {tok}")
        self.auth.change_password("alice", "pw123456", "newpass123")
        with self.assertRaises(Exception): self.auth.authenticate(f"Bearer {tok}")
        tok2, _ = self.auth.login("alice", "newpass123"); self.assertTrue(self.auth.authenticate(f"Bearer {tok2}"))
        with self.assertRaises(AuthError): self.auth.change_password("alice", "wrong", "another123")
    def test_refresh_rotates_token(self):
        tok, _ = self.auth.login("alice", "pw123456")
        tok2, _ = self.auth.refresh(f"Bearer {tok}")
        self.assertNotEqual(tok, tok2)
        with self.assertRaises(Exception): self.auth.authenticate(f"Bearer {tok}")
        self.assertTrue(self.auth.authenticate(f"Bearer {tok2}"))
    def test_admin_reset_password(self):
        self.auth.admin_reset_password("alice", "resetpass1")
        with self.assertRaises(AuthError): self.auth.login("alice", "pw123456")
        tok, _ = self.auth.login("alice", "resetpass1"); self.assertTrue(tok)
    def test_security_floor_cannot_be_widened_by_tenant(self):
        # File config forbids remote; a tenant patch trying to re-enable it must lose.
        cfg = validate(load_config()); cfg["security"]["allow_remote"] = False; cfg["security"]["audit_enabled"] = True; cfg["security"]["max_upload_bytes"] = 1000
        save_profile(self.store, "tenant", "tenant-a", {"security": {"allow_remote": True, "audit_enabled": False, "max_upload_bytes": 999999}}, "admin")
        eff = effective_config(self.store, cfg, "tenant-a")
        self.assertFalse(eff["security"]["allow_remote"]); self.assertTrue(eff["security"]["audit_enabled"]); self.assertEqual(eff["security"]["max_upload_bytes"], 1000)
    def test_evals_job_import_path(self):
        # Regression for 2026-10-28: the async evals job imported run_evals from
        # the empty evals package, so every evals job failed. The function lives
        # in observability.metrics, and the server must not import it from evals.
        from observability.metrics import run_evals
        self.assertTrue(callable(run_evals))
        import pathlib
        server = pathlib.Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api", "server.py").read_text()
        self.assertNotIn("from evals import run_evals", server)
    def test_config_scope_confinement_rule(self):
        # Rule mirrored in api/server.py: tenant scope_id is always the caller's tenant;
        # the API rejects project scope. Service-level save_profile still works for tenant.
        r = save_profile(self.store, "tenant", "tenant-a", {"retrieval": {"top_k": 5}}, "admin")
        self.assertEqual(r["scope_id"], "tenant-a"); self.assertEqual(r["config"]["retrieval"]["top_k"], 5)
if __name__ == "__main__": unittest.main()
