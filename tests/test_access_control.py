"""Access-control + retrieval-efficiency regressions (2026-10-31).

Pins the role/user/agent policy layer and the efficiency loop:
* window modes resolve to calendar-month bounds (3/6/9/12m, custom,
  full); bad windows/roles/subjects/scopes rejected at creation.
* effective access is the intersection of role + user + agent
  policies (latest start, earliest end, KB set intersection; empty
  intersection retrieves nothing).
* enforcement is real: a last-12-months policy hides an old document
  from retrieve(), and an agent policy narrows a user run further.
  Document ACL still applies on top (policies never widen).
* feedback scores decay with age (fresh 1.0, 31-90d 0.5, older 0.25).
* efficiency report aggregates events + feedback honestly.
* tuning applies bounded changes only with enough data, records
  before/after, and rolls back exactly.
"""
import datetime, json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from storage.store import Store
from security.auth import AuthContext
from common.config import load_config, validate
from access.policy import (window_bounds, create_policy, list_policies,
                           delete_policy, effective_access, access_summary, _NotFound)


def fresh_store():
    return Store(os.path.join(tempfile.mkdtemp(), "t.db"))


def mkctx(role="viewer", tenant="t1", user="u1"):
    return AuthContext(user, user, role, tenant)


def _add_user(st, uid, role="viewer", tenant="t1"):
    st.execute("INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at)"
               " VALUES(?,?,?,?,?,?,?)", (uid, uid, "x", "s", role, tenant, "2026-01-01T00:00:00Z"))


def _add_agent(st, aid, tenant="t1"):
    st.execute("INSERT INTO agents(id, tenant_id, name, description, tools_json, config_json, created_at)"
               " VALUES(?,?,?,?,?,?,?)", (aid, tenant, aid, "", "[]", "{}", "2026-01-01T00:00:00Z"))


def _add_kb(st, kid, tenant="t1"):
    st.execute("INSERT INTO kbs(id, tenant_id, name, description, config_json, status, created_at)"
               " VALUES(?,?,?,?,?,?,?)", (kid, tenant, kid, "", "{}", "active", "2026-01-01T00:00:00Z"))


class WindowTests(unittest.TestCase):
    NOW = datetime.datetime(2026, 5, 15, 12, 0, 0, tzinfo=datetime.timezone.utc)

    def test_month_windows_are_calendar_months(self):
        self.assertEqual(window_bounds("last_3_months", now=self.NOW)[0], "2026-02-15T00:00:00Z")
        self.assertEqual(window_bounds("last_6_months", now=self.NOW)[0], "2025-11-15T00:00:00Z")
        self.assertEqual(window_bounds("last_9_months", now=self.NOW)[0], "2025-08-15T00:00:00Z")
        self.assertEqual(window_bounds("last_12_months", now=self.NOW)[0], "2025-05-15T00:00:00Z")
        self.assertEqual(window_bounds("full"), (None, None))

    def test_custom_window_validation(self):
        self.assertEqual(window_bounds("custom", "2026-01-01", "2026-02-01"),
                         ("2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"))
        for bad in (("custom", None, "2026-02-01"), ("custom", "2026-02-01", "2026-01-01"),
                    ("last_2_months", None, None), ("bogus", None, None)):
            with self.assertRaises(ValueError):
                window_bounds(bad[0], bad[1], bad[2])


