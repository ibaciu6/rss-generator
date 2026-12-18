#!/usr/bin/env python3
"""Local Inoreader-style reader for reviewing the generated RSS feeds.

Serves a single-page web UI on localhost that reads feeds/*.xml directly (no
TMDB key, no network scraping, no CI dependency) and groups feeds in folders
the same way Inoreader shows them (Movies / Episodes / Torrents).

Run:
    scripts/local_reader.py [PORT]
    scripts/start_reader.sh     # preferred entry point (background + verify)
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import yaml

try:
    from scripts.page_themes import (
        THEME_HEAD_SCRIPT,
        THEME_PICKER_CSS,
        THEME_PICKER_HTML,
        THEME_PICKER_JS,
        theme_css,
    )
except ImportError:  # run as scripts/local_reader.py, scripts/ is sys.path[0]
    from page_themes import (  # type: ignore[no-redef]
        THEME_HEAD_SCRIPT,
        THEME_PICKER_CSS,
        THEME_PICKER_HTML,
        THEME_PICKER_JS,
        theme_css,
    )

REPO_ROOT = Path(__file__).resolve().parent.parent
FEEDS_DIR = REPO_ROOT / "feeds"
CONFIG_FILE = REPO_ROOT / "config" / "sites.yaml"
# The generated feed index, served so the reader's "back" link resolves here the
# way it does on Pages. Gitignored and absent until generate_index.py has run.
INDEX_FILE = REPO_ROOT / "index.html"

# Sentinels delimiting the data layer inside HTML_PAGE. scripts/generate_reader.py
# replaces the text between them to build the static GitHub Pages reader; both
# ends must be exact substrings of the page for that swap to be possible, and
# neither may appear anywhere else.
# Both sentinels are *closed* comments on purpose. An unterminated "/* BEGIN"
# would be closed by the first "*/" inside the adapter it marks, commenting out
# the whole data layer -- which parses as valid JS and fails only at runtime.
ADAPTER_BEGIN = "/* ADAPTER:BEGIN */"
ADAPTER_END = "/* ADAPTER:END */"

FOLDER_BY_CAT_LANG = {
    ("movies", "ro"): "Movies",
    ("movies", "en"): "Movies",
    ("episodes", "en"): "Episodes",
    ("episodes", "ro"): "Episodes",
    ("updates", "ro"): "Episodes",
    ("releases", "en"): "Torrents",
    ("releases", "ro"): "Torrents",
    ("torrents", "en"): "Torrents",
    ("torrents", "ro"): "Torrents",
    ("cyber", "en"): "Cyber",
    ("cyber", "ro"): "Cyber",
    ("tech", "en"): "Tech",
    ("tech", "ro"): "Tech",
    ("news", "en"): "News",
    ("news", "ro"): "News",
    ("economy", "en"): "Economy",
    ("economy", "ro"): "Economy",
    ("blogs", "en"): "Blogs",
    ("blogs", "ro"): "Blogs",
    ("local", "en"): "Local",
    ("local", "ro"): "Local",
    ("education", "en"): "Education",
    ("education", "ro"): "Education",
    ("other", "en"): "Other",
    ("other", "ro"): "Other",
    ("series", "en"): "Series",
    ("series", "ro"): "Series",
}
FOLDER_FALLBACK = "Other"

def _folder_from_filename(file_name: str) -> str:
    """Infer a folder for orphan feeds (not in config) from their file name."""
    lower = file_name.lower()
    if "episod" in lower or "seriale" in lower or "tv" in file_name:
        return "Episodes"
    if "movies" in lower or "filme" in lower or "film" in lower:
        return "Movies"
    return FOLDER_FALLBACK


# The config is read once per feed, so it is cached and invalidated on the
# file's own mtime/size. Re-parsing the ~3k-line sites.yaml for all 73 feeds
# cost 4.4s on every page load - enough to make the reader feel frozen.
_SITE_NAMES_CACHE: tuple[int, int, dict[str, tuple[str, str]]] = (0, 0, {})


def _load_site_names() -> dict[str, tuple[str, str]]:
    """Map feed_file -> (display_name, folder_name)."""
    global _SITE_NAMES_CACHE
    st = CONFIG_FILE.stat()
    if _SITE_NAMES_CACHE[:2] == (st.st_mtime_ns, st.st_size):
        return _SITE_NAMES_CACHE[2]

    out: dict[str, tuple[str, str]] = {}
    try:
        data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return out
    for site in (data.get("sites") or {}).values():
        feed_file = site.get("feed_file")
        if not feed_file:
            continue
        cat = site.get("category", "").lower()
        lang = site.get("language", "").lower()
        folder = FOLDER_BY_CAT_LANG.get((cat, lang), FOLDER_FALLBACK)
        out[feed_file] = (site.get("display_name") or feed_file, folder)
    _SITE_NAMES_CACHE = (st.st_mtime_ns, st.st_size, out)
    return out


def _feed_date(raw: str) -> str:
    try:
        dt = parsedate_to_datetime(raw.strip())
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


# A ceiling on what we hand to the XML parser. These files are built from
# third-party HTML, so a nested entity declaration is the one input here that
# could cost memory rather than merely render oddly. ElementTree does not fetch
# external entities, but the cap costs nothing.
#
# The number sits far above any real feed -- the largest is ~2.5 MB, so this is
# ~100x headroom -- because the cap's failure mode is quiet: an oversized feed
# is reported as an empty one, indistinguishable from a dead source. It should
# only ever trip on something absurd, and it says so on stderr rather than
# pretending the feed is empty.
MAX_FEED_BYTES = 256 * 1024 * 1024


def parse_feed(path: Path, *, with_items: bool = True) -> dict:
    site_names = _load_site_names()
    display_name, folder = site_names.get(
        path.name, (path.stem.replace("-", " ").title(), _folder_from_filename(path.name))
    )
    items: list[dict] = []
    feed_title, feed_link, feed_desc = display_name, "", ""
    # Bound before the try, not inside it: a feed that fails to parse falls
    # through to the return, and an unbound local there raises
    # UnboundLocalError instead of reporting the feed as empty.
    item_count = 0
    try:
        size = path.stat().st_size
        if size > MAX_FEED_BYTES:
            print(
                f"WARN  {path.name} is {size} bytes, over the reader's "
                f"{MAX_FEED_BYTES}-byte cap; showing it as empty. Raise "
                "MAX_FEED_BYTES in scripts/local_reader.py if the feed really "
                "is that large.",
                file=sys.stderr,
            )
            raise ValueError("feed over the size cap")
        root = ET.parse(path).getroot()
        channel = root.find("channel")
        if channel is None:
            channel = root
        for tag in ("title", "link", "description"):
            el = channel.find(tag)
            if el is not None and el.text:
                if tag == "title":
                    feed_title = el.text.strip()
                elif tag == "link":
                    feed_link = el.text.strip()
                else:
                    feed_desc = el.text.strip()
        for item in channel.findall("item"):
            if not with_items:
                # The TOC only needs a count. Skipping the per-item work matters:
                # 1208 items across 73 feeds, one body 471KB, ~2s per page load.
                item_count += 1
                continue

            def _txt(name: str, _item=item) -> str:
                el = _item.find(name)
                return el.text.strip() if el is not None and el.text else ""

            guid = _txt("guid") or _txt("link")
            desc = _txt("description")
            enc = item.find("{http://purl.org/rss/1.0/modules/content/}encoded")
            if enc is not None and enc.text:
                desc = enc.text.strip()
            items.append(
                {
                    "title": _txt("title"),
                    "link": _txt("link"),
                    "date": _feed_date(_txt("pubDate")),
                    "guid": guid,
                    "desc_html": desc,
                    "snippet": plain_text(desc),
                    "tags": extract_tags(desc),
                }
            )
    except Exception:
        pass
    return {
        "file": path.name,
        "name": display_name,
        "folder": folder,
        "title": feed_title,
        "link": feed_link,
        "description": feed_desc,
        "items": items,
        "item_count": item_count or len(items),
    }


def extract_tags(desc_html: str) -> list[str]:
    """Pull visible <b>-bold link labels (e.g. 'Trailer', 'IMDb') like Inoreader's short-links row."""
    tags = []
    for match in re.findall(r"<b[^>]*>(.*?)</b>", desc_html, re.S | re.I):
        label = html.unescape(re.sub(r"<[^>]+>", "", match)).strip()
        if label and label not in tags:
            tags.append(label)
    return tags


