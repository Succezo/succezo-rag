"""v1.22 scheduling + triggers + inflow audit: cron expressions and
timezones, schedule modes (manual/interval/cron), run_after chains,
enqueue dedup, webhook trigger tokens (hashed, once-only, cooldown),
and the new HTTP routes + GUI ids. The audit itself is
docs/INFLOW_AUDIT.md; these tests are its executable evidence."""
import datetime as _dt
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import urllib.error

from common.errors import RagosError

UTC = _dt.timezone.utc


def _base_setup(tc):
    from storage.store import Store
    from common.config import load_config, validate
    from indexing.embedding import DeterministicEmbedding
    from security.auth import AuthContext
    tc.store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
    tc.store.execute(
        "INSERT INTO users(id, username, pw_hash, salt, role, tenant_id, created_at) VALUES(?,?,?,?,?,?,?)",
        ("u1", "admin1", "x", "s", "admin", "t1", "2026-01-01T00:00:00Z"))
    tc.cfg = validate(load_config())
    tc.emb = DeterministicEmbedding()
    tc.ctx = AuthContext("u1", "admin1", "admin", "t1")
    tc.art = tempfile.mkdtemp()


def _mk_connector(store, kind, name, config, interval=0):
    from common.util import new_id
    cid = new_id("CONN")
    store.execute("INSERT INTO connectors VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (cid, "t1", kind, name, json.dumps(config), interval, 1, None, "{}", "u1", "2026-01-01T00:00:00Z"))
    return cid


def _dir_connector(store, files):
    d = tempfile.mkdtemp()
    for name, text in files.items():
        open(os.path.join(d, name), "w").write(text)
    return _mk_connector(store, "directory", "docs", {"path": d})


def _pending_sync_jobs(store, connector_id):
    out = []
    for row in store.query("SELECT params, next_run_at, status FROM jobs WHERE kind='connector_sync' AND status='pending'"):
        try:
            params = json.loads(row["params"] or "{}")
        except Exception:
            continue
        if params.get("connector_id") == connector_id:
            out.append(row)
    return out


class CronTests(unittest.TestCase):
    def test_next_daily(self):
        from connectors.schedule import next_cron_times
        got = next_cron_times("0 2 * * *", "UTC", _dt.datetime(2026, 1, 1, 0, 0, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-01T02:00:00Z"])
        got = next_cron_times("0 2 * * *", "UTC", _dt.datetime(2026, 1, 1, 2, 0, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-02T02:00:00Z"])

    def test_steps_and_ranges_and_lists(self):
        from connectors.schedule import next_cron_times
        got = next_cron_times("*/15 * * * *", "UTC", _dt.datetime(2026, 1, 1, 0, 7, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-01T00:15:00Z"])
        got = next_cron_times("0 9-10 * * *", "UTC", _dt.datetime(2026, 1, 1, 9, 30, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-01T10:00:00Z"])
        got = next_cron_times("0 8,12 * * *", "UTC", _dt.datetime(2026, 1, 1, 9, 0, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-01T12:00:00Z"])

    def test_weekday_names_and_sunday_alias(self):
        from connectors.schedule import next_cron_times
        # Sat 2026-01-10 -> next weekday run is Mon 2026-01-12.
        got = next_cron_times("0 9 * * MON-FRI", "UTC", _dt.datetime(2026, 1, 10, 0, 0, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-12T09:00:00Z"])
        got = next_cron_times("0 9 * * 7", "UTC", _dt.datetime(2026, 1, 10, 0, 0, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-11T09:00:00Z"])

    def test_dom_dow_or_semantics(self):
        from connectors.schedule import next_cron_times
        # Both restricted: the 15th OR any Monday wins — Monday 12th
        # comes first, so OR (not AND) is what fires.
        got = next_cron_times("0 9 15 * MON", "UTC", _dt.datetime(2026, 1, 10, 0, 0, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-12T09:00:00Z"])
        # Only dom restricted: the 15th, even though it is a Thursday.
        got = next_cron_times("0 9 15 * *", "UTC", _dt.datetime(2026, 1, 10, 0, 0, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-15T09:00:00Z"])

    def test_timezone_conversion(self):
        from connectors.schedule import next_cron_times
        # 09:00 in Kolkata is 03:30 UTC.
        got = next_cron_times("0 9 * * *", "Asia/Kolkata", _dt.datetime(2026, 1, 1, 0, 0, tzinfo=UTC), 1)
        self.assertEqual(got, ["2026-01-01T03:30:00Z"])

    def test_invalid_expressions(self):
        from connectors.schedule import parse_cron, validate_cron
        for bad in ["0 25 * * *", "0 0 * *", "*/0 * * * *", "0 0 * * FOO",
                    "0 0 32 * *", "0 0 * 13 *", "5-1 * * * *", ""]:
            with self.assertRaises(RagosError, msg=bad):
                parse_cron(bad)
        with self.assertRaises(RagosError):
            validate_cron("0 2 * * *", "Mars/Olympus")
        with self.assertRaises(RagosError):
            from connectors.schedule import next_cron_times
            next_cron_times("0 0 30 2 *", "UTC", _dt.datetime(2026, 1, 1, tzinfo=UTC), 1)


class ScheduleValidationTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)

    def _validate(self, config, interval=0):
        from connectors.sync import validate_connector_config
        d = tempfile.mkdtemp()
        cfg = {"path": d, **config}
        return validate_connector_config("directory", cfg, self.store, "t1", "deterministic", interval_seconds=interval)

    def test_interval_mode_needs_interval(self):
        with self.assertRaises(RagosError):
            self._validate({"schedule": {"mode": "interval"}}, interval=0)
        self._validate({"schedule": {"mode": "interval"}}, interval=3600)

    def test_cron_mode_validates_expression_and_timezone(self):
        with self.assertRaises(RagosError):
            self._validate({"schedule": {"mode": "cron", "cron": "0 25 * * *"}})
        with self.assertRaises(RagosError):
            self._validate({"schedule": {"mode": "cron", "cron": "0 2 * * *", "timezone": "Nowhere/Special"}})
        self._validate({"schedule": {"mode": "cron", "cron": "0 2 * * *", "timezone": "Asia/Kolkata"}})
        with self.assertRaises(RagosError):
            self._validate({"schedule": {"mode": "bogus"}})

    def test_run_after_validation(self):
        dep = _mk_connector(self.store, "directory", "dep", {"path": tempfile.mkdtemp()})
        with self.assertRaises(RagosError):
            self._validate({"run_after": "not-a-list"})
        with self.assertRaises(RagosError):
            self._validate({"run_after": ["CONN-DOESNOTEXIST"]})
        self._validate({"run_after": [dep]})


class EnqueueAndRecurrenceTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)

    def test_enqueue_dedup(self):
        from connectors.sync import enqueue_connector_sync
        cid = _mk_connector(self.store, "directory", "d", {"path": tempfile.mkdtemp()})
        jid, created = enqueue_connector_sync(self.store, "t1", cid, "u1")
        self.assertTrue(created)
        jid2, created2 = enqueue_connector_sync(self.store, "t1", cid, "u1")
        self.assertFalse(created2)
        self.assertEqual(jid2, jid)
        self.store.execute("UPDATE jobs SET status='done' WHERE id=?", (jid,))
        jid3, created3 = enqueue_connector_sync(self.store, "t1", cid, "u1")
        self.assertTrue(created3)
        self.assertNotEqual(jid3, jid)

    def test_future_scheduled_job_does_not_block_immediate_sync(self):
        # A cron run scheduled for tomorrow must not make a trigger
        # today report "already_pending" and then do nothing until
        # tomorrow. Only due/running jobs dedup.
        from connectors.sync import enqueue_connector_sync
        cid = _mk_connector(self.store, "directory", "d", {"path": tempfile.mkdtemp()})
        jid, created = enqueue_connector_sync(self.store, "t1", cid, "u1", next_run_at="2999-01-01T00:00:00Z")
        self.assertTrue(created)
        jid2, created2 = enqueue_connector_sync(self.store, "t1", cid, "u1")
        self.assertTrue(created2)
        self.assertNotEqual(jid2, jid)

    def _sync(self, cid, **kw):
        from connectors.sync import run_connector_sync
        return run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, cid, **kw)

    def test_interval_recurrence(self):
        d = tempfile.mkdtemp()
        open(os.path.join(d, "a.txt"), "w").write("Acme Corp reported revenue of 42 million dollars in 2024.")
        cid = _mk_connector(self.store, "directory", "docs", {"path": d, "schedule": {"mode": "interval"}}, interval=3600)
        self._sync(cid)
        jobs = _pending_sync_jobs(self.store, cid)
        self.assertEqual(len(jobs), 1)
        nxt = _dt.datetime.strptime(jobs[0]["next_run_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        delta = (nxt - _dt.datetime.now(UTC)).total_seconds()
        self.assertTrue(3400 < delta <= 3600, delta)

    def test_cron_recurrence(self):
        from connectors.schedule import next_cron_times
        d = tempfile.mkdtemp()
        open(os.path.join(d, "a.txt"), "w").write("Acme Corp reported revenue of 42 million dollars in 2024.")
        cid = _mk_connector(self.store, "directory", "docs",
                            {"path": d, "schedule": {"mode": "cron", "cron": "0 2 * * *", "timezone": "UTC"}})
        before = _dt.datetime.now(UTC)
        self._sync(cid)
        jobs = _pending_sync_jobs(self.store, cid)
        self.assertEqual(len(jobs), 1)
        expected = next_cron_times("0 2 * * *", "UTC", before, 3)
        self.assertIn(jobs[0]["next_run_at"], expected)

    def test_manual_has_no_recurrence(self):
        cid = _dir_connector(self.store, {"a.txt": "Acme Corp reported revenue of 42 million dollars in 2024."})
        self._sync(cid)
        self.assertEqual(_pending_sync_jobs(self.store, cid), [])

    def test_disabled_connector_refuses_worker_sync(self):
        # Disable must stop already-queued jobs, not just the route:
        # the worker checks enabled before reading the source.
        cid = _dir_connector(self.store, {"a.txt": "Acme Corp reported revenue of 42 million dollars in 2024."})
        self.store.execute("UPDATE connectors SET enabled=0 WHERE id=?", (cid,))
        with self.assertRaises(RagosError):
            self._sync(cid)

    def test_failed_sync_does_not_reschedule(self):
        cid = _mk_connector(self.store, "directory", "gone", {"path": "/nonexistent-dir-xyz"}, interval=3600)
        self.store.execute("UPDATE connectors SET config_json=? WHERE id=?",
                           (json.dumps({"path": "/nonexistent-dir-xyz", "schedule": {"mode": "interval"}}), cid))
        with self.assertRaises(RagosError):
            self._sync(cid)
        self.assertEqual(_pending_sync_jobs(self.store, cid), [])


class ChainTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)

    def _sync(self, cid, **kw):
        from connectors.sync import run_connector_sync
        return run_connector_sync(self.store, self.cfg, self.emb, self.art, self.ctx, cid, **kw)

    def test_chain_enqueues_dependent(self):
        b = _dir_connector(self.store, {"b.txt": "Beta Ltd was acquired by Acme Corp."})
        a = _dir_connector(self.store, {"a.txt": "Acme Corp reported revenue of 42 million dollars in 2024."})
        cfg = json.loads(self.store.query_one("SELECT config_json FROM connectors WHERE id=?", (a,))["config_json"])
        cfg["run_after"] = [b]
        self.store.execute("UPDATE connectors SET config_json=? WHERE id=?", (json.dumps(cfg), a))
        self._sync(a)
        self.assertEqual(len(_pending_sync_jobs(self.store, b)), 1)

    def test_chain_skips_disabled_dependent_with_note(self):
        b = _dir_connector(self.store, {"b.txt": "Beta Ltd was acquired by Acme Corp."})
        self.store.execute("UPDATE connectors SET enabled=0 WHERE id=?", (b,))
        a = _dir_connector(self.store, {"a.txt": "Acme Corp reported revenue of 42 million dollars in 2024."})
        cfg = json.loads(self.store.query_one("SELECT config_json FROM connectors WHERE id=?", (a,))["config_json"])
        cfg["run_after"] = [b]
        self.store.execute("UPDATE connectors SET config_json=? WHERE id=?", (json.dumps(cfg), a))
        res = self._sync(a)
        self.assertEqual(_pending_sync_jobs(self.store, b), [])
        self.assertTrue(any("disabled" in n["note"] for n in res["notes"]))

    def test_chain_depth_cap(self):
        b = _dir_connector(self.store, {"b.txt": "Beta Ltd was acquired by Acme Corp."})
        a = _dir_connector(self.store, {"a.txt": "Acme Corp reported revenue of 42 million dollars in 2024."})
        cfg = json.loads(self.store.query_one("SELECT config_json FROM connectors WHERE id=?", (a,))["config_json"])
        cfg["run_after"] = [b]
        self.store.execute("UPDATE connectors SET config_json=? WHERE id=?", (json.dumps(cfg), a))
        res = self._sync(a, chain_depth=10)
        self.assertEqual(_pending_sync_jobs(self.store, b), [])
        self.assertTrue(any("depth cap" in n["note"] for n in res["notes"]))


class TriggerTokenTests(unittest.TestCase):
    def setUp(self):
        _base_setup(self)

    def test_token_hashed_never_stored_raw(self):
        from connectors.triggers import create_trigger_token, verify_trigger
        cid = _mk_connector(self.store, "directory", "d", {"path": tempfile.mkdtemp()})
        raw = create_trigger_token(self.store, cid, 60)
        row = self.store.query_one("SELECT * FROM connector_triggers WHERE connector_id=?", (cid,))
        self.assertNotEqual(row["token_hash"], raw)
        self.assertNotIn(raw, str(dict(row)))
        verified = verify_trigger(self.store, cid, raw)
        self.assertEqual(verified["connector_id"], cid)
        with self.assertRaises(RagosError) as cm:
            verify_trigger(self.store, cid, "wrong-token")
        self.assertEqual(cm.exception.status, 401)

    def test_trigger_not_enabled(self):
        from connectors.triggers import verify_trigger
        cid = _mk_connector(self.store, "directory", "d", {"path": tempfile.mkdtemp()})
        with self.assertRaises(RagosError) as cm:
            verify_trigger(self.store, cid, "anything")
        self.assertEqual(cm.exception.status, 401)

    def test_cooldown_and_delete(self):
        from connectors.triggers import (create_trigger_token, verify_trigger,
                                         mark_triggered, delete_trigger_token)
        cid = _mk_connector(self.store, "directory", "d", {"path": tempfile.mkdtemp()})
        raw = create_trigger_token(self.store, cid, 3600)
        mark_triggered(self.store, cid)
        with self.assertRaises(RagosError) as cm:
            verify_trigger(self.store, cid, raw)
        self.assertEqual(cm.exception.status, 429)
        self.assertTrue(delete_trigger_token(self.store, cid))
        with self.assertRaises(RagosError):
            verify_trigger(self.store, cid, raw)


class SchedulingHttpTests(unittest.TestCase):
    PORT = 8941
    BASE = "http://127.0.0.1:8941"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        env = dict(os.environ, RAGOS_DATA=cls.tmp, RAGOS_PORT=str(cls.PORT))
        cls.proc = subprocess.Popen([sys.executable, "-m", "api.server"],
                                    cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                s, _ = cls.req("GET", "/api/v1/health")
                if s == 200:
                    break
            except Exception:
                time.sleep(0.2)
        cls.req("POST", "/api/v1/auth/register", {"username": "admin1", "password": "Password123", "role": "admin"})
        _, login = cls.req("POST", "/api/v1/auth/login", {"username": "admin1", "password": "Password123"})
        cls.tok = login["token"]
        _, vu = cls.req("POST", "/api/v1/admin/users",
                        {"username": "viewer1", "password": "Password123", "role": "viewer"}, tok=cls.tok)
        _, vlogin = cls.req("POST", "/api/v1/auth/login", {"username": "viewer1", "password": "Password123"})
        cls.vtok = vlogin["token"]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except Exception:
            cls.proc.kill()

    @classmethod
    def req(cls, method, path, body=None, tok=None, headers=None):
        r = urllib.request.Request(cls.BASE + path, method=method,
                                   data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Content-Type": "application/json",
                                            **({"Authorization": "Bearer " + tok} if tok else {}),
                                            **(headers or {})})
        try:
            with urllib.request.urlopen(r, timeout=20) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def _mk_dir_connector(self, schedule=None, interval=0, trigger=None):
        d = tempfile.mkdtemp()
        open(os.path.join(d, "a.txt"), "w").write("Acme Corp reported revenue of 42 million dollars in 2024.")
        body = {"kind": "directory", "name": "docs", "config": {"path": d, **({"schedule": schedule} if schedule else {})},
                "interval_seconds": interval}
        if trigger:
            body["trigger"] = trigger
        s, r = self.req("POST", "/api/v1/connectors", body, tok=self.tok)
        self.assertEqual(s, 201, r)
        return r["connector_id"], d

    def _wait_job(self, job_id, timeout=30):
        for _ in range(int(timeout / 0.2)):
            s, jobs = self.req("GET", "/api/v1/jobs", tok=self.tok)
            job = next((j for j in jobs["jobs"] if j["id"] == job_id), None)
            if job and job.get("status") in ("done", "failed"):
                return job
            time.sleep(0.2)
        return None

    def test_preview_schedule(self):
        s, r = self.req("POST", "/api/v1/connectors/preview-schedule",
                        {"mode": "cron", "cron": "0 2 * * *", "timezone": "UTC"}, tok=self.tok)
        self.assertEqual(s, 200, r)
        self.assertEqual(len(r["next_runs"]), 3)
        self.assertTrue(all(x.endswith("T02:00:00Z") for x in r["next_runs"]))
        s, _ = self.req("POST", "/api/v1/connectors/preview-schedule",
                        {"mode": "cron", "cron": "0 25 * * *"}, tok=self.tok)
        self.assertEqual(s, 400)
        s, _ = self.req("POST", "/api/v1/connectors/preview-schedule",
                        {"mode": "cron", "cron": "0 2 * * *"}, tok=self.vtok)
        self.assertEqual(s, 403)

    def test_cron_connector_schedule_in_list(self):
        cid, _ = self._mk_dir_connector(schedule={"mode": "cron", "cron": "0 2 * * *", "timezone": "UTC"})
        s, lst = self.req("GET", "/api/v1/connectors", tok=self.tok)
        row = next(c for c in lst["connectors"] if c["id"] == cid)
        self.assertEqual(row["schedule"]["mode"], "cron")
        self.assertIsNone(row["next_run_at"])
        s, sync = self.req("POST", f"/api/v1/connectors/{cid}/sync", {}, tok=self.tok)
        self.assertEqual(s, 201, sync)
        job = self._wait_job(sync["job_id"])
        self.assertEqual(job["status"], "done", job)
        s, lst = self.req("GET", "/api/v1/connectors", tok=self.tok)
        row = next(c for c in lst["connectors"] if c["id"] == cid)
        self.assertTrue(row["next_run_at"].endswith("T02:00:00Z"), row["next_run_at"])

    def test_create_rejects_bad_schedule(self):
        d = tempfile.mkdtemp()
        s, _ = self.req("POST", "/api/v1/connectors",
                        {"kind": "directory", "name": "bad",
                         "config": {"path": d, "schedule": {"mode": "interval"}}, "interval_seconds": 0},
                        tok=self.tok)
        self.assertEqual(s, 400)
        s, _ = self.req("POST", "/api/v1/connectors",
                        {"kind": "directory", "name": "bad2",
                         "config": {"path": d, "schedule": {"mode": "cron", "cron": "x"}}},
                        tok=self.tok)
        self.assertEqual(s, 400)

    def test_trigger_lifecycle(self):
        # Connector A: cooldown 0, so rotation (not cooldown) is what
        # decides whether a token works. Created inline to capture
        # the create-time token (shown exactly once at creation).
        d = tempfile.mkdtemp()
        open(os.path.join(d, "a.txt"), "w").write("Acme Corp reported revenue of 42 million dollars in 2024.")
        s, created = self.req("POST", "/api/v1/connectors",
                              {"kind": "directory", "name": "docs", "config": {"path": d},
                               "trigger": {"cooldown_seconds": 0}}, tok=self.tok)
        self.assertEqual(s, 201, created)
        cid = created["connector_id"]
        tok0 = created["trigger_token"]
        self.assertTrue(tok0)
        s, st = self.req("GET", f"/api/v1/connectors/{cid}/trigger", tok=self.tok)
        self.assertEqual(s, 200, st)
        self.assertTrue(st["trigger_enabled"])
        self.assertNotIn("trigger_token", st)
        s, _ = self.req("POST", f"/api/v1/connectors/{cid}/trigger", {}, headers={"X-Connector-Trigger": "nope"})
        self.assertEqual(s, 401)
        s, _ = self.req("POST", "/api/v1/connectors/CONN-DOESNOTEXIST/trigger", {}, headers={"X-Connector-Trigger": "nope"})
        self.assertEqual(s, 404)
        s, trig = self.req("POST", f"/api/v1/connectors/{cid}/trigger", {},
                           headers={"X-Connector-Trigger": tok0})
        self.assertIn(s, (200, 201), trig)
        job = self._wait_job(trig["job_id"])
        self.assertEqual(job["status"], "done", job)
        # Rotate: the create-time token dies, the new one works.
        s, tok1 = self.req("POST", f"/api/v1/connectors/{cid}/trigger-token", {"cooldown_seconds": 0}, tok=self.tok)
        self.assertEqual(s, 201, tok1)
        self.assertTrue(tok1["trigger_token"])
        s, _ = self.req("POST", f"/api/v1/connectors/{cid}/trigger", {},
                        headers={"X-Connector-Trigger": tok0})
        self.assertEqual(s, 401)
        s, trig = self.req("POST", f"/api/v1/connectors/{cid}/trigger", {},
                           headers={"X-Connector-Trigger": tok1["trigger_token"]})
        self.assertIn(s, (200, 201), trig)
        self._wait_job(trig["job_id"])
        tok2 = tok1["trigger_token"]
        # Connector B: cooldown 3600 — second trigger cools down.
        cidb, _ = self._mk_dir_connector(trigger={"cooldown_seconds": 3600})
        s, tokb = self.req("POST", f"/api/v1/connectors/{cidb}/trigger-token", {"cooldown_seconds": 3600}, tok=self.tok)
        s, trig = self.req("POST", f"/api/v1/connectors/{cidb}/trigger", {},
                           headers={"X-Connector-Trigger": tokb["trigger_token"]})
        self.assertIn(s, (200, 201), trig)
        self._wait_job(trig["job_id"])
        s, _ = self.req("POST", f"/api/v1/connectors/{cidb}/trigger", {},
                        headers={"X-Connector-Trigger": tokb["trigger_token"]})
        self.assertEqual(s, 429)
        # Viewer cannot mint tokens; delete disables the trigger.
        s, _ = self.req("POST", f"/api/v1/connectors/{cid}/trigger-token", {}, tok=self.vtok)
        self.assertEqual(s, 403)
        s, _ = self.req("DELETE", f"/api/v1/connectors/{cid}/trigger-token", tok=self.tok)
        self.assertEqual(s, 200)
        s, _ = self.req("POST", f"/api/v1/connectors/{cid}/trigger", {},
                        headers={"X-Connector-Trigger": tok2})
        self.assertEqual(s, 401)

    def test_sync_dedup_via_route(self):
        cid, _ = self._mk_dir_connector()
        s, lst = self.req("GET", "/api/v1/connectors", tok=self.tok)
        tenant = next(c for c in lst["connectors"] if c["id"] == cid)["tenant_id"]
        db = os.path.join(self.tmp, "ragos.db")
        con = sqlite3.connect(db, timeout=30)
        # A RUNNING row: the poll loop never claims running jobs, so
        # the dedup match is deterministic, and the route's
        # running-job check still matches it. (A far-future pending
        # row would NOT match — future schedules deliberately do
        # not block immediate syncs.)
        con.execute("INSERT INTO jobs(id, tenant_id, kind, status, detail, params, created_at, updated_at, user_id, attempts, next_run_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,0,?)",
                    ("JOB-STUCK", tenant, "connector_sync", "running", json.dumps({"connector_id": cid}),
                     json.dumps({"connector_id": cid}), "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "u1",
                     None))
        con.commit()
        con.close()
        s, r = self.req("POST", f"/api/v1/connectors/{cid}/sync", {}, tok=self.tok)
        self.assertEqual(s, 200, r)
        self.assertEqual(r["job_id"], "JOB-STUCK")
        self.assertEqual(r["status"], "already_pending")
        con = sqlite3.connect(db, timeout=30)
        con.execute("UPDATE jobs SET status='done' WHERE id='JOB-STUCK'")
        con.commit()
        con.close()
        s, r = self.req("POST", f"/api/v1/connectors/{cid}/sync", {}, tok=self.tok)
        self.assertEqual(s, 201, r)
        job = self._wait_job(r["job_id"])
        self.assertEqual(job["status"], "done", job)

    def test_ui_presence(self):
        with urllib.request.urlopen(self.BASE + "/") as resp:
            html = resp.read().decode()
        for needle in ("conn_sched_mode", "conn_cron", "conn_tz", "conn_sched_preview",
                       "conn_run_after", "conn_trig_enable", "connTriggerPanel",
                       "connTriggerGen", "connTriggerDisable", "connTriggerOut"):
            self.assertIn(needle, html, needle)


if __name__ == "__main__":
    unittest.main()
