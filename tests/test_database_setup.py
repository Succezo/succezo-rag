"""Database setup regressions: deploy-time wizard helpers, the Admin
database status/save contract, and the gaps fixed alongside them.

Pins, for the database feature (2026-10-30):
* DSN built from fields URL-encodes special characters in the secret,
  so a password can never corrupt the DSN.
* Status responses never contain a secret or a full DSN.
* A config DSN wins over RAGOS_PG_DSN, and the status view says which
  source won (the old docs claimed env wins — wrong, fixed).
* validate_database_fields: bad backend / bad host / bad port rejected;
  omitted secret reuses the stored one only when the caller supplies
  it via _stored_secret; a raw DSN is still accepted for back-compat.
* test_backend against a stub psycopg: connection test reports the
  pgvector extension flag; a failing connect raises, never ok.
* Wizard (non-interactive): writes the chosen backend into the target
  config file and preserves unrelated sections already in the file.
"""
import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common.config import load_config, validate
from storage.database import (build_pg_dsn, parse_pg_dsn, redact_dsn,
    database_status, effective_pg_dsn, validate_database_fields,
    test_backend as check_backend)


class DsnTests(unittest.TestCase):
    def test_build_encodes_secret_special_chars(self):
        dsn = build_pg_dsn("db.internal", 5432, "ragos", "app_user", "p@ss:w/rd?x")
        self.assertTrue(dsn.startswith("postgresql://app_user:"))
        self.assertNotIn("p@ss:w/rd", dsn)
        parts = parse_pg_dsn(dsn)
        self.assertEqual(parts["secret"], "p@ss:w/rd?x")
        self.assertEqual((parts["host"], parts["port"], parts["database"], parts["user"]),
                         ("db.internal", 5432, "ragos", "app_user"))

    def test_build_rejects_bad_fields(self):
        for kw in ({"host": "http://x"}, {"host": "a/b"}, {"port": 0},
                   {"port": 70000}, {"port": "nope"}, {"database": "a/b"},
                   {"database": ""}, {"user": ""}):
            base = {"host": "h", "port": 5432, "database": "db", "user": "u", "secret": "s"}
            base.update(kw)
            with self.assertRaises(ValueError):
                build_pg_dsn(base["host"], base["port"], base["database"], base["user"], base["secret"])

    def test_parse_rejects_malformed(self):
        for bad in ("", "not-a-dsn", "postgresql://host-only", "mysql://u@h/db"):
            with self.assertRaises(ValueError):
                parse_pg_dsn(bad)

    def test_redact_masks_secret(self):
        dsn = build_pg_dsn("h", 5432, "db", "u", "topsecret")
        red = redact_dsn(dsn)
        self.assertNotIn("topsecret", red)
        self.assertIn("***@", red)
        self.assertIn("db", red)


class StatusTests(unittest.TestCase):
    def _cfg(self, store="pgvector", dsn=""):
        cfg = validate(load_config())
        cfg["storage"]["vector_store"] = store
        cfg["storage"]["pg_dsn"] = dsn
        return cfg

    def test_status_never_leaks_secret_or_full_dsn(self):
        dsn = build_pg_dsn("h", 5432, "db", "u", "topsecret")
        st = database_status(self._cfg("pgvector", dsn))
        blob = json.dumps(st)
        self.assertNotIn("topsecret", blob)
        self.assertNotIn(dsn, blob)
        self.assertEqual((st["host"], st["port"], st["database"], st["user"]), ("h", 5432, "db", "u"))
        self.assertTrue(st["secret_set"] and st["dsn_set"])
        self.assertEqual(st["dsn_source"], "config")

    def test_config_dsn_wins_over_env_and_source_reported(self):
        cfg_dsn = build_pg_dsn("cfghost", 5432, "db", "u", "cfgsecret")
        os.environ["RAGOS_PG_DSN"] = build_pg_dsn("envhost", 5432, "db", "u", "envsecret")
        try:
            dsn, src = effective_pg_dsn(self._cfg("pgvector", cfg_dsn))
            self.assertEqual(src, "config")
            self.assertIn("cfghost", dsn)
            st = database_status(self._cfg("pgvector", ""))
            self.assertEqual(st["dsn_source"], "env")
            self.assertEqual(st["host"], "envhost")
            self.assertTrue(st["env_dsn_set"])
        finally:
            del os.environ["RAGOS_PG_DSN"]

    def test_sqlite_status_is_clean(self):
        st = database_status(self._cfg("sqlite", ""))
        self.assertEqual(st["backend"], "sqlite")
        self.assertFalse(st["configured"] or st["dsn_set"] or st["secret_set"])