def plain_text(desc_html: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", desc_html))
    return " ".join(text.split())


def iter_feed_files() -> list[Path]:
    return sorted(FEEDS_DIR.glob("*.xml"))


def _resolve_feed_path(feed_file: str) -> Path | None:
    """The feed named by `feed_file`, or None if it is not one of ours.

    An allowlist rather than a sanitised join. `?feed=` is the only thing that
    decides which file this server opens, and the name arrives off the query
    string, so the honest way to be safe is to never build a path from it: the
    candidate is matched against the files that really are in `feeds/`, and
    anything else is simply not found.

    A name that *did* join onto FEEDS_DIR would need a defence -- no separator,
    and containment by whole path component rather than by string prefix, since
    `str(path).startswith(str(FEEDS_DIR))` is satisfied by a sibling directory
    `FEEDS_DIR + "-evil"`. Both checks existed here and both are now
    unnecessary, because there is no join left to defend.
    """
    if not feed_file or Path(feed_file).name != feed_file:
        return None
    for path in iter_feed_files():
        if path.name == feed_file:
            return path
    return None


def feed_token(path: Path) -> str:
    """Cheap change stamp for a feed file, used to invalidate read state.

    ``mtime_ns`` + ``size`` rather than a content hash: this runs on every
    ``api?list`` call for all configured feeds, and ``stat`` is O(1) where hashing a
    few MB of embedded article bodies is not. The only cost of the imprecision
    is that a rewrite producing byte-identical output still resets that feed's
    read state - which is the documented behaviour anyway.
    """
    try:
        st = path.stat()
    except OSError:
        return "missing"
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


def build_toc() -> list[dict]:
    """Table of contents for the sidebar. Every field here is cheap on purpose:
    the TOC drives every page load and every refresh, and it used to parse the
    full body of all 1208 items (~6.5s) plus re-read sites.yaml per feed."""
    toc: dict[str, list[dict]] = {}
    for path in iter_feed_files():
        feed = parse_feed(path, with_items=False)
        toc.setdefault(feed["folder"], []).append(
            {
                "file": feed["file"],
                "name": feed["name"],
                "title": feed["title"],
                "unread_count": feed["item_count"],
                "item_count": feed["item_count"],
                "token": feed_token(path),
            }
        )
    return [
        {"folder": folder, "feeds": feeds}
        for folder, feeds in sorted(toc.items(), key=lambda kv: kv[0])
    ]


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="Read the generated RSS feeds: browse folders, search articles and keep track of what is unread.">
<meta name="color-scheme" content="light dark">
<meta name="referrer" content="no-referrer">
<title>Feed Reader</title>
__THEME_HEAD_SCRIPT__
<style>
  /* Same five themes as the player/index (scripts/page_themes.py),
     Catppuccin default; the choice is shared via localStorage. */
__THEME_CSS__
__THEME_PICKER_CSS__
  :root { --sidebar-w: 260px; --panel-w: 46%; --head-h: 48px; }
  .sidebar-foot { padding: 10px 16px; border-top: 1px solid var(--line); }
  .sidebar-foot .theme-picker { font-size: 0.8rem; }
  .sidebar-foot .theme-picker select { min-height: 36px; padding: 5px 8px; }
  /* Article HTML often carries the source site's dark-on-white inline
     colours; on a dark panel that is black text on near-black. Every
     theme but Light is dark, so the override keys off that. */
  :root:not([data-theme="light"]) .panel-desc :is(p, div, span, li, td, th, h1, h2, h3, h4) {
    color: inherit !important; background-color: transparent !important;
  }
  .visually-hidden { position: absolute; width: 1px; height: 1px; margin: -1px; padding: 0; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; border: 0; }
  button:focus-visible, input:focus-visible, a:focus-visible, select:focus-visible, .art:focus-visible {
    outline: 3px solid var(--focus); outline-offset: -1px;
  }
  @media (prefers-reduced-motion: reduce) {
    * { transition: none !important; }
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; font-family: Helvetica, Arial, sans-serif;
    background: var(--bg); color: var(--text);
    display: flex; height: 100vh; overflow: hidden;
  }
  aside {
    /* flex-basis (not width) is what JS drives, so the column really resizes.
       max-width is only a backstop; it must stay looser than the JS clamp or
       the two rules fight and the handle detaches from the pointer. */
    flex: 0 0 var(--sidebar-w); width: var(--sidebar-w);
    min-width: 180px; max-width: 90vw;
    background: var(--panel); border-right: 1px solid var(--line);
    display: flex; flex-direction: column; overflow: hidden;
  }
  /* Drag handle between the sidebar and the article pane. It is a real flex
     item (normal flow) so it always sits exactly on the column delimiter. */
  .gutter {
    flex: 0 0 7px; position: relative; cursor: col-resize;
    background: transparent; touch-action: none; z-index: 5;
  }
  .gutter::after {
    content: ''; position: absolute; inset: 0 2px;
    background: var(--line); opacity: 0.55;
    transition: opacity 0.12s, background 0.12s;
  }
  .gutter:hover::after, .gutter.active::after { opacity: 1; background: var(--accent); }
  .gutter:focus-visible { outline: 2px solid var(--accent); outline-offset: -1px; }
  body.resizing, body.resizing * { cursor: col-resize !important; user-select: none !important; }
  body.resizing iframe, body.resizing video { pointer-events: none; }
  /* The sidebar header and the toolbar are one visual band: identical height,
     identical padding rhythm, identical bottom rule, so nothing drifts. The
     band's own padding still matches; the title's left edge no longer lines up
     with the feed tree below it, because the back link now owns that margin. */
  .brand {
    height: var(--head-h); flex: 0 0 var(--head-h); padding: 0 16px;
    border-bottom: 1px solid var(--line);
    display: flex; flex-direction: row; align-items: center; gap: 10px; overflow: hidden;
  }
  /* min-width: 0 so the title truncates instead of refusing to shrink. The
     header's height is fixed, so a title that wrapped would be clipped rather
     than grow the band. At the 180px sidebar minimum -- the width the gutter
     clamp allows -- "Feed Reader" is ellipsised here; that is the trade for
     keeping the row on one line, and it is the same trade .sub already made. */
  .brand-text { min-width: 0; }
  .brand h1 {
    margin: 0; font-size: 1.02rem; line-height: 1.25; font-family: Georgia, serif;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .brand .sub { font-size: 0.72rem; line-height: 1.25; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  /* The way back to the feed index. It lives in the header, not the toolbar,
     because the toolbar is `flex-wrap: nowrap; overflow: hidden`: a fifth
     control there is silently clipped on a narrow window and takes "Refresh
     feeds" down with it. Hover reuses .btn's idiom rather than a new colour. */
  .back {
    flex: 0 0 auto; display: inline-flex; align-items: center;
    padding: 4px 9px; font-size: 0.72rem; font-weight: 700; white-space: nowrap;
    color: var(--accent); text-decoration: none;
    background: var(--accent-soft); border: 1px solid var(--line); border-radius: 999px;
  }
  .back:hover { border-color: var(--accent); }
  .back:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }  #feed-tree { flex: 1; overflow-y: auto; padding: 4px 6px 12px; }
  .folder { margin-top: 6px; }
  .folder-toggle {
    display: flex; align-items: center; gap: 4px; width: 100%;
    padding: 6px 8px; font-size: 0.8rem; font-weight: 700;
    text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted);
    background: transparent; border: none; cursor: pointer; border-radius: 6px;
    font-family: inherit;
  }
  .folder-toggle:hover { background: var(--accent-soft); }
  .folder-toggle .caret { width: 12px; transition: transform 0.12s; }
  .folder-toggle .folder-count { margin-left: auto; font-weight: 400; opacity: 0.7; }
  /* Category-level "mark all as read", right of the unread count, same rules
     as the per-feed checkmark so the two gestures read as one. Like the feed
     one it only exists when the folder has something unread, and its click
     must be stopped or the folder would collapse under the cursor. */
  .folder-toggle .mark-read {
    margin-left: 4px; flex-shrink: 0; display: inline-flex; align-items: center;
    justify-content: center; min-width: 16px; height: 16px; border-radius: 9px;
    font-size: 0.78rem; line-height: 1; color: var(--muted); cursor: pointer;
  }
  .folder-toggle .mark-read:hover { background: var(--accent-soft); color: var(--accent); }
  .folder.collapsed .caret { transform: rotate(-90deg); }
  .folder.collapsed .feed-item { display: none; }
  .feed-item {
    display: flex; width: 100%; text-align: left; align-items: center; gap: 8px;
    padding: 5px 8px 5px 22px; font-size: 0.82rem; font-family: inherit;
    border: none; border-radius: 5px; background: transparent; color: var(--text);
    cursor: pointer; margin-bottom: 1px;
    white-space: nowrap; overflow: hidden;
  }
  .feed-item:hover { background: var(--accent-soft); }
  .feed-item.active { background: var(--active); color: var(--active-text); }
  .feed-item .unread {
    min-width: 16px; height: 16px; padding: 0 4px; font-size: 0.68rem; line-height: 16px;
    text-align: center; border-radius: 9px; background: var(--unread); color: var(--unread-text);
    flex-shrink: 0;
  }
  .feed-item.active .unread { background: rgba(255,255,255,0.25); }
  .feed-item .fname { overflow: hidden; text-overflow: ellipsis; }
  /* "Mark all as read" for one feed, pinned to the row's right edge. It is a
     quiet checkmark until pointed at, mirroring the inoreader gesture of
     clicking the count; the row's own click opens the feed, so the handler
     stops the event (see renderTree). Only feeds with something unread draw
     it -- there is nothing to mark otherwise, and an empty control would be
     a second thing to click on every row. */
  .feed-item .mark-read {
    margin-left: auto; flex-shrink: 0; display: inline-flex; align-items: center;
    justify-content: center; min-width: 16px; height: 16px; border-radius: 9px;
    font-size: 0.78rem; line-height: 1; color: var(--muted); cursor: pointer;
  }
  .feed-item .mark-read:hover { background: var(--accent-soft); color: var(--accent); }
  .feed-item.active .mark-read { color: rgba(255,255,255,0.75); }
  .feed-item.active .mark-read:hover { background: rgba(255,255,255,0.25); color: #fff; }
  .feed-item .dots { margin-left: auto; color: var(--text); flex-shrink: 0; letter-spacing: 1px; }
  .feed-item.active .dots { color: #fff; }

  main { flex: 1 1 0; display: flex; flex-direction: column; overflow: hidden; min-width: 0; }
  .toolbar {
    display: flex; align-items: center; gap: 12px; flex-wrap: nowrap; overflow: hidden;
    height: var(--head-h); flex: 0 0 var(--head-h);
    padding: 0 16px; border-bottom: 1px solid var(--line); background: var(--panel);
  }
  .seg { display: flex; border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
  .seg button {
    border: none; background: transparent; font-size: 0.78rem; padding: 5px 12px;
    cursor: pointer; font-family: inherit; color: var(--text);
  }
  .seg button.on { background: var(--btn-accent); color: var(--btn-text); font-weight: 700; }
  #search {
    flex: 1 1 auto; min-width: 0; max-width: 320px; font-size: 0.85rem;
    padding: 6px 10px; border: 1px solid var(--line); border-radius: 6px;
    background: var(--bg); color: var(--text); font-family: inherit;
  }
  input::placeholder { color: var(--muted); opacity: 1; }
  .toolbar .spacer { flex: 1 1 0; min-width: 0; }
  .btn {
    font-size: 0.78rem; padding: 5px 10px; border: 1px solid var(--line);
    border-radius: 6px; background: var(--bg); cursor: pointer; font-family: inherit; color: var(--text);
    white-space: nowrap; flex-shrink: 0;
  }
  .btn:hover { border-color: var(--accent); }

  #art-pane { flex: 1 1 auto; display: flex; overflow: hidden; min-height: 0; }
  #news { flex: 1 1 0; min-width: 200px; overflow-y: auto; padding: 10px 12px 20px; }
  #panel {
    /* flex: 0 0 var(--panel-w) — JS overrides --panel-w, never style.width.
       Backstop is looser than the JS reserve so JS is always the binding limit. */
    flex: 0 0 var(--panel-w); width: var(--panel-w);
    min-width: 300px; max-width: calc(100% - 210px);
    background: var(--panel); border-left: 1px solid var(--line);
    overflow-y: auto; padding: 16px;
  }
  .panel-empty { color: var(--muted); font-size: 0.9rem; text-align: center; padding: 48px 16px; }
  /* Narrow windows used to hide the panel outright, so tapping an article
     marked it read and showed nothing. The panel becomes a sheet over the
     list instead, and its close button is the way back. */
  @media (max-width: 860px) {
    #panel-gutter { display: none; }
    #panel { display: none; }
    #panel.open {
      display: block; position: fixed; inset: 0; z-index: 20;
      flex: none; width: auto; min-width: 0; max-width: none;
      border-left: none; box-shadow: 0 0 60px rgba(0, 0, 0, 0.35);
    }
    .panel-close { padding: 8px 14px; font-size: 0.85rem; }
  }
  @media (max-width: 640px) {
    /* A stored desktop sidebar width must not eat a phone: the list beside
       it is the point. The gutter still works above this width. */
    aside { flex-basis: 148px; width: 148px; min-width: 148px; }
    .brand { padding: 0 10px; gap: 6px; }
    .brand .sub { display: none; }
    .toolbar { padding: 8px 10px; gap: 8px; flex-wrap: wrap; height: auto; min-height: var(--head-h); flex-basis: auto; }
    .toolbar .spacer { display: none; }
    #search { max-width: none; order: 5; flex-basis: 100%; }
    .btn { padding: 6px 8px; }
    #news { min-width: 0; padding: 8px 8px 20px; }
    /* ID-scoped: these rules sit before the base .art/.feed-item rules in
       the sheet, so plain class selectors would lose on source order. */
    #news .art { padding: 10px 8px; }
    #news .art .title { white-space: normal; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
    #feed-tree .feed-item { padding-top: 8px; padding-bottom: 8px; }
    #feed-tree .folder-toggle { padding-top: 8px; padding-bottom: 8px; }
    .brand-text { display: none; }
  }

  .art {
    display: flex; gap: 10px; padding: 8px 10px; border-radius: 8px; cursor: pointer;
    border-bottom: 1px solid var(--line);
  }
  .art:hover { background: var(--accent-soft); }
  .art.selected { background: var(--accent-soft); }
  .art.dot { border-left: 3px solid var(--unread); }
  .art .bd { flex: 1; min-width: 0; }
  .art .title { font-size: 0.9rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .art.visited .title { color: var(--muted); }
  .empty, .loader { text-align: center; padding: 60px 20px; color: var(--muted); font-size: 0.9rem; }
  .error { padding: 30px; color: var(--unread); text-align: center; }

  .panel-title { font-size: 1.05rem; font-weight: 700; margin: 0 0 4px; font-family: Georgia, serif; }
  .panel-title a { color: var(--text); text-decoration: none; }
  .panel-close { float: right; border: 1px solid var(--line); background: var(--bg); border-radius: 6px; cursor: pointer; font-size: 0.75rem; padding: 3px 8px; }
  .panel-meta { font-size: 0.75rem; color: var(--muted); margin-bottom: 10px; }
  .panel-desc { font-size: 0.9rem; line-height: 1.55; overflow-wrap: anywhere; }
  .panel-desc img { max-width: 100%; max-height: 380px; width: auto; height: auto; object-fit: contain; display: block; border-radius: 6px; margin: 8px 0; }
  .panel-desc a { color: var(--accent); }
  .panel-desc :is(code, pre) { background: var(--accent-soft); color: var(--text); border-radius: 4px; }
  .panel-desc code { padding: 1px 5px; font-size: 0.85em; }
  .panel-desc pre { padding: 10px 12px; overflow-x: auto; }
  .panel-desc pre code { padding: 0; background: transparent; }
  .panel-desc table { border-collapse: collapse; max-width: 100%; }
  .panel-desc :is(th, td) { border: 1px solid var(--line); padding: 4px 8px; text-align: left; }
  .panel-desc figcaption { color: var(--muted); font-size: 0.8rem; margin-top: 4px; }
  /* The panel used to style only img and a, so every other box in the article
     kept the browser's default margins. Two of those defaults are wrong here:
     figure and blockquote both default to `1em 40px`, which indented every
     image and every pull-quote 40px into a ~534px column -- 469 figures across
     18 feeds and 91 blockquotes across 13. Sites also mark images
     `aligncenter` (191 occurrences) and nothing honoured it, so a 300px photo
     the author had centred rendered flush left: 40px of dead space beside it
     and ~190px on the other side, which is what reads as "blank space around
     some images". Normalise the horizontal insets to zero, keep a vertical
     rhythm, and honour the alignment the site asked for.

     Vertical spacing is set on the figure rather than the image, so a bare
     <img> and an image inside a <figure> get the same breathing room instead
     of the two margins stacking into a visible band. */
  .panel-desc :is(figure, blockquote) { margin: 12px 0; }
  /* Clamp wrappers the site gave an explicit pixel width.

     WordPress puts a full-width image in `<div class="wp-caption"
     style="width: 1642px">`, sized for the page it laid out on. The panel is
     ~534px, so the block overflows it: measured on securelist, the image
     rendered 671px past the panel's left edge and 437px past its right.
     Constraining the <img> cannot fix this -- `max-width: 100%` resolves
     against the wrapper, which is the 1642px one, and the 300px image sits
     comfortably inside it. The width has to be clamped on the wrapper. */
  .panel-desc :is(.wp-caption, .wp-block-image, figure) { max-width: 100%; }
  .panel-desc [style*="width"] { max-width: 100%; }
  .panel-desc blockquote { border-left: 3px solid var(--accent-soft); padding-left: 12px; }
  .panel-desc figure :is(img, a) { margin-top: 0; margin-bottom: 0; }
  .panel-desc figure > a { display: block; }
  /* Honour the alignment the site asked for. A block-level image ignores
     text-align, so alignment has to be done with auto margins -- and the
     explicit alignleft/alignright rules are written last, because WordPress
     also lets those beat the centring its own .wp-block-image applies. A bare
     <figure> with no class stays left-aligned, which is the browser default
     and what the site meant. */
  .panel-desc :is(figure.aligncenter, figure.wp-block-image, div.wp-block-image, .aligncenter) { text-align: center; }
  .panel-desc :is(figure.aligncenter, figure.wp-block-image, div.wp-block-image, .aligncenter) :is(img, a) { margin-left: auto; margin-right: auto; }
  .panel-desc :is(figure.alignleft, .alignleft) { text-align: left; }
  .panel-desc :is(figure.alignleft, .alignleft) :is(img, a) { margin-left: 0; margin-right: 0; }
  .panel-desc :is(figure.alignright, .alignright) { text-align: right; }
  .panel-desc :is(figure.alignright, .alignright) :is(img, a) { margin-left: auto; margin-right: 0; }
  #gen-note { font-size: 0.75rem; color: var(--muted); opacity: 0; transition: opacity .25s; white-space: nowrap; }
  #gen-note.show { opacity: 1; }
</style>
</head>
<body>
<aside id="sidebar" aria-label="Feed folders">
  <div class="brand">
    <a class="back" href="index.html" title="Back to the feed index"><span aria-hidden="true">&#8592;</span> Feeds</a>
    <div class="brand-text">
      <h1>Feed Reader</h1>
      <div class="sub" id="aside-sub">loading…</div>
    </div>
  </div>
  <nav id="feed-tree" aria-label="Feeds"></nav>
  <div class="sidebar-foot">__THEME_PICKER_HTML__</div>
</aside>
<div class="gutter" id="sidebar-gutter" role="separator" aria-orientation="vertical"
     aria-label="Resize feed sidebar" tabindex="0" title="Drag to resize · double-click to reset"></div>
<main aria-label="Articles">
  <div class="toolbar" role="toolbar" aria-label="Article list controls">
    <div class="seg" id="mode-seg" role="group" aria-label="Show unread or all articles">
      <button data-mode="unread" class="on" id="mode-unread" aria-pressed="true">Unread</button>
      <button data-mode="all" id="mode-all" aria-pressed="false">All</button>
    </div>
    <label class="visually-hidden" for="search">Search articles</label>
    <input id="search" type="search" placeholder="Search articles…" autocomplete="off">
    <span id="gen-note" role="status" aria-live="polite"></span>
    <div class="spacer"></div>
    <button class="btn" id="clear-read" title="Mark every article unread">Reset read</button>
    <button class="btn" id="refresh">Refresh feeds</button>
  </div>
  <div id="art-pane">
    <div id="news" aria-label="Article list"><div class="loader" role="status">Loading feeds…</div></div>
    <div class="gutter" id="panel-gutter" role="separator" aria-orientation="vertical"
         aria-label="Resize article panel" tabindex="0" title="Drag to resize · double-click to reset"></div>
    <article id="panel" aria-label="Article"><div class="panel-empty">Select an article to read it here.</div></article>
  </div>
</main>
<script>
const STATE = { toc: null, mode: 'unread', query: '', current: null, feeds: {}, art: {} };
const KEY = 'localreader.read.';

/* ADAPTER:BEGIN */

/* Data layer, swapped by scripts/generate_reader.py for the static build.
 *
 * One page, two backends. Served locally, this file answers api?list and
 * api?feed=<file> and returns parsed JSON. On GitHub Pages there is no
 * server, so the static build replaces this object with one that reads
 * feeds/manifest.json and feeds/<file>.xml in the browser instead. Every
 * line outside the sentinels below -- markup, CSS, rendering, read state --
 * is shared, which is what keeps the two readers identical.
 *
 *   toc()          -> [{ folder, feeds: [...] }] for the sidebar
 *   feed(file)     -> the parsed feed object for one feed
 *   emptyHint      -> what to say when toc() comes back with no feeds
 *
 * A TOC entry's `token` is a build stamp used to decide whether read state
 * survived a regeneration; see syncReadState(). `guids` is the item id list,
 * used only to prune read state. A backend may omit either.
 */
const ADAPTER = {
  emptyHint: 'Run: PYTHONPATH=. python3 scripts/generate_feeds.py',
  async toc() {
    const r = await fetch('api?list');
    if (!r.ok) throw new Error('feed list failed');
    return (await r.json()).folders;
  },
  async feed(file) {
    const r = await fetch('api?feed=' + encodeURIComponent(file));
    if (!r.ok) throw new Error('feed ' + file + ' failed');
    return r.json();
  },
};
/* ADAPTER:END */

/* ---------- persistence ---------- */
function readSet() { try { return new Set(JSON.parse(localStorage.getItem(KEY + 'set') || '[]')); } catch (e) { return new Set(); } }
function saveSet(s) { localStorage.setItem(KEY + 'set', JSON.stringify([...s])); }
let READ = readSet();

const SEEN_KEY = 'localreader.seen';
function seenMap() { try { return JSON.parse(localStorage.getItem(SEEN_KEY) || 'null'); } catch (e) { return null; } }
function saveSeen(m) { try { localStorage.setItem(SEEN_KEY, JSON.stringify(m)); } catch (e) {} }

function guidKey(feedFile, guid) { return feedFile + '::' + guid; }
function feedOfKey(k) { const i = k.indexOf('::'); return i < 0 ? '' : k.slice(0, i); }

/* Reconcile stored read state with the feed list the backend just returned.
   Returns the number of feeds whose read state was reset, so the caller can say so.

   Two independent jobs, and the order matters:

   1. Prune. Keys for feeds that no longer exist, and -- when the backend
      supplies `guids` -- keys for items that have aged out of a feed that does,
      are dropped. Without this localStorage grows without bound as feeds are
      renamed and old items fall off the end of a feed.

   2. Reset, only for stamped feeds. A `token` is a build stamp: when it moves,
      the feed was regenerated and its marks no longer refer to anything, so
      they are cleared.

   A backend that cannot stamp a build omits `token` -- the static reader does,
      because every deploy rewrites every file and all 60 tokens would move
      hourly, wiping every read mark the reader had. Such a backend keeps its
      read state and relies on pruning alone, which is both correct and what
      makes a published reader usable at all. */
function syncReadState(feeds) {
  // An empty list is "the backend has nothing to tell us", not "every feed is
  // gone". Pruning on it would wipe the whole library -- irreversibly, since
  // read marks are only re-learned by reading again. This happens for real
  // when a deploy produces a manifest with zero folders.
  if (!feeds.length) return 0;
  const live = new Set(feeds.map(f => f.file));
  // Only a feed that actually supplied `guids` can have its keys judged
  // against them. A feed without them keeps everything it has: treating "no
  // list" as "no items" would silently wipe the read marks of any feed the
  // backend could not enumerate.
  const known = new Map();
  feeds.forEach(f => { if (f.guids) known.set(f.file, new Set(f.guids)); });
  const pruned = [...READ].filter(k => {
    const file = feedOfKey(k);
    if (!live.has(file)) return true;                    // the feed is gone
    const guids = known.get(file);
    if (!guids) return false;                            // nothing to judge by
    return !guids.has(k.slice(file.length + 2));          // the item aged out
  });
  if (pruned.length) {
    const next = new Set(READ);
    pruned.forEach(k => next.delete(k));
    READ = next;
    saveSet(READ);
  }
  // A missing or empty token means "no usable build stamp" -- keep the marks.
  // Falsiness, not `== null`: a backend that emits "" is saying it cannot
  // stamp, and reading that as a changed build would wipe read state.
  if (feeds.some(f => !f.token)) return 0;

  const seen = seenMap();
  const now = {};
  feeds.forEach(f => { now[f.file] = f.token; });
  if (!seen) {
    // First run of this version: record the tokens but keep the existing marks,
    // so upgrading does not silently wipe everyone's read state.
    saveSeen(now);
    return 0;
  }
  const changed = feeds.filter(f => seen[f.file] !== f.token);
  saveSeen(now);
  if (!changed.length) return 0;
  const stale = new Set(changed.map(f => f.file));
  const keep = new Set([...READ].filter(k => !stale.has(feedOfKey(k))));
  READ = keep;
  saveSet(READ);
  return changed.length;
}

/* ---------- helpers ---------- */
/* Escape for both text and double-quoted attribute contexts: textContent
   serialisation escapes <>& but NOT quotes, and h() is used inside
   href="..." -- an item link like https://e/" onmouseover="alert(1)
   would otherwise break out of the attribute into a handler. */
function h(s) {
  const d = document.createElement('div');
  d.textContent = s == null ? '' : s;
  return d.innerHTML.replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function countUnread(feed) {
  return feed.items.filter(i => !READ.has(guidKey(feed.file, i.guid || i.link || i.title))).length;
}
function feedItems(feed) {
  return feed.items.map(i => ({ ...i, read: READ.has(guidKey(feed.file, i.guid || i.link || i.title)) }));
}

/* ---------- sidebar ---------- */
/* Unread count for a feed, whether or not it has been opened.

   A loaded feed is counted from its items. An unloaded one has only what the
   backend put in the TOC, and that `unread_count` is the feed's item count --
   it cannot know what *this* reader has read. The published reader is the case
   that bites: its manifest is built at deploy time by a build server with no
   read state at all, so a sidebar summing unread_count would claim every
   article is unread forever, and never change. The guid list the manifest also
   carries is enough to do better: a guid that is not in READ is unread. */
function unreadFor(fmeta) {
  const loaded = STATE.feeds[fmeta.file];
  if (loaded) return countUnread(loaded);
  if (fmeta.guids) {
    let n = 0;
    for (const g of fmeta.guids) if (!READ.has(guidKey(fmeta.file, g))) n++;
    return n;
  }
  return fmeta.unread_count;
}

function renderTree() {
  const tree = document.getElementById('feed-tree');
  tree.innerHTML = '';
  let totalUnread = 0;
  for (const group of STATE.toc) {
    const folder = document.createElement('div');
    folder.className = 'folder';
    const fU = group.feeds.reduce((a, f) => a + unreadFor(f), 0);
    totalUnread += fU;
    const toggle = document.createElement('button');
    toggle.className = 'folder-toggle';
    toggle.setAttribute('aria-expanded', 'true');
    toggle.setAttribute('aria-label', group.folder + (fU ? ', ' + fU + ' unread' : ''));
    toggle.innerHTML = '<span class="caret" aria-hidden="true">▼</span>' + h(group.folder) +
      '<span class="folder-count" aria-hidden="true">' + (fU || '') + '</span>' +
      (fU ? '<span class="mark-read" aria-hidden="true" title="Mark all as read">✓</span>' : '');
    toggle.onclick = () => {
      const collapsed = folder.classList.toggle('collapsed');
      toggle.setAttribute('aria-expanded', String(!collapsed));
    };
    // Same stop as the per-feed checkmark: the click must not also collapse.
    const folderMark = toggle.querySelector('.mark-read');
    if (folderMark) folderMark.onclick = (e) => { e.stopPropagation(); markFolderRead(group); };
    folder.appendChild(toggle);
    for (const fmeta of group.feeds) {
      const un = unreadFor(fmeta);
      const btn = document.createElement('button');
      btn.className = 'feed-item' + (STATE.current === fmeta.file ? ' active' : '');
      btn.dataset.file = fmeta.file;
      btn.title = fmeta.name;
      if (STATE.current === fmeta.file) btn.setAttribute('aria-current', 'true');
      btn.setAttribute('aria-label', fmeta.file + (un ? ', ' + un + ' unread' : ''));
      btn.innerHTML =
        (un ? '<span class="unread" aria-hidden="true">' + un + '</span>' : '') +
        '<span class="fname" aria-hidden="true">' + h(fmeta.file) + '</span>' +
        (un ? '<span class="mark-read" aria-hidden="true" title="Mark all as read">✓</span>' : '');
      btn.onclick = () => { selectFeed(fmeta.file); };
      // The checkmark sits inside the row button, so its click has to be
      // stopped or marking the feed read would also open it.
      const markAll = btn.querySelector('.mark-read');
      if (markAll) markAll.onclick = (e) => { e.stopPropagation(); markFeedRead(fmeta); };
      folder.appendChild(btn);
    }
    tree.appendChild(folder);
  }
  const totalFeeds = STATE.toc.reduce((n, g) => n + g.feeds.length, 0);
  document.getElementById('aside-sub').textContent = totalUnread + ' unread / ' +
    totalFeeds + ' feeds';
}

async function loadFeedAny(file) {
  if (STATE.feeds[file]) return STATE.feeds[file];
  const feed = await ADAPTER.feed(file);
  STATE.feeds[file] = feed;
  return feed;
}

async function selectFeed(file) {
  STATE.current = file;
  const news = document.getElementById('news');
  if (!STATE.feeds[file]) news.innerHTML = '<div class="loader" role="status">Loading…</div>';
  try { await loadFeedAny(file); } catch (e) {
    renderTree();
    news.innerHTML = '<div class="error" role="alert">Could not load this feed. ' +
      h(e.message || '') + '<br>Pick another feed, or refresh to try again.</div>';
    return;
  }
  // Rebuild the tree rather than toggling .active by hand: only now is the real
  // unread count of this feed known, and the tree draws the current feed as
  // active from STATE.current itself. Without this the sidebar keeps the count
  // the backend reported before the feed was parsed, so a feed you have read
  // articles in still shows itself fully unread after a reload.
  renderTree();
  renderNews();
}

/* ---------- news list ---------- */
function renderNews() {
  const news = document.getElementById('news');
  if (!STATE.current) { news.innerHTML = '<div class="empty" role="status">Select a feed from the sidebar.</div>'; return; }
  const feed = STATE.feeds[STATE.current];
  if (!feed) { news.innerHTML = '<div class="loader" role="status">Loading…</div>'; return; }
  let items = feedItems(feed);
  if (STATE.mode === 'unread') items = items.filter(i => !i.read);
  const q = STATE.query.toLowerCase();
  if (q) items = items.filter(i => (i.title + ' ' + i.snippet).toLowerCase().includes(q));
  if (!items.length) {
    news.innerHTML = '<div class="empty" role="status">' + (STATE.mode === 'unread' && q === '' ? 'All caught up — you are up to date.' : 'No articles match.') + '</div>';
    return;
  }
  news.innerHTML = '';
  for (const it of items) {
    const row = document.createElement('div');
    row.className = 'art' + (it.read ? ' visited' : ' dot');
    // A row is the article's button: reachable by Tab, opened with Enter
    // or Space, and named by its title plus read state.
    row.tabIndex = 0;
    row.setAttribute('role', 'button');
    row.setAttribute('aria-label', it.title + (it.read ? '' : ' (unread)'));
    row.innerHTML =
      '<div class="bd">' +
        '<div class="title">' + h(it.title) + '</div>' +
      '</div>';
    const open = () => {
      news.querySelectorAll('.art.selected').forEach(r => r.classList.remove('selected'));
      row.classList.add('selected');
      markRead(feed, it, row);
      openPanel(feed, it);
    };
    row.onclick = open;
    row.onkeydown = (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); }
    };
    news.appendChild(row);
  }
}

function markRead(feed, it, row) {
  READ.add(guidKey(feed.file, it.guid || it.link || it.title));
  saveSet(READ);
  row.classList.add('visited');
  row.classList.remove('dot');
  // renderTree rebuilds the whole sidebar from unreadFor(), so the feed's badge
  // and the folder and grand totals all move here. Nothing to patch by hand.
  renderTree();
}

/* The guid list to mark for one feed, from the most authoritative source at
   hand, in order: a loaded feed's items (live truth, and guids can change
   once fetched), then the TOC's `guids` (the published manifest carries
   these precisely so marking needs no request), and only the local API --
   whose TOC omits guids -- has to pay for loading the feed, the same fetch
   that selectFeed would have made anyway. Returns null when the feed cannot
   be enumerated (it failed to load): the caller just skips it. */
async function guidsFor(fmeta) {
  let guids = fmeta.guids;
  let feed = STATE.feeds[fmeta.file];
  if (!feed && !guids) {
    try { feed = await loadFeedAny(fmeta.file); } catch (e) { return null; }
  }
  if (feed) return feed.items.map(i => i.guid || i.link || i.title);
  return guids;
}

/* Mark every item of one feed read from the sidebar, without opening it. */
async function markFeedRead(fmeta) {
  const guids = await guidsFor(fmeta);
  if (!guids || !guids.length) return;
  for (const g of guids) READ.add(guidKey(fmeta.file, g));
  saveSet(READ);
  renderTree();
  // If this feed is on screen, drop its freshly-read items out of the list.
  if (STATE.current === fmeta.file) renderNews();
}

/* Mark every feed in a folder read, from the category's checkmark. Each feed
   climbs the same ladder as markFeedRead; one that cannot be enumerated is
   skipped and the rest still happen, so a single broken feed does not abort
   the whole category. */
async function markFolderRead(group) {
  for (const fmeta of group.feeds) {
    const guids = await guidsFor(fmeta);
    if (!guids) continue;
    for (const g of guids) READ.add(guidKey(fmeta.file, g));
  }
  saveSet(READ);
  renderTree();
  // A folder can span several feeds; only the one on screen needs the repaint.
  if (STATE.current && group.feeds.some(f => f.file === STATE.current)) renderNews();
}

/* Defence in depth at render time. Enrichment owns sanitising article HTML
   (allowlist, at build time); this is the second net for whatever reaches
   the reader anyway -- a feed written before that stage existed, or a
   source that found a shape it missed. It is deliberately narrow: event
   handlers, script-capable elements and javascript:/data: URLs go, while
   formatting, images, links and embeds stay, so legitimate article HTML
   renders as published. Parsing into a <template> keeps the markup inert
   while it is inspected -- an <img onerror> in a template never fires. */
function safeDescHtml(html) {
  const tpl = document.createElement('template');
  tpl.innerHTML = html || '';
  const root = tpl.content;
  // Script-capable, foreign-content (svg/math, where parser differentials
  // breed mXSS), form and document-head elements go whole; button/label
  // and friends are unwrapped so their text stays. A <style> element is
  // not formatting: it restyles the whole reader, overlay included.
  root.querySelectorAll(
    'script, style, svg, math, template, object, embed, applet, form, ' +
    'base, meta, link, title, head, frame, frameset, input, select, ' +
    'textarea, keygen, isindex, portal, noembed, noframes, xmp, listing, ' +
    'button, label, map, area, datalist, option, optgroup, fieldset, ' +
    'legend, output, plaintext'
  ).forEach(el => {
    if (['BUTTON', 'LABEL', 'FIELDSET', 'LEGEND', 'OUTPUT', 'PLAINTEXT']
        .includes(el.tagName)) {
      el.replaceWith(...el.childNodes);
    } else {
      el.remove();
    }
  });
  const DROP_ATTRS = new Set([
    'srcdoc', 'formaction', 'ping', 'background', 'manifest', 'codebase',
    'classid', 'archive', 'usemap', 'longdesc', 'dynsrc', 'lowsrc',
    'autoplay', 'contenteditable', 'accesskey', 'autofocus', 'tabindex',
    'id', 'name', 'action', 'data', 'form', 'formtarget', 'xlink:href',
  ]);
  const STYLE_PROPS = new Set((
    'color background background-color width height max-width min-width ' +
    'max-height min-height display border border-top border-right ' +
    'border-bottom border-left border-color border-style border-width ' +
    'border-radius border-collapse object-fit text-align font-weight ' +
    'font-style font-size font-family font-variant line-height padding ' +
    'padding-top padding-right padding-bottom padding-left margin ' +
    'margin-top margin-right margin-bottom margin-left clear float ' +
    'white-space overflow aspect-ratio text-decoration vertical-align ' +
    'list-style list-style-type word-break overflow-wrap direction'
  ).split(' '));
  const compact = v => v.replace(/[\\u0000-\\u0020]/g, '').toLowerCase();
  const schemeOf = v => {
    const m = /^([a-z][a-z0-9+.-]*):/.exec(compact(v));
    return m ? m[1] : null;
  };
  const linkOk = v => {
    const s = schemeOf(v);
    return !s || ['http', 'https', 'mailto', 'tel', 'magnet'].includes(s);
  };
  const mediaOk = v => {
    const s = schemeOf(v);
    if (!s || s === 'http' || s === 'https') return true;
    return /^data:(image\\/(png|jpe?g|gif|webp|avif|bmp|x-icon)|video\\/(mp4|webm|ogg)|audio\\/(mpeg|ogg|wav|mp4))[;,]/
      .test(compact(v));
  };
  root.querySelectorAll('*').forEach(el => {
    for (const attr of [...el.attributes]) {
      const name = attr.name.toLowerCase();
      const value = attr.value;
      let drop = name.startsWith('on') || DROP_ATTRS.has(name);
      if (!drop && (name === 'href' || name === 'cite' ||
                    name === 'data-href' || name === 'data-url')) {
        drop = !linkOk(value);
      } else if (!drop && (name === 'src' || name === 'poster' ||
                           name === 'data-src' || name === 'data-lazy-src' ||
                           name === 'data-original')) {
        drop = el.tagName === 'IFRAME' && name === 'src'
          ? !(compact(value) === 'about:blank' ||
              compact(value).startsWith('https://'))
          : !mediaOk(value);
      } else if (!drop && name === 'srcset') {
        drop = value.split(',').some(candidate => {
          const url = candidate.trim().split(/\\s+/)[0];
          return url && !mediaOk(url);
        });
      } else if (!drop && name === 'style') {
        const flat = compact(value);
        if (value.includes('\\\\') ||
            ['url(', 'image-set(', 'expression(', 'javascript:',
             'vbscript:', 'var(', 'behavior:'].some(m => flat.includes(m))) {
          drop = true;
        } else {
          // Positioning declarations (position/z-index/inset/transform)
          // would let an article overlay the reader chrome.
          const kept = value.split(';').map(d => d.trim()).filter(d => {
            const prop = d.split(':')[0].trim().toLowerCase();
            return d.includes(':') && STYLE_PROPS.has(prop);
          });
          if (kept.length) el.setAttribute('style', kept.join(';') + ';');
          else drop = true;
        }
      } else if (!drop && name === 'target' && el.tagName !== 'A') {
        drop = true;
      }
      if (drop) el.removeAttribute(attr.name);
    }
    if (el.tagName === 'A') {
      if (el.getAttribute('target') &&
          !['_blank', '_self'].includes(el.getAttribute('target'))) {
        el.removeAttribute('target');
      }
      el.rel = 'noopener noreferrer';
    }
    if (el.tagName === 'IFRAME') {
      // Same rule as the build-time sanitiser: absolute https only, and a
      // sandbox that grants neither same-origin nor top navigation, so a
      // relative src cannot frame a same-origin reader page and script
      // its parent.
      el.setAttribute('sandbox', 'allow-scripts allow-presentation');
      el.setAttribute('referrerpolicy', 'strict-origin-when-cross-origin');
      const allow = (el.getAttribute('allow') || '')
        .split(/[;,]/).map(tok => tok.trim().toLowerCase())
        .filter(tok => ['autoplay', 'fullscreen', 'encrypted-media',
                        'picture-in-picture'].includes(tok));
      if (allow.length) el.setAttribute('allow', allow.join('; '));
      else el.removeAttribute('allow');
    }
    if (el.tagName === 'IMG' && !el.getAttribute('alt')) el.setAttribute('alt', '');
  });
  const holder = document.createElement('div');
  holder.appendChild(root.cloneNode(true));
  return holder.innerHTML;
}

function closePanel() {
  const panel = document.getElementById('panel');
  panel.classList.remove('open');
  panel.innerHTML = '<div class="panel-empty">Select an article to read it here.</div>';
}

function openPanel(feed, it) {
  const panel = document.getElementById('panel');
  // Only http(s) may become the title link: a javascript: item link would
  // otherwise run in the reader's origin on click.
  const articleLink = /^https?:\\/\\//i.test(it.link || '') ? it.link : '#';
  const articleId = 'article_title_link_' + (it.guid || it.link || '').replace(/[^a-zA-Z0-9]/g, '');
  panel.innerHTML =
    '<button class="panel-close" aria-label="Close article" onclick="closePanel()">✕</button>' +
    '<h2 class="panel-title"><a class="article_title_link" id="' + articleId + '" target="_blank" rel="noopener noreferrer" href="' + h(articleLink) + '">' + h(it.title) + '</a></h2>' +
    (it.date ? '<div class="panel-meta">' + h(it.date) + '</div>' : '') +
    '<div class="panel-desc">' + (it.desc_html ? safeDescHtml(it.desc_html) : h(it.snippet)) + '</div>';
  panel.classList.add('open');
  panel.scrollTop = 0;
}

/* ---------- mode / search ---------- */
document.getElementById('mode-seg').addEventListener('click', (e) => {
  if (!e.target.dataset.mode) return;
  STATE.mode = e.target.dataset.mode;
  document.querySelectorAll('#mode-seg button').forEach(b => {
    b.classList.toggle('on', b.dataset.mode === STATE.mode);
    b.setAttribute('aria-pressed', String(b.dataset.mode === STATE.mode));
  });
  renderNews();
});
document.getElementById('search').addEventListener('input', (e) => { STATE.query = e.target.value; renderNews(); });
document.getElementById('refresh').addEventListener('click', () => boot(true));
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closePanel();
});

