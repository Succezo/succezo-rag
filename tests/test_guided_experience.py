"""Guided-experience regressions: demo data + help docs + UI contract.

Pins the basic-to-advanced guided path:
* Demo load is idempotent (second load reuses, never duplicates) and
  demo unload removes exactly the demo documents — a real user
  document in the same tenant survives.
* Demo status counts only demo documents.
* Help slugs map through a fixed whitelist: unknown slugs and
  traversal attempts (../, absolute paths, extra segments) are
  rejected, never resolved to a file.
* The UI carries the guided contract: onboarding card, Simple/
  Advanced mode controls, demo buttons, help viewer, advanced-only
  controls hidden in Simple mode, and the guided Admin path anchors.
"""
import os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from storage.store import Store
from security.auth import AuthContext
from common.config import load_config
from indexing.embedding import DeterministicEmbedding
from ingestion.pipeline import ingest as _ing
from administration.guidance import (DEMO_DOCS, load_demo, unload_demo,
                                     demo_status, resolve_help, HELP_DOCS)

UI_PATH = os.path.join(os.path.dirname(__file__), "..", "api", "ui.html")


def fresh_store():
    return Store(os.path.join(tempfile.mkdtemp(), "t.db"))


def mkctx(role="contributor", tenant="t1", user="u1"):
    return AuthContext(user, user, role, tenant)


def ui_text():
    with open(UI_PATH, encoding="utf-8") as f:
        return f.read()


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.st = fresh_store(); self.cfg = load_config()
        self.emb = DeterministicEmbedding(); self.ctx = mkctx()

    def test_load_is_idempotent(self):
        art = tempfile.mkdtemp()
        first = load_demo(self.st, self.cfg, self.emb, art, self.ctx)
        self.assertEqual(first["loaded"], 3)
        self.assertEqual(first["reused"], 0)
        second = load_demo(self.st, self.cfg, self.emb, art, self.ctx)
        self.assertEqual(second["loaded"], 0)
        self.assertEqual(second["reused"], 3)
        total = self.st.query_one("SELECT COUNT(*) c FROM documents WHERE tenant_id=?", ("t1",))["c"]
        self.assertEqual(total, 3)

    def test_unload_removes_only_demos(self):
        art = tempfile.mkdtemp()
        _ing(self.st, self.cfg, self.emb, art, self.ctx, "Real doc", "txt",
             b"My own quarterly notes, not a demo.")
        load_demo(self.st, self.cfg, self.emb, art, self.ctx)
        self.assertEqual(demo_status(self.st, self.ctx)["loaded"], 3)
        res = unload_demo(self.st, self.ctx)
        self.assertEqual(res["removed"], 3)
        rows = self.st.query("SELECT title FROM documents WHERE tenant_id=?", ("t1",))
        self.assertEqual([r["title"] for r in rows], ["Real doc"])
        # Unloading again is a no-op, not an error.
        self.assertEqual(unload_demo(self.st, self.ctx)["removed"], 0)

    def test_demo_documents_answer_the_standard_question(self):
        art = tempfile.mkdtemp()
        load_demo(self.st, self.cfg, self.emb, art, self.ctx)
        rows = self.st.query("SELECT title FROM documents WHERE tenant_id=? ORDER BY title", ("t1",))
        self.assertEqual(len(rows), len(DEMO_DOCS))
        self.assertEqual(demo_status(self.st, self.ctx),
                         {"loaded": 3, "total": 3})


class HelpTests(unittest.TestCase):
    def test_every_whitelisted_topic_resolves(self):
        for slug in HELP_DOCS:
            title, text = resolve_help(slug)
            self.assertTrue(title)
            self.assertGreater(len(text), 100)

    def test_unknown_and_traversal_slugs_rejected(self):
        for bad in ("", "missing", "../PARITY", "/etc/passwd", "brand/..",
                    "BRAND_THEME", "brand.md", "brand theme"):
            with self.assertRaises(ValueError, msg=bad):
                resolve_help(bad)


class GuidedUiTests(unittest.TestCase):
    def test_onboarding_and_demo_controls_present(self):
        html = ui_text()
        for frag in ('id="onboardCard"', 'id="onboardSteps"', 'demoLoad',
                     'demoUnload', 'dismissOnboard', 'succezo_onboard'):
            self.assertIn(frag, html)

    def test_simple_advanced_mode_present(self):
        html = ui_text()
        for frag in ('id="uiMode"', 'succezo_uimode', 'setUiMode',
                     'id="showAdvBtn"', 'advanced-only',
                     'data-uimode="simple"', 'data-uimode="advanced"'):
            self.assertIn(frag, html)

    def test_help_viewer_present(self):
        html = ui_text()
        for frag in ('id="helpBtns"', 'id="helpView"', 'loadHelp', '/help/'):
            self.assertIn(frag, html)

    def test_guided_admin_path_present(self):
        html = ui_text()
        for frag in ('id="dbCard"', 'id="accCard"', 'id="provCard"',
                     'id="tuneCard"', 'Guided admin path'):
            self.assertIn(frag, html)

    def test_empty_states_offer_next_steps(self):
        html = ui_text()
        self.assertIn("No documents yet", html)
        self.assertIn("No documents match", html)
        self.assertIn("No evidence returned", html)


if __name__ == "__main__":
    unittest.main()