class PolicyCrudTests(unittest.TestCase):
    def test_create_validates_subjects_scopes_roles(self):
        st = fresh_store(); _add_user(st, "u1"); _add_agent(st, "a1"); _add_kb(st, "k1")
        p = create_policy(st, "t1", "user", "u1", "kb", "k1", "last_6_months", created_by="u1")
        self.assertEqual(p["window_mode"], "last_6_months")
        self.assertEqual(len(list_policies(st, "t1")), 1)
        self.assertTrue(delete_policy(st, "t1", p["id"]))
        self.assertFalse(delete_policy(st, "t1", p["id"]))
        with self.assertRaises(ValueError):
            create_policy(st, "t1", "role", "superuser", "all", None, "full")
        with self.assertRaises(_NotFound):
            create_policy(st, "t1", "user", "ghost", "all", None, "full")
        with self.assertRaises(_NotFound):
            create_policy(st, "t1", "agent", "ghost", "all", None, "full")
        with self.assertRaises(_NotFound):
            create_policy(st, "t1", "user", "u1", "kb", "ghost-kb", "full")

    def test_effective_access_intersects_role_user_agent(self):
        st = fresh_store(); _add_user(st, "u1"); _add_agent(st, "a1"); _add_kb(st, "k1"); _add_kb(st, "k2")
        create_policy(st, "t1", "role", "viewer", "all", None, "last_12_months")
        create_policy(st, "t1", "user", "u1", "all", None, "last_3_months")
        ctx = mkctx("viewer", user="u1")
        acc = effective_access(st, ctx)
        # Role says 12m, user says 3m -> latest start wins.
        self.assertTrue(acc["date_from"] > "2026-01-01")
        self.assertIsNone(acc["date_to"]); self.assertIsNone(acc["kb_ids"])
        self.assertEqual(len(acc["policies"]), 2)
        # Agent narrows to one KB; user+agent KB intersection is that KB.
        create_policy(st, "t1", "agent", "a1", "kb", "k1", "full")
        acc2 = effective_access(st, ctx, agent_id="a1")
        self.assertEqual(acc2["kb_ids"], ["k1"])
        # A second agent policy on another KB empties the intersection.
        _add_agent(st, "a2")
        create_policy(st, "t1", "agent", "a2", "kb", "k2", "full")
        # (agent a2 alone still intersects with user policies, not a1's)
        acc3 = effective_access(st, ctx, agent_id="a2")
        self.assertEqual(acc3["kb_ids"], ["k2"])

    def test_no_policies_means_unrestricted(self):
        st = fresh_store()
        acc = effective_access(st, mkctx())
        self.assertEqual((acc["date_from"], acc["date_to"], acc["kb_ids"], acc["restricted"]),
                         (None, None, None, False))


class EnforcementTests(unittest.TestCase):
    def _corpus(self):
        from ingestion.pipeline import ingest
        from indexing.embedding import DeterministicEmbedding
        st = fresh_store(); cfg = validate(load_config()); emb = DeterministicEmbedding()
        ctx = mkctx("contributor", user="owner")
        _add_user(st, "owner", "contributor"); _add_user(st, "u1", "viewer")
        ingest(st, cfg, emb, tempfile.mkdtemp(), ctx, "Recent", "txt",
               b"Zebra quantum flux stabilizes the recent reactor core.")
        ingest(st, cfg, emb, tempfile.mkdtemp(), ctx, "Old", "txt",
               b"Giraffe quantum flux stabilized the old reactor core.")
        st.execute("UPDATE documents SET updated_at='2020-01-01T00:00:00Z' WHERE title='Old'")
        st.execute("UPDATE documents SET updated_at='2026-10-01T00:00:00Z' WHERE title='Recent'")
        return st, cfg, emb

    def test_policy_window_hides_old_document(self):
        from retrieval.engine import retrieve
        st, cfg, emb = self._corpus()
        ctx = mkctx("viewer", user="u1")
        create_policy(st, "t1", "user", "u1", "all", None, "last_12_months")
        ctx.access = effective_access(st, ctx)
        ret = retrieve(st, cfg, emb, ctx, "quantum flux reactor", top_k=10)
        titles = [r["doc_title"] for r in ret["results"]]
        self.assertIn("Recent", titles)
        self.assertNotIn("Old", titles)

    def test_agent_policy_narrows_user_run(self):
        from retrieval.engine import retrieve
        st, cfg, emb = self._corpus()
        _add_agent(st, "a1")
        # User alone: full history -> both docs retrievable.
        ctx = mkctx("viewer", user="u1")
        ctx.access = effective_access(st, ctx)
        ret = retrieve(st, cfg, emb, ctx, "quantum flux reactor", top_k=10)
        self.assertEqual({r["doc_title"] for r in ret["results"]}, {"Recent", "Old"})
        # Same user via agent a1 (last 12 months) -> old doc hidden.
        create_policy(st, "t1", "agent", "a1", "all", None, "last_12_months")
        ctx.access = effective_access(st, ctx, agent_id="a1")
        ctx.agent_id = "a1"
        ret2 = retrieve(st, cfg, emb, ctx, "quantum flux reactor", top_k=10)
        titles = [r["doc_title"] for r in ret2["results"]]
        self.assertIn("Recent", titles)
        self.assertNotIn("Old", titles)

    def test_policy_never_widens_document_acl(self):
        from retrieval.engine import retrieve
        st, cfg, emb = self._corpus()
        # Old doc is admin-only via ACL; even with no policy a viewer
        # must not see it, and a policy cannot change that.
        st.execute("UPDATE documents SET acl_roles=? WHERE title='Old'", (json.dumps(["admin"]),))
        ctx = mkctx("viewer", user="u1")
        ctx.access = effective_access(st, ctx)
        ret = retrieve(st, cfg, emb, ctx, "quantum flux reactor", top_k=10)
        self.assertNotIn("Old", [r["doc_title"] for r in ret["results"]])

    def test_effective_summary_counts(self):
        st, cfg, emb = self._corpus()
        ctx = mkctx("viewer", user="u1")
        create_policy(st, "t1", "user", "u1", "all", None, "last_12_months")
        s = access_summary(st, ctx)
        self.assertEqual(s["total_documents"], 2)
        self.assertEqual(s["visible_documents"], 1)