let noteTimer = null;
function flashNote(msg) {
  const el = document.getElementById('gen-note');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(noteTimer);
  noteTimer = setTimeout(() => el.classList.remove('show'), 4000);
}
document.getElementById('clear-read').addEventListener('click', () => {
  READ = new Set();
  saveSet(READ);
  renderTree();
  if (STATE.current) renderNews();
  flashNote('All articles marked unread');
});

/* ---------- boot ---------- */

/* ---------- column resizing ---------- */
const WIDTH_KEY = 'localreader.widths';
const GUTTERS = [
  // `dir` is how pointer movement maps to width, and it is NOT the same for
  // both gutters -- the two columns are anchored on opposite edges:
  //
  //   sidebar: first flex item, left edge pinned. The handle sits on its
  //            RIGHT edge, so dragging right widens it  -> dir = +1
  //   panel:   last flex item but `flex: 0 0`, so its RIGHT edge is pinned.
  //            The handle sits on its LEFT edge, so dragging right NARROWS
  //            it -> dir = -1
  //
  // Getting this backwards makes the handle slide away from the cursor
  // instead of tracking it. `dir` also makes the keyboard arrows follow the
  // handle rather than the raw arrow direction.
  //
  // `min` = this column's smallest size, `reserve` = space that must remain
  // for the other column(s) so they never collapse.
  { id: 'sidebar-gutter', cssVar: '--sidebar-w', min: 180, reserve: 420, reset: 260, dir: 1 },
  { id: 'panel-gutter',   cssVar: '--panel-w',   min: 300, reserve: 220, reset: '46%', dir: -1 },
];

