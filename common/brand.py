"""Succezo brand identity — one source of truth, blended into the code
rather than bolted on as a separate entity.

The brand is FIXED by the product owner: there is no branding
customization (no custom logo, name, or brand colour override). What
users CAN customize is the interface around it: theme mode, accent,
density and motion (see docs/BRAND_THEME.md and the UI theme bar).
This module is what the server, the UI, the wizard and the docs all
read, so the name, version and palette can never drift apart between
layers.

* ``BRAND`` / ``PRODUCT`` / ``VERSION`` — shown in the UI header and
  footer, the /health response, the server banner and the Server
  HTTP header (``SuccezoRAG/1.23``).
* ``PALETTE`` — the three strong accent options. Navy blue is the
  default; peacock green and sunrise deep orange are the alternatives.
  Gold is the constant luxury line: it never changes with the accent,
  so the Succezo identity stays recognizable in every theme.
* ``THEME_DEFAULTS`` — the out-of-the-box interface: dark mode,
  navy accent, comfortable density, motion on. A visitor with no saved
  preference gets exactly this; a saved preference (localStorage
  ``succezo_theme``) overrides it per browser.
"""
from __future__ import annotations

BRAND = "Succezo"
PRODUCT = "Succezo Enterprise RAG OS"
VERSION = "1.23"
TAGLINE = "Unlock the future of success"
SERVER_HEADER = f"SuccezoRAG/{VERSION}"

# Accent palettes: deep (header gradient start), main (buttons, links,
# focus), bright (gradient end, highlights). Gold is brand-constant.
PALETTE = {
    "navy": {
        "deep": "#04122e", "main": "#1463c8", "bright": "#3b82f6",
        "soft": "#1d4ed8",
    },
    "peacock": {
        "deep": "#03281f", "main": "#0e7c6b", "bright": "#14b89a",
        "soft": "#0f766e",
    },
    "sunrise": {
        "deep": "#2b0f02", "main": "#e85d04", "bright": "#f48c06",
        "soft": "#ea580c",
    },
}
GOLD = "#e8b84b"
GOLD_SOFT = "#f5d67a"
ACCENTS = tuple(PALETTE.keys())
DEFAULT_ACCENT = "navy"

THEME_MODES = ("dark", "light", "system")
THEME_DEFAULTS = {
    "mode": "dark",        # dark is the default; light + system are choices
    "accent": DEFAULT_ACCENT,
    "density": "comfortable",  # or "compact"
    "motion": "on",           # or "reduced"
}
THEME_STORAGE_KEY = "succezo_theme"


def banner():
    """One-line startup banner (no secrets, safe to log)."""
    return f"{PRODUCT} v{VERSION} — {TAGLINE} — by {BRAND}"
