"""Brand + theme regressions (v1.23).

Pins the Succezo identity contract and the theme system contract:
* common/brand.py is the single source of truth: name, product,
  version 1.23, three accents, dark default, gold constant.
* The UI carries the brand (title, header, footer, version pill) and
  the full theme controls (mode/accent/density/motion), persists them
  under localStorage key "succezo_theme", applies them before paint,
  and honours prefers-color-scheme (system) and prefers-reduced-motion.
* No pre-existing UI element id was lost in the restyle (a restyle
  must never break functionality by renaming ids).
"""
import os, re, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

UI_PATH = os.path.join(os.path.dirname(__file__), "..", "api", "ui.html")


def ui_text():
    with open(UI_PATH, encoding="utf-8") as f:
        return f.read()


class BrandModuleTests(unittest.TestCase):
    def test_brand_constants(self):
        from common.brand import (BRAND, PRODUCT, VERSION, SERVER_HEADER,
                                  PALETTE, ACCENTS, GOLD, THEME_DEFAULTS,
                                  THEME_MODES, THEME_STORAGE_KEY, banner)
        self.assertEqual(BRAND, "Succezo")
        self.assertEqual(PRODUCT, "Succezo Enterprise RAG OS")
        self.assertEqual(VERSION, "1.23")
        self.assertEqual(SERVER_HEADER, "SuccezoRAG/1.23")
        self.assertEqual(tuple(sorted(ACCENTS)), ("navy", "peacock", "sunrise"))
        for accent in ACCENTS:
            for key in ("deep", "main", "bright", "soft"):
                self.assertRegex(PALETTE[accent][key], r"^#[0-9a-f]{6}$")
        self.assertEqual(GOLD, "#e8b84b")
        self.assertEqual(THEME_DEFAULTS["mode"], "dark")
        self.assertEqual(THEME_DEFAULTS["accent"], "navy")
        self.assertIn("dark", THEME_MODES)
        self.assertIn("system", THEME_MODES)
        self.assertEqual(THEME_STORAGE_KEY, "succezo_theme")
        self.assertIn("Succezo Enterprise RAG OS v1.23", banner())
        self.assertIn("Succezo", banner())


class ThemeUiTests(unittest.TestCase):
    def test_brand_present_in_ui(self):
        html = ui_text()
        self.assertIn("<title>Succezo Enterprise RAG OS v1.23</title>", html)
        self.assertIn("succezo-logo.png", html)
        self.assertIn("v1.23", html)
        self.assertIn("Built by <b>Succezo</b>", html)

    def test_theme_controls_present(self):
        html = ui_text()
        for frag in ('id="themeMode"', 'id="themeDensity"', 'id="themeMotion"',
                     'data-accent-btn="navy"', 'data-accent-btn="peacock"',
                     'data-accent-btn="sunrise"', 'succezo_theme',
                     'setThemePatch', 'resetTheme', 'applyTheme'):
            self.assertIn(frag, html)

    def test_theme_css_contract(self):
        html = ui_text()
        # Dark is the :root default (no explicit selector needed); light
        # and system are explicit overrides. The JS default is 'dark'.
        for frag in ('data-theme="light"', 'data-theme="system"',
                     'data-accent="peacock"', 'data-accent="sunrise"',
                     'prefers-color-scheme', 'prefers-reduced-motion',
                     'data-density="compact"', 'data-motion="reduced"',
                     '--gold', '--accent', '--card', '--ink',
                     "--bg:#0a1224", "||'dark'"):
            self.assertIn(frag, html)

    def test_no_preexisting_ids_lost(self):
        html = ui_text()
        for eid in ("loginUser", "loginPass", "q", "engine", "profile", "stats",
                    "recentDocs", "toast", "nav", "healthTxt", "who",
                    "themeMode", "themeDensity", "themeMotion"):
            self.assertIn(f'id="{eid}"', html)

    def test_head_script_applies_theme_before_paint(self):
        html = ui_text()
        head = html.split("</head>")[0]
        self.assertIn("succezo_theme", head)
        self.assertIn("dataset.theme", head)


if __name__ == "__main__":
    unittest.main()