function readWidths() {
  try { return JSON.parse(localStorage.getItem(WIDTH_KEY) || '{}') || {}; }
  catch (e) { return {}; }
}
function writeWidths(v) {
  try { localStorage.setItem(WIDTH_KEY, JSON.stringify(v)); } catch (e) {}
}

/* Width JS should start a drag from: the *rendered* width when the column is on
   screen, so a var that ever drifted out of sync self-corrects on next drag.
   `cfg.reset` may be a %, so resolve it against the pane. */
function currentWidthPx(el, cfg) {
  const rect = el.getBoundingClientRect();
  if (rect.width > 0) return rect.width;
  const v = String(cfg.reset).trim();
  if (v.endsWith('%')) return (el.parentElement.clientWidth * parseFloat(v)) / 100;
  return parseFloat(v) || cfg.min;
}

function initGutter(cfg) {
  const gutter = document.getElementById(cfg.id);
  if (!gutter) return;
  const target = cfg.cssVar === '--sidebar-w'
    ? document.getElementById('sidebar')
    : document.getElementById('panel');
  if (!target) return;

  const root = document.documentElement;
  const maxPx = () => Math.max(cfg.min + 40, (target.parentElement.clientWidth || window.innerWidth) - cfg.reserve);
  const clamp = (px) => Math.min(Math.max(px, cfg.min), maxPx());
  const apply = (px) => root.style.setProperty(cfg.cssVar, Math.round(px) + 'px');
  const store = () => writeWidths({ ...readWidths(), [cfg.cssVar]: root.style.getPropertyValue(cfg.cssVar) });

  // Restore a saved width, re-clamped so an old/out-of-range value can't stick.
  const saved = readWidths()[cfg.cssVar];
  if (saved) {
    const n = parseFloat(saved);
    if (!isNaN(n)) apply(clamp(n));
  }

  gutter.addEventListener('pointerdown', function (e) {
    e.preventDefault();
    const startX = e.clientX;
    // Measure the real column, not the CSS var: keeps the handle glued to the
    // pointer even if a stale stored value is wider than the pane allows.
    const startPx = currentWidthPx(target, cfg);
    gutter.classList.add('active');
    document.body.classList.add('resizing');
    try { gutter.setPointerCapture(e.pointerId); } catch (err) {}
    // cfg.dir keeps the handle glued to the pointer for both anchorings.
    const move = function (ev) { apply(clamp(startPx + cfg.dir * (ev.clientX - startX))); };
    const up = function () {
      gutter.classList.remove('active');
      document.body.classList.remove('resizing');
      gutter.removeEventListener('pointermove', move);
      gutter.removeEventListener('pointerup', up);
      gutter.removeEventListener('pointercancel', up);
      store();
    };
    gutter.addEventListener('pointermove', move);
    gutter.addEventListener('pointerup', up);
    gutter.addEventListener('pointercancel', up);
  });

  gutter.addEventListener('dblclick', function () {
    root.style.removeProperty(cfg.cssVar);
    store();
  });

  gutter.addEventListener('keydown', function (e) {
    const step = e.shiftKey ? 48 : 16;
    let px = currentWidthPx(target, cfg);
    // Arrows move the HANDLE, so they are scaled by cfg.dir too: on the panel
    // (dir -1) ArrowRight narrows, because that pushes the handle rightwards.
    if (e.key === 'ArrowLeft') px -= cfg.dir * step;
    else if (e.key === 'ArrowRight') px += cfg.dir * step;
    else if (e.key === 'Home') px = cfg.min;
    else return;
    e.preventDefault();
    apply(clamp(px));
    store();
  });
}