class ValidateFieldsTests(unittest.TestCase):
    def test_bad_backend_and_qdrant_url_rejected(self):
        with self.assertRaises(ValueError):
            validate_database_fields({"backend": "oracle"})
        with self.assertRaises(ValueError):
            validate_database_fields({"backend": "qdrant", "qdrant_url": "127.0.0.1:6333"})

    def test_structured_pg_fields_build_dsn(self):
        patch = validate_database_fields({"backend": "pgvector", "host": "h", "port": 5433,
                                          "database": "db", "user": "u", "password": "s"})
        self.assertEqual(patch["vector_store"], "pgvector")
        self.assertEqual(parse_pg_dsn(patch["pg_dsn"])["port"], 5433)

    def test_omitted_secret_reuses_stored_only_via_caller(self):
        # The server fills _stored_secret from the stored config DSN;
        # the helper itself never reads the live config, so an omitted
        # secret without a supplied stored one builds an empty-secret DSN
        # (trust auth) rather than silently reusing something unseen.
        patch = validate_database_fields({"backend": "pgvector", "host": "h",
                                          "database": "db", "user": "u",
                                          "_stored_secret": "kept"})
        self.assertEqual(parse_pg_dsn(patch["pg_dsn"])["secret"], "kept")

    def test_raw_dsn_back_compat(self):
        patch = validate_database_fields({"backend": "pgvector",
                                          "dsn": "postgresql://u:p@h:5432/db"})
        self.assertEqual(patch["pg_dsn"], "postgresql://u:p@h:5432/db")


class ConnectionTestTests(unittest.TestCase):
    def _stub(self, fail=False, extension=True):
        import types
        class FakeCur:
            def __init__(self):
                self._ext = extension
            def execute(self, sql, params=None):
                if "pg_extension" in sql:
                    self._row = (1,) if self._ext else (0,)
                else:
                    self._row = (1,)
            def fetchone(self): return self._row
            def __enter__(self): return self
            def __exit__(self, *a): pass
        class FakeConn:
            def cursor(self): return FakeCur()
            def commit(self): pass
            def close(self): pass
            def __enter__(self): return self
            def __exit__(self, *a): pass
        stub = types.ModuleType("psycopg")
        if fail:
            stub.connect = lambda *a, **k: (_ for _ in ()).throw(ConnectionRefusedError("refused"))
        else:
            stub.connect = lambda *a, **k: FakeConn()
        return stub

    def test_pg_test_reports_extension_flag(self):
        sys.modules["psycopg"] = self._stub(extension=True)
        try:
            out = check_backend({"vector_store": "pgvector", "pg_dsn": "postgresql://u@h/db"})
            self.assertEqual(out, {"postgres": "ok", "pgvector_extension": True})
        finally:
            del sys.modules["psycopg"]

    def test_pg_test_failure_raises_not_ok(self):
        sys.modules["psycopg"] = self._stub(fail=True)
        try:
            with self.assertRaises(RuntimeError):
                check_backend({"vector_store": "pgvector", "pg_dsn": "postgresql://u@h/db"})
        finally:
            del sys.modules["psycopg"]

    def test_sqlite_test_always_passes(self):
        self.assertEqual(check_backend({"vector_store": "sqlite"}), {"sqlite": "ok"})


class WizardTests(unittest.TestCase):
    def test_non_interactive_wizard_writes_backend_and_preserves_sections(self):
        from scripts.setup import main
        d = tempfile.mkdtemp()
        cfg_path = os.path.join(d, "compact.json")
        with open(cfg_path, "w") as f:
            json.dump({"retrieval": {"top_k": 9}}, f)
        rc = main(["--config", cfg_path, "--non-interactive", "--backend", "sqlite"])
        self.assertEqual(rc, 0)
        with open(cfg_path) as f:
            out = json.load(f)
        self.assertEqual(out["storage"]["vector_store"], "sqlite")
        self.assertEqual(out["retrieval"]["top_k"], 9)

    def test_non_interactive_wizard_refuses_unreachable_pg_without_save_anyway(self):
        from scripts.setup import main
        d = tempfile.mkdtemp()
        cfg_path = os.path.join(d, "compact.json")
        with self.assertRaises(SystemExit):
            main(["--config", cfg_path, "--non-interactive", "--backend", "pgvector",
                  "--host", "127.0.0.1", "--port", "59999", "--db-name", "db",
                  "--db-user", "u", "--db-pass", "s"])
        self.assertFalse(os.path.exists(cfg_path))


if __name__ == "__main__":
    unittest.main()