class FeedbackDecayTests(unittest.TestCase):
    def test_recency_weights(self):
        from retrieval.engine import feedback_scores
        st = fresh_store()
        now = datetime.datetime.now(datetime.timezone.utc)
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        st.execute("INSERT INTO feedback(tenant_id,user_id,chunk_id,relevant,comment,created_at) VALUES(?,?,?,?,?,?)",
                   ("t1", "u", "CHK-NEW", 1, "", now.strftime(fmt)))
        st.execute("INSERT INTO feedback(tenant_id,user_id,chunk_id,relevant,comment,created_at) VALUES(?,?,?,?,?,?)",
                   ("t1", "u", "CHK-MID", 1, "", (now - datetime.timedelta(days=60)).strftime(fmt)))
        st.execute("INSERT INTO feedback(tenant_id,user_id,chunk_id,relevant,comment,created_at) VALUES(?,?,?,?,?,?)",
                   ("t1", "u", "CHK-OLD", 1, "", (now - datetime.timedelta(days=400)).strftime(fmt)))
        st.execute("INSERT INTO feedback(tenant_id,user_id,chunk_id,relevant,comment,created_at) VALUES(?,?,?,?,?,?)",
                   ("t1", "u", "CHK-NEG", 0, "", now.strftime(fmt)))
        scores = feedback_scores(st, "t1")
        self.assertEqual(scores["CHK-NEW"], 1.0)
        self.assertEqual(scores["CHK-MID"], 0.5)
        self.assertEqual(scores["CHK-OLD"], 0.25)
        self.assertEqual(scores["CHK-NEG"], -1.0)


class EfficiencyTests(unittest.TestCase):
    def _events(self, st, n_zero=0, n_ok=0):
        from access.efficiency import record_event
        for _ in range(n_zero):
            record_event(st, "t1", "u1", None, "hybrid", "general", 8, [], 100.0, "miss")
        for _ in range(n_ok):
            record_event(st, "t1", "u1", None, "hybrid", "general", 8,
                         [{"chunk_id": "CHK-1"}], 200.0, "hit")

    def test_report_aggregates(self):
        from access.efficiency import efficiency_report
        st = fresh_store(); self._events(st, n_zero=2, n_ok=3)
        rep = efficiency_report(st, "t1", 30)
        self.assertEqual(rep["events"], 5)
        self.assertEqual(rep["zero_result_rate"], 0.4)
        self.assertEqual(rep["cache_hit_rate"], 0.6)
        self.assertEqual(rep["avg_latency_ms"], 160.0)
        self.assertEqual(rep["by_strategy"]["hybrid"]["count"], 5)

    def test_tuning_applies_bounded_change_and_rolls_back(self):
        from access.efficiency import run_tuning, rollback_tuning, list_tuning
        from administration.config_api import effective_config
        st = fresh_store(); cfg = validate(load_config())
        self._events(st, n_zero=40, n_ok=0)  # 100% zero-result -> widen recall
        run = run_tuning(st, cfg, "t1", created_by="u1", window_days=30, min_events=30)
        self.assertEqual(run["status"], "applied")
        changes = json.loads(run["changes_json"])
        self.assertEqual(changes["top_k"], 10)
        self.assertEqual(changes["candidate_multiplier"], 4)
        self.assertEqual(effective_config(st, cfg, "t1")["retrieval"]["top_k"], 10)
        out = rollback_tuning(st, cfg, "t1", run["id"])
        self.assertEqual(out["status"], "rolled_back")
        self.assertEqual(effective_config(st, cfg, "t1")["retrieval"]["top_k"], 8)
        self.assertEqual(list_tuning(st, "t1")[0]["status"], "rolled_back")
        with self.assertRaises(ValueError):
            rollback_tuning(st, cfg, "t1", run["id"])  # already rolled back

    def test_tuning_insufficient_data_changes_nothing(self):
        from access.efficiency import run_tuning
        from administration.config_api import effective_config
        st = fresh_store(); cfg = validate(load_config())
        self._events(st, n_zero=5, n_ok=0)
        run = run_tuning(st, cfg, "t1", created_by="u1", window_days=30, min_events=30)
        self.assertEqual(run["status"], "insufficient_data")
        self.assertEqual(json.loads(run["changes_json"]), {})
        self.assertEqual(effective_config(st, cfg, "t1")["retrieval"]["top_k"], 8)


if __name__ == "__main__":
    unittest.main()