GUTTERS.forEach(initGutter);

async function boot(reload) {
  const news = document.getElementById('news');
  if (reload) news.innerHTML = '<div class="loader" role="status">Refreshing…</div>';
  try {
    STATE.toc = await ADAPTER.toc();
    // Before rendering: a regenerated feed's items are all unread again.
    const reset = syncReadState(STATE.toc.flatMap(g => g.feeds));
    if (reload) STATE.feeds = {};
    const first = STATE.toc[0] && STATE.toc[0].feeds[0];
    if (reload || !STATE.current) STATE.current = first ? first.file : null;
    renderTree();
    if (STATE.current) await selectFeed(STATE.current);
    else news.innerHTML = '<div class="empty" role="status">No feeds found.' +
      (ADAPTER.emptyHint ? '<br>' + h(ADAPTER.emptyHint) : '') + '</div>';
    if (reset) flashNote(reset + ' feed' + (reset === 1 ? '' : 's') + ' regenerated — read state reset');
  } catch (e) {
    news.innerHTML = '<div class="error" role="alert">Could not load the feed list. ' + h(e.message) + '<br>Use Refresh feeds to try again.</div>';
  }
}
__THEME_PICKER_JS__
boot(false);
</script>
</body>
</html>
"""


# Theme blocks come from scripts/page_themes.py, shared with the index (and
# matching the player); placeholders keep HTML_PAGE a plain literal above.
HTML_PAGE = (
    HTML_PAGE.replace("__THEME_HEAD_SCRIPT__", THEME_HEAD_SCRIPT)
    .replace("__THEME_CSS__", theme_css(indent="  "))
    .replace("__THEME_PICKER_CSS__", THEME_PICKER_CSS)
    .replace("__THEME_PICKER_HTML__", THEME_PICKER_HTML)
    .replace("__THEME_PICKER_JS__", THEME_PICKER_JS)
)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/reader"):
            self._send(200, "text/html; charset=utf-8", HTML_PAGE)
        elif parsed.path == "/index.html":
            self._serve_index()
        elif parsed.path == "/api":
            self._handle_api()
        else:
            self._send(404, "text/plain", "not found")

    def _serve_index(self) -> None:
        """Serve the generated feed index, the target of the reader's back link.

        One fixed file, and nothing off the request reaches the path. That is
        the whole reason this is not a general static handler: the `?feed=`
        route below had to become an allowlist precisely because it was joining
        a query-string name onto a directory, and this should not be where that
        pattern comes back.
        """
        if not INDEX_FILE.is_file():
            self._send(
                404,
                "text/plain; charset=utf-8",
                "index.html has not been generated yet. Run:\n"
                "  PYTHONPATH=. python3 scripts/generate_index.py",
            )
            return
        self._send(200, "text/html; charset=utf-8", INDEX_FILE.read_text(encoding="utf-8"))

    def _handle_api(self) -> None:
        from urllib.parse import parse_qs

        qs = parse_qs(urlparse(self.path).query)
        if "list" in urlparse(self.path).query.split("&"):
            self._send(200, "application/json", json.dumps({"folders": build_toc()}))
            return
        feed_file = qs.get("feed", [None])[0]
        if not feed_file:
            self._send(400, "application/json", json.dumps({"error": "missing feed"}))
            return
        # `feed` comes straight off the query string, so it decides which file
        # this server opens. It is looked up in the set of feeds that actually
        # exist rather than used to build a path, which is the difference
        # between sanitising a path and not having one.
        #
        # The previous version took a different shape and was still wrong in
        # spirit: it built `(FEEDS_DIR / feed_file).resolve()` and then tried to
        # prove the result was inside FEEDS_DIR, rejecting any name carrying a
        # separator and testing containment with `is_relative_to`. The
        # containment test was sound -- a prefix test is not containment, and a
        # sibling directory FEEDS_DIR + "-evil" satisfies one -- but every
        # element of that defence is a rule to get right, and the reason they
        # exist is that the name was concatenated with a directory in the first
        # place. An allowlist has no such surface: a name that is not one of
        # the files in feeds/ cannot name a file outside it, so there is nothing
        # to prove after the fact.
        path = _resolve_feed_path(feed_file)
        if path is None:
            self._send(404, "application/json", json.dumps({"error": "feed not found"}))
            return
        self._send(200, "application/json", json.dumps(parse_feed(path)))

    def _send(self, code: int, ctype: str, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[reader] {time.strftime('%H:%M:%S')} {self.address_string()} - {fmt % args}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Local Inoreader-style feed reader")
    parser.add_argument("port", nargs="?", type=int, default=8080)
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser tab")
    args = parser.parse_args()

    if not any(FEEDS_DIR.glob("*.xml")):
        print("No feeds found yet. Generate them first:")
        print(f"    PYTHONPATH=. python3 {REPO_ROOT / 'scripts' / 'generate_feeds.py'}")
        return 1

    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    url = f"http://localhost:{args.port}/reader"
    print(f"\nServing feed reader at {url}")
    print("Press Ctrl+C to stop.\n")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())