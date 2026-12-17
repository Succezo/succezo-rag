# Succezo brand & theme — v1.23

## Brand: fixed, and blended in (not bolted on)

The brand is **Succezo**, and it is not customizable. That rule lives in
one place — `common/brand.py` — and everything else reads from it, so
the identity can never drift between layers:

| Layer | Where Succezo appears |
|---|---|
| UI | Title, header wordmark + logo (`static/succezo-logo.png`), footer, version pill, theme bar |
| API | `GET /api/v1/health` → `brand`, `product`, `product_version` (the config-schema `version` field is unchanged for compatibility) |
| HTTP | `Server` header: `SuccezoRAG/1.23` |
| Startup | Console banner: `Succezo Enterprise RAG OS v1.23 — Unlock the future of success — by Succezo` |
| Deploy | `scripts/setup.py` prints the same banner before asking anything |
| Docs | README title, this document |

Gold (`#e8b84b`) is the constant luxury line: it never changes with
the theme or accent, so the product stays recognizable in every
configuration. There is deliberately no brand-customization setting in
the Admin tab — behaviour and interface are customizable, identity is
not.

## Theme: fully customizable around the brand

The appearance bar under the header (visible on every tab) controls:

| Control | Options | Default |
|---|---|---|
| Theme mode | Dark, Light, System (follows the OS `prefers-color-scheme`) | **Dark** |
| Accent | Navy blue, Peacock green, Sunrise deep orange | **Navy blue** |
| Density | Comfortable, Compact | Comfortable |
| Motion | Motion on, Reduced | Motion on |

Choices persist per browser in `localStorage` key `succezo_theme`, and
a tiny script in `<head>` applies them before first paint, so there is
no flash of the wrong theme. "Reset to Succezo default" clears the
saved choice and returns to dark + navy. The OS-level
`prefers-reduced-motion` setting is honoured as well — it disables
animation even if the motion control is on.

## Contrast & isolation (why it reads as premium, not just dark)

* **Text isolation:** body text, muted text and headings use separate
  steps of the same scale, and every theme was checked for contrast
  between text and its own surface (not against a single global
  background): dark surfaces use near-white ink on deep navy-black;
  light surfaces use deep navy ink on white.
* **Element isolation:** cards sit on a second surface tone with a
  visible border and a real shadow (deeper in dark mode, softer in
  light mode), so a card never melts into the page behind it. Results
  carry a gold left rule; inputs sit on their own surface tone.
* **Focus isolation:** every interactive element gets a 3px accent
  focus ring with offset — visible in all three accents, both modes.
* **Motion, used sparingly:** cards rise on entry, tabs fade-slide,
  buttons lift on hover, the header gradient drifts slowly, toasts
  slide in, the health dot pulses. Nothing loops aggressively, and
  nothing moves when motion is reduced.

## Changing the defaults (for a future build)

Edit `common/brand.py`: `THEME_DEFAULTS` (mode/accent/density/motion),
`PALETTE` (accent colours) and `VERSION`. The UI head script falls
back to those same defaults when nothing is saved. Do not edit the
brand name, product name or gold line without a product decision —
those are identity, not theme.
