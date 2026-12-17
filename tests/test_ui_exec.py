"""UI execution regression tests (audit 4, P0-1).

The v1.14 guided-experience block was trapped inside `resetTheme`
by a missing closing brace: `node --check` still passed (the code was
syntactically valid) and the existing UI tests only asserted substring
presence, so Simple mode, onboarding, Help, demo buttons and the `/`
shortcut were all dead on load — and signed-in Dashboard stats rendered
"Could not load stats: updateOnboard is not defined".

These tests EXECUTE the real main script block from api/ui.html under
node with a minimal DOM/localStorage stub, and assert the guided
functions exist at the script's top level and actually run at load.
Skipped silently when node is unavailable.
"""
import json, os, re, shutil, subprocess, sys, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main_script():
    html = open(os.path.join(REPO, "api", "ui.html"), encoding="utf-8").read()
    blocks = re.findall(r"<script>(.*?)</script>", html, re.S)
    # Block 0 is the 280-char theme pre-paint IIFE; block 1 is the app.
    return max(blocks, key=len)


STUB = r"""
// Minimal DOM/localStorage stub: enough for the script's load path.
const __store = {};
globalThis.localStorage = {
  getItem: (k) => (k in __store ? __store[k] : null),
  setItem: (k, v) => { __store[k] = String(v); },
  removeItem: (k) => { delete __store[k]; },
};
function __el() {
  return {
    style: {}, dataset: {}, classList: { toggle(){}, add(){}, remove(){} },
    setAttribute(){}, appendChild(c){ (this.children = this.children || []).push(c); },
    addEventListener(){}, textContent: "", innerHTML: "", value: "", checked: false,
    focus(){}, querySelector(){ return null; },
  };
}
const __els = {};
globalThis.document = {
  documentElement: { dataset: {} },
  getElementById: (id) => (__els[id] = __els[id] || __el()),
  querySelectorAll: () => [],
  createElement: () => __el(),
  addEventListener: () => {},
  activeElement: null,
};
globalThis.window = globalThis;
globalThis.fetch = async () => ({ ok: true, json: async () => ({}), text: async () => "" });
globalThis.navigator = { clipboard: { writeText: async () => {} } };
process.on("unhandledRejection", (e) => { console.error("UNHANDLED", e); process.exit(2); });
"""


CHECKS = r"""
setTimeout(() => {
  const assert = require("assert");
  try {
    for (const fn of ["readUiMode", "applyUiMode", "setUiMode", "onboardDone",
                      "updateOnboard", "dismissOnboard", "demoLoad", "demoUnload",
                      "buildHelpBtns", "loadHelp", "resetTheme", "refreshDash", "show"]) {
      assert.strictEqual(typeof globalThis[fn] === "function" || typeof eval(fn) === "function", true, fn + " must be a top-level function");
    }
    // applyUiMode ran at load: Simple mode is the default.
    assert.strictEqual(document.documentElement.dataset.uimode, "simple");
    // buildHelpBtns ran at load: the Help row is populated.
    assert.ok(document.getElementById("helpBtns").innerHTML.length > 0, "help buttons built at load");
    // Nav built at load.
    assert.ok((document.getElementById("nav").children || []).length >= 11, "nav buttons built at load");
    // Signed-out refreshDash ran without throwing: placeholders rendered.
    assert.ok(document.getElementById("stats").innerHTML.includes("Sign in"), "signed-out stats placeholder");
    console.log("UI EXEC OK");
  } catch (e) {
    console.error("UI EXEC FAIL:", e.message);
    process.exit(1);
  }
}, 100);
"""


class UiExecTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_guided_functions_are_top_level_and_run_at_load(self):
        import tempfile
        script = main_script()
        # The guided functions must be top-level: if they were trapped
        # inside resetTheme again, `typeof setUiMode` below would be
        # undefined (function declarations inside a function body do
        # not leak to the enclosing scope).
        harness = STUB + "\n" + script + "\n" + CHECKS
        path = os.path.join(tempfile.mkdtemp(), "ui_harness.js")
        with open(path, "w", encoding="utf-8") as f:
            f.write(harness)
        proc = subprocess.run(["node", "--check", path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = subprocess.run(["node", path], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("UI EXEC OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
