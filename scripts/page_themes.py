"""Shared colour themes for the index and reader pages.

The player (``player/index.html``) grew a theme picker first; the index and
reader now offer the same five themes so one choice follows the reader
across all three pages. The choice is stored under the player's existing
``rss-player-theme`` localStorage key -- deliberately the same key, so
picking Catppuccin in the player and opening the reader does not ask again.
Catppuccin Mocha is the default on a first visit, whatever the system
scheme says; a stored choice wins, and a bogus stored value falls back to
Catppuccin. Light is the pages' original cream palette.

Both generators embed the same blocks from here -- the early head script,
the ``data-theme`` palettes, the picker markup and its wiring -- so the
three pages cannot drift apart. The palettes map onto the CSS variables
the index and reader already use (plus a few button/badge text colours
that used to be hard-coded white, which fails on Catppuccin's mauve).
Every text/background pair is held to WCAG AA by tests/test_page_themes.py.
"""

from __future__ import annotations

THEME_NAMES = ("catppuccin", "dark", "midnight", "slate", "light")
DEFAULT_THEME = "catppuccin"
STORAGE_KEY = "rss-player-theme"

# One palette per theme, keyed by the CSS variables the index and reader
# share. Values follow the player's themes: Dark a step darker than the
# old chrome, Midnight near-black for OLED, Slate blue-grey, Catppuccin
# Mocha, Light the original cream.
THEMES: dict[str, dict[str, str]] = {
    "catppuccin": {
        "color-scheme": "dark",
        "--bg": "#1e1e2e", "--panel": "#181825", "--text": "#cdd6f4",
        "--muted": "#a6adc8", "--line": "#313244", "--accent": "#cba6f7",
        "--accent-soft": "#313244", "--ok": "#a6e3a1", "--ok-bg": "#1e2e24",
        "--warn": "#f9e2af", "--warn-bg": "#2e2a1e", "--error": "#f38ba8",
        "--error-bg": "#2e1e24", "--info": "#89b4fa", "--info-bg": "#1e2638",
        "--glow": "#232334", "--bg-top": "#181825", "--bg-bottom": "#11111b",
        "--focus": "#89b4fa", "--btn-accent": "#cba6f7",
        "--btn-accent-hover": "#b4befe", "--btn-opml": "#f9e2af",
        "--btn-opml-hover": "#fab387", "--btn-player": "#89b4fa",
        "--btn-player-hover": "#74c7ec", "--btn-text": "#11111b",
        "--active": "#45475a", "--active-text": "#cdd6f4",
        "--unread": "#f38ba8", "--unread-text": "#11111b",
    },
    "dark": {
        "color-scheme": "dark",
        "--bg": "#0a0a0a", "--panel": "#121212", "--text": "#f5f5f5",
        "--muted": "#a8a8a8", "--line": "#2b2b2b", "--accent": "#c4b5fd",
        "--accent-soft": "#1d1d1d", "--ok": "#7fd6a4", "--ok-bg": "#123324",
        "--warn": "#f5c26b", "--warn-bg": "#33270e", "--error": "#ff9d9d",
        "--error-bg": "#331616", "--info": "#8ecdf0", "--info-bg": "#122c3d",
        "--glow": "#1d1d1d", "--bg-top": "#121212", "--bg-bottom": "#050505",
        "--focus": "#c4b5fd", "--btn-accent": "#6600cc",
        "--btn-accent-hover": "#7c1ae0", "--btn-opml": "#8a6408",
        "--btn-opml-hover": "#75550a", "--btn-player": "#5b21b6",
        "--btn-player-hover": "#6d28d9", "--btn-text": "#ffffff",
        "--active": "#2b2b2b", "--active-text": "#ffffff",
        "--unread": "#ff8585", "--unread-text": "#2b0d0d",
    },
    "midnight": {
        "color-scheme": "dark",
        "--bg": "#000000", "--panel": "#0a0a0a", "--text": "#f5f5f5",
        "--muted": "#9a9a9a", "--line": "#222222", "--accent": "#c4b5fd",
        "--accent-soft": "#141414", "--ok": "#7fd6a4", "--ok-bg": "#0d2417",
        "--warn": "#f5c26b", "--warn-bg": "#2a2008", "--error": "#ff9d9d",
        "--error-bg": "#2a1010", "--info": "#8ecdf0", "--info-bg": "#0d2231",
        "--glow": "#141414", "--bg-top": "#050505", "--bg-bottom": "#000000",
        "--focus": "#c4b5fd", "--btn-accent": "#5b21b6",
        "--btn-accent-hover": "#6d28d9", "--btn-opml": "#8a6408",
        "--btn-opml-hover": "#75550a", "--btn-player": "#5b21b6",
        "--btn-player-hover": "#6d28d9", "--btn-text": "#ffffff",
        "--active": "#1a1a1a", "--active-text": "#ffffff",
        "--unread": "#ff8585", "--unread-text": "#2b0d0d",
    },
    "slate": {
        "color-scheme": "dark",
        "--bg": "#0f172a", "--panel": "#111c2e", "--text": "#f1f5f9",
        "--muted": "#a8b8cc", "--line": "#334155", "--accent": "#93c5fd",
        "--accent-soft": "#1e293b", "--ok": "#86efac", "--ok-bg": "#12291c",
        "--warn": "#fcd34d", "--warn-bg": "#2e2410", "--error": "#fca5a5",
        "--error-bg": "#331a1a", "--info": "#7dd3fc", "--info-bg": "#122a3a",
        "--glow": "#16233c", "--bg-top": "#1e293b", "--bg-bottom": "#0f172a",
        "--focus": "#93c5fd", "--btn-accent": "#2563eb",
        "--btn-accent-hover": "#1d4ed8", "--btn-opml": "#92600a",
        "--btn-opml-hover": "#7c5008", "--btn-player": "#6d28d9",
        "--btn-player-hover": "#5b21b6", "--btn-text": "#ffffff",
        "--active": "#1d4ed8", "--active-text": "#ffffff",
        "--unread": "#fca5a5", "--unread-text": "#450a0a",
    },
    "light": {
        "color-scheme": "light",
        "--bg": "#f5f1e8", "--panel": "#fffaf0", "--text": "#1f2933",
        "--muted": "#52606d", "--line": "#d9cbb2", "--accent": "#9f3a16",
        "--accent-soft": "#f7d7c8", "--ok": "#1f6f43", "--ok-bg": "#d9f0e1",
        "--warn": "#8c4c00", "--warn-bg": "#fce6c9", "--error": "#a61b1b",
        "--error-bg": "#f5d0d0", "--info": "#0e5c8a", "--info-bg": "#d0e5f5",
        "--glow": "#fffdf6", "--bg-top": "#efe4d3", "--bg-bottom": "#f8f5ef",
        "--focus": "#0e5c8a", "--btn-accent": "#9f3a16",
        "--btn-accent-hover": "#7d2d10", "--btn-opml": "#8a6408",
        "--btn-opml-hover": "#6f5006", "--btn-player": "#5b21b6",
        "--btn-player-hover": "#4c1d95", "--btn-text": "#ffffff",
        "--active": "#1c6dd9", "--active-text": "#ffffff",
        "--unread": "#c92a2a", "--unread-text": "#ffffff",
    },
}

# Applied before first paint, so a stored choice never flashes the default.
# The allowlist is the picker; anything else in storage (an old build, a
# hand edit) falls back to Catppuccin, the default regardless of the
# system scheme. Same script the player carries.
THEME_HEAD_SCRIPT = """<script>
(function () {
  var themes = ["dark", "midnight", "slate", "catppuccin", "light"];
  var stored = null;
  try { stored = localStorage.getItem("rss-player-theme"); } catch (e) { /* storage unavailable */ }
  var theme = themes.indexOf(stored) >= 0 ? stored : "catppuccin";
  document.documentElement.dataset.theme = theme;
})();
</script>"""

# Picker markup, shared verbatim. Catppuccin first and selected: it is the
# default, and the wiring below syncs the select to a stored choice.
THEME_PICKER_HTML = """<label class="theme-picker" for="themeSelect">Theme
  <select id="themeSelect" title="Colour theme; remembered on this device and shared with the player">
    <option value="catppuccin" selected>Catppuccin</option>
    <option value="dark">Dark</option>
    <option value="midnight">Midnight</option>
    <option value="slate">Slate</option>
    <option value="light">Light</option>
  </select>
</label>"""

# Wiring for the picker. The theme itself is applied by the early head
# script; this only syncs the select and persists changes, so the value
# that reaches storage from here is always a real theme.
THEME_PICKER_JS = """(function () {
  var select = document.getElementById('themeSelect');
  if (!select) return;
  var current = document.documentElement.dataset.theme;
  if (current) select.value = current;
  select.addEventListener('change', function () {
    document.documentElement.dataset.theme = select.value;
    try { localStorage.setItem('rss-player-theme', select.value); } catch (e) { /* storage unavailable */ }
  });
})();"""

# Picker styling, shared; each page positions it where it fits.
THEME_PICKER_CSS = """.theme-picker {
  display: inline-flex; align-items: center; gap: 8px;
  font-size: 0.88rem; font-weight: 700; color: var(--muted);
}
.theme-picker select {
  min-height: 42px; padding: 8px 10px; font: inherit; font-weight: 400;
  color: var(--text); background: var(--bg);
  border: 1px solid var(--line); border-radius: 8px; cursor: pointer;
}
.theme-picker select:focus-visible { outline: 3px solid var(--focus); outline-offset: 2px; }"""


def theme_css(indent: str = "") -> str:
    """The data-theme palettes as CSS, one block per theme.

    ``:root`` without a data-theme (no JS) gets the Catppuccin default,
    matching the early script's fallback.
    """
    blocks = []
    for name in THEME_NAMES:
        palette = THEMES[name]
        selector = (
            ':root, :root[data-theme="catppuccin"]'
            if name == DEFAULT_THEME
            else f':root[data-theme="{name}"]'
        )
        decls = " ".join(f"{key}: {value};" for key, value in palette.items())
        blocks.append(f"{indent}{selector} {{ {decls} }}")
    return "\n".join(blocks)
