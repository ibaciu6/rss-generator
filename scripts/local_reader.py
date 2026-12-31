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
    from scripts.reader_pwa import icon_png, sw_source, version_stamp
    from scripts.reader_pwa import manifest as pwa_manifest
except ImportError:  # run as scripts/local_reader.py, scripts/ is sys.path[0]
    from page_themes import (  # type: ignore[no-redef]
        THEME_HEAD_SCRIPT,
        THEME_PICKER_CSS,
        THEME_PICKER_HTML,
        THEME_PICKER_JS,
        theme_css,
    )
    from reader_pwa import icon_png, sw_source, version_stamp  # type: ignore[no-redef]
    from reader_pwa import manifest as pwa_manifest  # type: ignore[no-redef]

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

# Reader folders come from the category profiles (core/profiles.py),
# with a per-site `folder:` override winning. Imported defensively:
# this file also runs as a bare script with scripts/ on sys.path.
try:
    from core.profiles import CATEGORY_PROFILES
except ImportError:  # pragma: no cover - bare-script run
    sys.path.insert(0, str(REPO_ROOT))
    from core.profiles import CATEGORY_PROFILES

FOLDER_FALLBACK = "Other"


def _folder_for_site(site: dict) -> str:
    """Reader folder for one raw sites.yaml entry."""
    if site.get("folder"):
        return str(site["folder"])
    profile = CATEGORY_PROFILES.get(str(site.get("category", "")).lower())
    return profile.folder if profile is not None else FOLDER_FALLBACK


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
        folder = _folder_for_site(site)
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
    guids: list[str] = []
    dates: list[str] = []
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
                # The TOC needs count + guid/date lists (unread counts, Today
                # count and 30-day expiry without loading bodies). Skipping
                # the body work matters: 1208 items, one body 471KB.
                item_count += 1
                g = item.find("guid")
                lnk = item.find("link")
                ttl = item.find("title")
                guids.append(
                    (g.text.strip() if g is not None and g.text else "")
                    or (lnk.text.strip() if lnk is not None and lnk.text else "")
                    or (ttl.text.strip() if ttl is not None and ttl.text else "")
                )
                pub = item.find("pubDate")
                dates.append(_feed_date(pub.text) if pub is not None and pub.text else "")
                continue

            def _txt(name: str, _item=item) -> str:
                el = _item.find(name)
                return el.text.strip() if el is not None and el.text else ""

            guid = _txt("guid") or _txt("link")
            summary = _txt("description")
            desc = summary
            enc = item.find("{http://purl.org/rss/1.0/modules/content/}encoded")
            if enc is not None and enc.text:
                desc = enc.text.strip()
            creator = item.find("{http://purl.org/dc/elements/1.1/}creator")
            author = (
                creator.text.strip()
                if creator is not None and creator.text
                else _txt("author")
            )
            text = plain_text(desc)
            # The plain-text summary is the list snippet when present; the
            # body text opens with air-date/link furniture on streaming items.
            snippet = summary if summary and "<" not in summary else text
            media_thumb = item.find(
                "{http://search.yahoo.com/mrss/}thumbnail"
            )
            thumb = ""
            if media_thumb is not None:
                candidate = (media_thumb.get("url") or "").strip()
                if re.match(r"https?://", candidate, re.I):
                    thumb = candidate
            items.append(
                {
                    "title": _txt("title"),
                    "link": _txt("link"),
                    "date": _feed_date(_txt("pubDate")),
                    "guid": guid,
                    "author": author,
                    "desc_html": desc,
                    # Rows show two lines; the full text stays in desc_html.
                    "snippet": snippet[:320],
                    "thumb": thumb or extract_thumb(desc),
                    "words": len(text.split()),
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
        "guids": guids or [i["guid"] or i["link"] or i["title"] for i in items],
        "dates": dates or [i["date"] for i in items],
    }




def extract_thumb(desc_html: str) -> str:
    """First article image, for the magazine row thumbnail.

    Only absolute http(s) URLs: the value lands in an <img src> in the
    reader, and a data:/javascript: "image" from a scraped body has no
    business there. The static adapter applies the same rule in JS.
    """
    for match in re.findall(r"<img[^>]+src\s*=\s*[\"']([^\"']+)[\"']", desc_html, re.I):
        url = html.unescape(match).strip()
        if re.match(r"https?://", url, re.I):
            return url
    return ""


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


def _cached_icons() -> dict[str, str]:
    """Favicons cached by generate_reader in feeds/manifest.json.

    The local reader never fetches icons itself (page load must not wait
    on 57 sites); before the first generate_reader run there is no cache
    and every feed draws its letter tile.
    """
    try:
        manifest = json.loads((FEEDS_DIR / "manifest.json").read_text(encoding="utf-8"))
        return {
            f["file"]: f.get("icon", "")
            for g in manifest.get("folders", [])
            for f in g.get("feeds", [])
            if f.get("icon")
        }
    except Exception:
        return {}


def build_toc() -> list[dict]:
    """Table of contents for the sidebar. Every field here is cheap on purpose:
    the TOC drives every page load and every refresh, and it used to parse the
    full body of all 1208 items (~6.5s) plus re-read sites.yaml per feed."""
    toc: dict[str, list[dict]] = {}
    icons = _cached_icons()
    for path in iter_feed_files():
        feed = parse_feed(path, with_items=False)
        toc.setdefault(feed["folder"], []).append(
            {
                "file": feed["file"],
                "name": feed["name"],
                "title": feed["title"],
                "link": feed["link"],
                "unread_count": feed["item_count"],
                "item_count": feed["item_count"],
                "guids": feed["guids"],
                "dates": feed["dates"],
                "token": feed_token(path),
                "icon": icons.get(path.name, ""),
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
<link rel="manifest" href="feeds/reader-pwa/manifest.webmanifest">
<meta name="theme-color" content="#1e1e2e">
<link rel="icon" type="image/png" sizes="192x192" href="feeds/reader-pwa/icon-192.png">
<link rel="apple-touch-icon" href="feeds/reader-pwa/icon-192.png">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
__THEME_HEAD_SCRIPT__
<style>
  /* Same five themes as the player/index (scripts/page_themes.py),
     Catppuccin default; the choice is shared via localStorage. */
__THEME_CSS__
__THEME_PICKER_CSS__
  :root { --sidebar-w: 260px; --panel-w: 46%; --head-h: 48px; }
  /* Phase 1 shell: icon rail + virtual sections, Inoreader-style layout
     patterns with our own themes/branding. */
  #rail {
    flex: 0 0 52px; width: 52px; background: var(--panel);
    border-right: 1px solid var(--line);
    display: flex; flex-direction: column; align-items: center;
    padding: 8px 0; gap: 4px; z-index: 6;
  }
  .rail-btn {
    position: relative; width: 40px; height: 40px; border: none; cursor: pointer;
    background: transparent; color: var(--muted); border-radius: 10px;
    font-size: 1.05rem; line-height: 1; font-family: inherit;
    display: inline-flex; align-items: center; justify-content: center;
  }
  .rail-btn:hover { background: var(--accent-soft); color: var(--text); }
  .rail-btn.on { background: var(--accent-soft); color: var(--accent); }
  .rail-btn .rail-badge {
    position: absolute; top: 2px; right: 0; min-width: 16px; height: 16px;
    padding: 0 4px; border-radius: 9px; font-size: 0.62rem; line-height: 16px;
    background: var(--unread); color: var(--unread-text); font-weight: 700;
  }
  .rail-spacer { flex: 1; }
  body.sidebar-hidden aside, body.sidebar-hidden #sidebar-gutter { display: none; }
  #sections { padding: 8px 6px 2px; border-bottom: 1px solid var(--line); }
  .section-item {
    display: flex; width: 100%; align-items: center; gap: 8px;
    padding: 6px 8px; font-size: 0.85rem; font-family: inherit;
    border: none; border-radius: 6px; background: transparent;
    color: var(--text); cursor: pointer; text-align: left;
  }
  .section-item:hover { background: var(--accent-soft); }
  .section-item.active { background: var(--active); color: var(--active-text); font-weight: 700; }
  .section-item .s-count { margin-left: auto; font-size: 0.75rem; color: var(--muted); }
  .section-item.active .s-count { color: var(--active-text); }
  .feed-tile {
    flex: 0 0 18px; width: 18px; height: 18px; border-radius: 5px;
    display: inline-flex; align-items: center; justify-content: center;
    font-size: 0.62rem; font-weight: 800; color: #fff; text-transform: uppercase;
  }
  .unread-only {
    display: inline-flex; align-items: center; gap: 7px;
    font-size: 0.8rem; color: var(--muted); cursor: pointer;
  }
  #section-title {
    margin: 0; font-size: 0.95rem; font-weight: 700; white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis; max-width: 220px;
  }
  #layout-select {
    font-size: 0.78rem; padding: 5px 6px; border: 1px solid var(--line);
    border-radius: 6px; background: var(--bg); color: var(--text);
    font-family: inherit; flex-shrink: 0;
  }
  .art .dot-mark {
    flex: 0 0 8px; width: 8px; height: 8px; border-radius: 50%;
    background: var(--info); margin-top: 7px; visibility: hidden;
  }
  .art:not(.visited) .dot-mark { visibility: visible; }
  #news .art .title {
    white-space: normal; display: -webkit-box; -webkit-line-clamp: 2;
    -webkit-box-orient: vertical; line-height: 1.35;
  }
  .art .snippet {
    font-size: 0.8rem; color: var(--muted); line-height: 1.4; margin-top: 2px;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .art.visited .snippet { opacity: 0.75; }
  .art .meta {
    display: flex; align-items: center; gap: 6px; margin-top: 4px;
    font-size: 0.72rem; color: var(--muted);
  }
  .art .meta .src { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .star-btn {
    border: none; background: transparent; cursor: pointer; padding: 2px 4px;
    color: var(--muted); font-size: 0.85rem; line-height: 1; border-radius: 4px;
    font-family: inherit; flex-shrink: 0;
  }
  .star-btn:hover { color: var(--accent); }
  .star-btn.on { color: var(--accent); }
  .saved-badge {
    font-size: 0.68rem; text-transform: uppercase; letter-spacing: 0.04em;
    border: 1px solid var(--line); border-radius: 999px; padding: 0 6px;
    color: var(--muted); white-space: nowrap;
  }
  .panel-saved-note { color: var(--muted); font-size: 0.85rem; margin: 0 0 10px; }
  .art .thumb {
    flex: 0 0 72px; width: 72px; height: 56px; border-radius: 8px;
    object-fit: cover; background: var(--accent-soft);
  }
  .art .thumb-tile {
    flex: 0 0 72px; width: 72px; height: 56px; border-radius: 8px;
    display: inline-flex; align-items: center; justify-content: center;
    font-size: 1.1rem; font-weight: 800; color: #fff; text-transform: uppercase;
  }
  .show-more { display: block; margin: 14px auto; }
  .panel-source { font-size: 0.78rem; font-weight: 700; color: var(--accent); margin-bottom: 4px; }
  .panel-tools {
    display: flex; flex-wrap: wrap; gap: 6px; align-items: center;
    padding: 10px 0; margin-bottom: 12px;
    border-top: 1px solid var(--line); border-bottom: 1px solid var(--line);
  }
  .panel-tools .btn.on { border-color: var(--accent); color: var(--accent); font-weight: 700; }
  .panel-inner { max-width: 68ch; margin: 0 auto; }
  #gen-note button {
    margin-left: 8px; font: inherit; font-weight: 700; cursor: pointer;
    background: transparent; border: 1px solid var(--line); border-radius: 6px;
    color: var(--accent); padding: 2px 8px;
  }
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
  .folder-head { display: flex; align-items: center; gap: 2px; }
  .folder-head .folder-toggle { flex: 1; min-width: 0; }
  .folder-chevron { flex: 0 0 22px; width: 22px; height: 26px; border: none;
    background: transparent; color: var(--muted); cursor: pointer;
    border-radius: 6px; font-family: inherit; padding: 0; }
  .folder-chevron:hover { background: var(--accent-soft); color: var(--text); }
  .folder-chevron .caret { display: inline-block; transition: transform 0.12s; }
  .folder.collapsed .folder-chevron .caret { transform: rotate(-90deg); }
  .folder-toggle.active { background: var(--active); color: var(--active-text); }
  .folder-toggle.active .folder-count { color: var(--active-text); opacity: 1; }
  .folder-mark { flex: 0 0 auto; border: none; background: transparent;
    color: var(--muted); cursor: pointer; border-radius: 9px;
    min-width: 20px; height: 20px; font-family: inherit; padding: 0 4px; }
  .folder-mark:hover { background: var(--accent-soft); color: var(--accent); }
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
    padding: 5px 8px 5px 14px; font-size: 0.82rem; font-family: inherit;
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
    #rail { flex-basis: 44px; width: 44px; }
    #section-title { display: none; }
    .art .thumb, .art .thumb-tile { flex-basis: 54px; width: 54px; height: 44px; }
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

  .panel-title { font-size: 1.45rem; line-height: 1.25; font-weight: 700; margin: 0 0 6px; font-family: Georgia, serif; }
  .panel-title a { color: var(--text); text-decoration: none; }
  .panel-close { float: right; border: 1px solid var(--line); background: var(--bg); border-radius: 6px; cursor: pointer; font-size: 0.75rem; padding: 3px 8px; }
  .panel-meta { font-size: 0.75rem; color: var(--muted); margin-bottom: 10px; }
  .panel-desc { font-size: var(--article-font-size, 1rem); line-height: 1.65; overflow-wrap: anywhere; }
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
  /* Phase 2: layouts, density, grouping */
  .toolbar select { font-size: 0.78rem; padding: 5px 6px; border: 1px solid var(--line);
    border-radius: 6px; background: var(--bg); color: var(--text); font-family: inherit; flex-shrink: 0; }
  .group-head { font-size: 0.78rem; font-weight: 700; text-transform: uppercase;
    letter-spacing: 0.05em; color: var(--muted); padding: 14px 10px 4px; }
  .art .inline-body { display: none; margin-top: 10px; }
  #news.layout-list .art.expanded .inline-body,
  #news.layout-expanded .art .inline-body { display: block; }
  #news.layout-list .art .snippet, #news.layout-column .art .snippet,
  #news.layout-column .art .thumb, #news.layout-column .art .thumb-tile,
  #news.layout-list .art .thumb, #news.layout-list .art .thumb-tile { display: none; }
  #news.layout-column .art { padding-top: 5px; padding-bottom: 5px; }
  #news.layout-card { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
    gap: 12px; align-content: start; }
  #news.layout-card .art { flex-direction: column; border: 1px solid var(--line);
    border-radius: 12px; padding: 0 0 10px; overflow: hidden; height: 248px; }
  #news.layout-card .art .thumb, #news.layout-card .art .thumb-tile {
    order: -1; width: 100%; height: 120px; flex-basis: 120px; border-radius: 0; }
  #news.layout-card .art .bd { padding: 0 12px; flex: none; }
  #news.layout-card .art .thumb, #news.layout-card .art .thumb-tile { flex: none; }
  #news.layout-card .dot-mark { display: none; }
  #news.layout-card .group-head, #news.layout-card .show-more { grid-column: 1 / -1; }
  #news.layout-expanded .art { display: block; padding: 18px 10px; }
  #news.layout-expanded .art .thumb, #news.layout-expanded .art .thumb-tile { display: none; }
  #news.layout-expanded .art .title { font-size: 1.15rem; white-space: normal; }
  #news.density-compact .art { padding-top: 4px; padding-bottom: 4px; }
  #news.density-compact .art .snippet { -webkit-line-clamp: 1; }
  #news.density-ultra .art { padding-top: 2px; padding-bottom: 2px; }
  #news.density-ultra .art .snippet, #news.density-ultra .art .meta .src { display: none; }
  #news.density-ultra .art .thumb, #news.density-ultra .art .thumb-tile { height: 36px; flex-basis: 48px; width: 48px; }
  body.layout-single #panel, body.layout-single #panel-gutter { display: none; }
  body.layout-card #panel.open { position: fixed; right: 0; top: 0; bottom: 0; z-index: 20;
    width: min(640px, 92vw); flex: none; box-shadow: 0 0 60px rgba(0,0,0,0.35); }
  body.layout-card #panel:not(.open) { display: none; }
  body.layout-card #panel-gutter { display: none; }
  #settings-dialog { border: 1px solid var(--line); border-radius: 14px;
    background: var(--panel); color: var(--text); padding: 20px;
    width: min(440px, 94vw); max-height: min(90dvh, 900px); overflow-y: auto;
    overscroll-behavior: contain; }
  #settings-dialog .lib-row { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
  #settings-dialog .lib-row input[type="text"], #settings-dialog .lib-row select {
    font: inherit; font-size: 0.85rem; padding: 7px 9px; color: var(--text);
    background: var(--bg); border: 1px solid var(--line); border-radius: 8px;
    min-width: 0; flex: 1 1 130px; }
  #settings-dialog .lib-list { display: flex; flex-direction: column; gap: 4px; }
  #settings-dialog .lib-item { display: flex; gap: 6px; align-items: center;
    font-size: 0.85rem; }
  #settings-dialog .lib-item span { flex: 1; min-width: 0; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap; }
  @media (max-width: 640px) {
    #settings-dialog, #help-dialog { width: calc(100vw - 24px);
      max-height: calc(100dvh - 24px); padding: 16px; }
    #settings-dialog .btn, #help-dialog .btn { min-height: 44px; }
  }
  #settings-dialog::backdrop { background: rgba(0,0,0,0.55); }
  #settings-dialog h2 { margin: 0 0 14px; font-size: 1.05rem; }
  #settings-dialog .set-row { display: flex; flex-direction: column; gap: 10px; }
  #settings-dialog .theme-picker { font-size: 0.85rem; }
  #settings-dialog .danger { color: var(--unread); }
  #settings-dialog .set-sep { border: none; border-top: 1px solid var(--line); margin: 4px 0; width: 100%; }
  #settings-dialog .set-head { font-size: 0.85rem; font-weight: 700; margin: 0; }
  #settings-dialog .set-note { font-size: 0.78rem; color: var(--muted); margin: 0; line-height: 1.45; }
  #settings-dialog input[type="password"] { font: inherit; font-size: 0.85rem;
    padding: 8px 10px; color: var(--text); background: var(--bg);
    border: 1px solid var(--line); border-radius: 8px; width: 100%; box-sizing: border-box; }
  #sync-status, #pwa-status { font-size: 0.8rem; color: var(--muted); margin: 0; min-height: 1.1em; }
  #sync-status.bad, #pwa-status.bad { color: var(--error); }
  @media (max-width: 1400px) {
    .toolbar { flex-wrap: wrap; height: auto; min-height: var(--head-h); flex-basis: auto; padding-top: 6px; padding-bottom: 6px; }
  }
  /* Phase 3: favicons, help dialog, mobile bottom nav + drawer, swipe */
  .feed-icon { flex: 0 0 18px; width: 18px; height: 18px; border-radius: 5px;
    object-fit: contain; background: var(--accent-soft); }
  #help-dialog { border: 1px solid var(--line); border-radius: 14px;
    background: var(--panel); color: var(--text); padding: 20px;
    width: min(520px, 94vw); max-height: 86vh; overflow-y: auto; }
  #help-dialog::backdrop { background: rgba(0,0,0,0.55); }
  #help-dialog h2 { margin: 0 0 12px; font-size: 1.05rem; }
  #help-dialog table { border-collapse: collapse; width: 100%; font-size: 0.85rem; }
  #help-dialog td { padding: 4px 8px 4px 0; vertical-align: top; }
  #help-dialog td:first-child { white-space: nowrap; width: 130px; }
  #help-dialog kbd { background: var(--accent-soft); border: 1px solid var(--line);
    border-bottom-width: 2px; border-radius: 5px; padding: 0 6px;
    font-family: inherit; font-size: 0.8rem; }
  #bottom-nav { display: none; }
  @media (max-width: 640px) {
    /* Sidebar becomes a drawer over the list instead of squeezing it. */
    aside { position: fixed; left: 44px; top: 0; bottom: 0; z-index: 30;
      flex: none; width: min(300px, 82vw); min-width: 0;
      box-shadow: 0 0 60px rgba(0,0,0,0.35); }
    body.sidebar-hidden aside { display: none; }
    #sidebar-gutter { display: none; }
    main { padding-bottom: calc(56px + env(safe-area-inset-bottom)); }
    #bottom-nav { display: flex; position: fixed; left: 0; right: 0; bottom: 0;
      z-index: 25; background: var(--panel); border-top: 1px solid var(--line);
      padding-bottom: env(safe-area-inset-bottom); }
    #bottom-nav button { flex: 1; border: none; background: transparent;
      color: var(--muted); font-family: inherit; font-size: 0.68rem;
      padding: 7px 2px 6px; cursor: pointer; display: flex;
      flex-direction: column; align-items: center; gap: 2px; min-height: 52px; }
    #bottom-nav button .bn-icon { font-size: 1.05rem; line-height: 1; }
    #bottom-nav button.on { color: var(--accent); font-weight: 700; }
    #panel.open { padding-bottom: calc(16px + env(safe-area-inset-bottom)); }
  }

  /* Reader revamp (2026-12-20, Ionut-approved mockup): app-shell polish
     over the existing structure -- rounded cards, pill chips, kicker/byline
     reading pane. Presentation only; every control, state key, keyboard
     shortcut and layout/density mode is unchanged, and all colours come
     from the theme variables so the five themes keep working. */
  body { font-family: Inter, system-ui, -apple-system, "Segoe UI", sans-serif; font-size: 14px; }
  #rail { flex-basis: 56px; width: 56px; padding: 14px 0; gap: 8px; background: var(--bg-bottom); }
  .rail-logo { width: 34px; height: 34px; border-radius: 10px; display: grid; place-items: center;
    background: linear-gradient(135deg, var(--accent), var(--info)); color: var(--btn-text);
    font-weight: 800; font-size: 1rem; margin-bottom: 6px; }
  .rail-btn { border-radius: 11px; transition: background 0.15s, color 0.15s; }
  .rail-btn.on { background: var(--accent-soft); color: var(--accent); }
  aside { background: var(--panel); }
  .brand { border-bottom-color: transparent; padding: 0 14px; }
  .brand h1 { font-family: inherit; font-size: 1rem; font-weight: 700; }
  #sections { border-bottom: none; padding: 6px 10px 2px; }
  .section-item { padding: 7px 9px; border-radius: 9px; font-size: 0.875rem; color: var(--muted);
    transition: background 0.15s, color 0.15s; }
  .section-item:hover { color: var(--text); }
  .section-item.active { background: var(--accent-soft); color: var(--text); }
  .section-item .s-count { background: var(--accent-soft); border-radius: 999px; padding: 0 8px;
    font-size: 0.72rem; line-height: 1.6; }
  .section-item.active .s-count { background: var(--btn-accent); color: var(--btn-text); font-weight: 700; }
  #feed-tree { padding: 4px 10px 12px; }
  .folder { margin-top: 12px; }
  .folder-toggle { text-transform: none; letter-spacing: 0; font-size: 0.875rem; font-weight: 600;
    color: var(--text); padding: 6px 9px; border-radius: 9px; }
  .folder-toggle .folder-count { background: var(--accent-soft); border-radius: 999px;
    padding: 0 8px; font-size: 0.72rem; line-height: 1.6; opacity: 1; color: var(--muted); }
  .folder-toggle.active { background: var(--accent-soft); color: var(--text); }
  .folder-toggle.active .folder-count { background: var(--btn-accent); color: var(--btn-text); }
  .feed-item { padding: 7px 9px 7px 16px; border-radius: 9px; font-size: 0.85rem; color: var(--muted);
    transition: background 0.15s, color 0.15s; }
  .feed-item:hover { color: var(--text); }
  .feed-item.active { background: var(--accent-soft); color: var(--text); font-weight: 600; }
  .feed-item .unread { border-radius: 999px; padding: 0 8px; background: var(--accent-soft);
    color: var(--muted); }
  .feed-item.active .unread { background: var(--btn-accent); color: var(--btn-text); font-weight: 700; }
  .feed-icon, .feed-tile { border-radius: 6px; }
  #feed-filter { margin: 10px 10px 2px; }
  #feed-filter button { flex: 1; }
  .toolbar { background: var(--bg); border-bottom-color: var(--line); gap: 8px; }
  #section-title { font-size: 0.95rem; }
  .seg { border-radius: 999px; padding: 2px; background: var(--accent-soft); border-color: transparent; }
  .seg button { border-radius: 999px; padding: 5px 14px; color: var(--muted); }
  .seg button.on { background: var(--btn-accent); color: var(--btn-text); }
  #search { border-radius: 10px; background: var(--accent-soft); border-color: transparent;
    padding: 8px 12px; }
  .btn { border-radius: 999px; padding: 6px 13px; background: var(--accent-soft);
    border-color: transparent; color: var(--muted); transition: color 0.15s, border-color 0.15s; }
  .btn:hover { color: var(--text); border-color: var(--accent); }
  .toolbar select { border-radius: 999px; background: var(--accent-soft); border-color: transparent;
    color: var(--muted); padding: 6px 8px; }
  #news { padding: 8px; background: var(--bg); }
  .art { border: 1px solid transparent; border-bottom: none; border-radius: 14px;
    padding: 12px; gap: 11px; margin-bottom: 2px; transition: background 0.15s, border-color 0.15s; }
  .art:hover { background: var(--accent-soft); }
  .art.selected { background: var(--accent-soft); border-color: var(--accent); }
  .art.dot { border-left: 1px solid transparent; }
  .art .title { font-size: 0.9rem; line-height: 1.35; }
  .art .snippet { font-size: 0.8rem; }
  .art .thumb, .art .thumb-tile { border-radius: 12px; }
  .art .dot-mark { background: var(--accent); }
  .saved-badge { border-color: var(--line); }
  .group-head { padding: 16px 12px 6px; }
  #panel { background: var(--bg); border-left-color: var(--line); padding: 34px 44px; }
  .panel-source { text-transform: uppercase; letter-spacing: 0.08em; font-size: 0.75rem; }
  .panel-title { font-family: inherit; font-size: 1.8rem; line-height: 1.2; margin: 8px 0 10px; }
  .panel-meta { border-bottom: 1px solid var(--line); padding-bottom: 16px; margin-bottom: 20px;
    font-size: 0.8rem; }
  .panel-desc { line-height: 1.75; }
  .panel-desc img { border-radius: 18px; }
  .panel-tools { border: none; padding: 0; margin: 18px 0; gap: 8px; }
  .panel-tools .btn { border-radius: 10px; padding: 8px 14px; color: var(--text);
    border: 1px solid var(--line); background: var(--accent-soft); }
  .panel-close { border-radius: 10px; padding: 6px 12px; background: var(--accent-soft);
    border-color: transparent; color: var(--muted); }
  #settings-dialog, #help-dialog { border-radius: 18px; }
  #news.layout-card .art { border: 1px solid var(--line); border-radius: 14px; }
  #news.density-compact .art { padding-top: 6px; padding-bottom: 6px; }
  #news.density-ultra .art { padding-top: 3px; padding-bottom: 3px; }
  ::-webkit-scrollbar { width: 10px; height: 10px; }
  ::-webkit-scrollbar-thumb { background: var(--accent-soft); border-radius: 999px;
    border: 2px solid var(--bg); }
  @media (max-width: 640px) {
    #rail { flex-basis: 48px; width: 48px; }
    aside { left: 48px; }
    #panel { padding: 20px 18px; }
    .panel-title { font-size: 1.45rem; }
    #news .art { padding: 12px; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { animation: none !important; scroll-behavior: auto !important; }
  }
</style>
</head>
<body>
<nav id="rail" aria-label="Reader sections">
  <div class="rail-logo" aria-hidden="true">R</div>
  <button class="rail-btn" data-rail="newsfeed" title="Newsfeed — all feeds" aria-label="Newsfeed, all feeds"><span aria-hidden="true">▦</span><span class="rail-badge" id="rail-badge" hidden></span></button>
  <button class="rail-btn" data-rail="today" title="Today" aria-label="Today"><span aria-hidden="true">☀</span></button>
  <button class="rail-btn" data-rail="starred" title="Starred" aria-label="Starred"><span aria-hidden="true">★</span></button>
  <button class="rail-btn" data-rail="search" title="Search ( / )" aria-label="Search articles"><span aria-hidden="true">⌕</span></button>
  <div class="rail-spacer"></div>
  <button class="rail-btn" data-rail="help" title="Keyboard shortcuts ( ? )" aria-label="Keyboard shortcuts"><span aria-hidden="true">?</span></button>
  <button class="rail-btn" data-rail="settings" title="Settings — theme" aria-label="Settings, theme picker"><span aria-hidden="true">⚙</span></button>
  <button class="rail-btn" data-rail="collapse" title="Show/hide sidebar (D)" aria-label="Show or hide sidebar"><span aria-hidden="true">◂</span></button>
</nav>
<aside id="sidebar" aria-label="Feed folders">
  <div class="brand">
    <a class="back" href="index.html" title="Back to the feed index"><span aria-hidden="true">&#8592;</span> Feeds</a>
    <div class="brand-text">
      <h1>Feed Reader</h1>
      <div class="sub" id="aside-sub">loading…</div>
    </div>
  </div>
  <div class="seg" id="feed-filter" role="group" aria-label="Show all feeds or only updated feeds">
    <button data-updated="all" aria-pressed="false" title="Show all feeds">All</button>
    <button data-updated="updated" class="on" aria-pressed="true" title="Show updated feeds only">Updated</button>
  </div>
  <nav id="sections" aria-label="Sections"></nav>
  <nav id="feed-tree" aria-label="Feeds"></nav>
</aside>
<div class="gutter" id="sidebar-gutter" role="separator" aria-orientation="vertical"
     aria-label="Resize feed sidebar" tabindex="0" title="Drag to resize · double-click to reset"></div>
<main aria-label="Articles">
  <div class="toolbar" role="toolbar" aria-label="Article list controls">
    <h2 id="section-title">Newsfeed</h2>
    <div class="seg" id="mode-seg" role="group" aria-label="Show unread or all articles">
      <button data-mode="unread" class="on" id="mode-unread" aria-pressed="true">Unread</button>
      <button data-mode="all" id="mode-all" aria-pressed="false">All</button>
    </div>
    <label class="visually-hidden" for="search">Search articles</label>
    <input id="search" type="search" placeholder="Search all feeds…" autocomplete="off">
    <button class="btn" id="save-search" title="Save this search" hidden>☆ Save</button>
    <span id="gen-note" role="status" aria-live="polite"></span>
    <div class="spacer"></div>
    <button class="btn" id="mark-all" title="Mark everything in this section as read">✓ Mark all read</button>
    <label class="visually-hidden" for="mark-age">Mark read older than</label>
    <select id="mark-age" title="Mark-all age filter">
      <option value="0" selected>all ages</option>
      <option value="1">older than 1d</option>
      <option value="3">older than 3d</option>
      <option value="7">older than 7d</option>
    </select>
    <label class="visually-hidden" for="layout-select">Article layout</label>
    <select id="layout-select" title="Article layout (keys 1-5)">
      <option value="list">1 List</option>
      <option value="expanded">2 Expanded</option>
      <option value="column">3 Column</option>
      <option value="card">4 Card</option>
      <option value="magazine" selected>5 Magazine</option>
    </select>
    <label class="visually-hidden" for="density-select">Density</label>
    <select id="density-select" title="Density">
      <option value="comfort" selected>Comfort</option>
      <option value="compact">Compact</option>
      <option value="ultra">Ultra</option>
    </select>
    <label class="visually-hidden" for="sort-select">Sorting</label>
    <select id="sort-select" title="Sorting">
      <option value="newest" selected>Newest</option>
      <option value="oldest">Oldest</option>
    </select>
    <label class="visually-hidden" for="group-select">Grouping</label>
    <select id="group-select" title="Grouping">
      <option value="none" selected>No grouping</option>
      <option value="date">By date</option>
      <option value="feed">By feed</option>
    </select>
    <button class="btn" id="refresh" title="Refresh feeds" aria-label="Refresh feeds">↻</button>
  </div>
  <div id="art-pane">
    <div id="news" aria-label="Article list"><div class="loader" role="status">Loading feeds…</div></div>
    <div class="gutter" id="panel-gutter" role="separator" aria-orientation="vertical"
         aria-label="Resize article panel" tabindex="0" title="Drag to resize · double-click to reset"></div>
    <article id="panel" aria-label="Article"><div class="panel-empty">Select an article to read it here.</div></article>
  </div>
</main>
<dialog id="settings-dialog" aria-labelledby="settings-title">
  <h2 id="settings-title">Options</h2>
  <div class="set-row">
    __THEME_PICKER_HTML__
    <label class="unread-only"><input type="checkbox" id="unread-only" checked> Only feeds with unread</label>
    <label class="unread-only"><input type="checkbox" id="scroll-mark"> Mark read on scroll</label>
    <div class="state-btns" style="display:flex;gap:6px">
      <button class="btn" id="export-state" title="Download read/starred state as JSON">Export state</button>
      <button class="btn" id="import-state" title="Import read/starred state JSON (merged)">Import</button>
      <input type="file" id="import-file" accept="application/json" hidden>
    </div>
    <button class="btn" id="open-help">Keyboard shortcuts ( ? )</button>
    <div class="state-btns" style="display:flex;gap:6px">
      <button class="btn" id="text-smaller" aria-label="Smaller article text">A− text</button>
      <button class="btn" id="text-bigger" aria-label="Larger article text">A+ text</button>
      <button class="btn" id="reset-widths">Reset column widths</button>
    </div>
    <hr class="set-sep">
    <p class="set-head">Library</p>
    <p class="set-note">Custom folders, feed renames and hidden feeds are
      yours, not the publisher's: they live in this browser and sync with
      your read state. Hiding a feed removes it from the sidebar and
      aggregates; its read/starred marks are kept.</p>
    <div class="lib-row">
      <input type="text" id="lib-folder-name" placeholder="New folder name" aria-label="New folder name">
      <button class="btn" id="lib-folder-create">Create folder</button>
    </div>
    <div class="lib-list" id="lib-folder-list"></div>
    <div class="lib-row">
      <select id="lib-feed" aria-label="Feed to customise"></select>
    </div>
    <div class="lib-row">
      <input type="text" id="lib-feed-name" placeholder="Display name (blank = original)" aria-label="Feed display name">
      <select id="lib-feed-folder" aria-label="Feed folder"></select>
      <label class="unread-only"><input type="checkbox" id="lib-feed-hidden"> Hide</label>
      <button class="btn" id="lib-feed-apply">Apply</button>
    </div>
    <hr class="set-sep">
    <p class="set-head">Saved searches &amp; mutes</p>
    <p class="set-note">Saved searches appear under the sections. Muted
      terms hide matching articles everywhere except Starred and search
      itself, so a muted topic can still be found on purpose.</p>
    <div class="lib-list" id="lib-saved-list"></div>
    <div class="lib-row">
      <input type="text" id="lib-mute-term" placeholder="Mute a term…" aria-label="Term to mute">
      <button class="btn" id="lib-mute-add">Mute</button>
    </div>
    <div class="lib-list" id="lib-mute-list"></div>
    <hr class="set-sep">
    <p class="set-head">Sync (optional, off by default)</p>
    <p class="set-note">Sync read/starred state and settings between devices via a
      <strong>private GitHub Gist</strong> you own. Paste a token with <strong>only</strong>
      Gist read/write access (fine-grained: account permission &ldquo;Gists&rdquo;; no repository
      access). It is stored only in this browser, sent only to api.github.com, and never
      put in the synced file. Disconnect wipes it from this device.</p>
    <label class="visually-hidden" for="sync-token">GitHub token with Gist access only</label>
    <input type="password" id="sync-token" placeholder="GitHub token (Gist access only)"
           autocomplete="off" autocapitalize="off" spellcheck="false">
    <div class="state-btns" style="display:flex;gap:6px">
      <button class="btn" id="sync-connect">Connect sync</button>
      <button class="btn" id="sync-now" hidden>Sync now</button>
      <button class="btn" id="sync-disconnect" hidden>Disconnect</button>
    </div>
    <p id="sync-status" role="status" aria-live="polite"></p>
    <hr class="set-sep">
    <p class="set-head">App / offline</p>
    <div class="state-btns" style="display:flex;gap:6px">
      <button class="btn" id="pwa-install" hidden>Install reader app</button>
      <button class="btn" id="pwa-update" hidden>Update available — reload</button>
    </div>
    <p id="pwa-status" role="status" aria-live="polite"></p>
    <button class="btn danger" id="clear-read" title="Mark every article unread">Set all as unread (reset read)</button>
    <button class="btn" id="close-settings">Close</button>
  </div>
</dialog>
<nav id="bottom-nav" aria-label="Reader">
  <button data-rail="newsfeed"><span class="bn-icon" aria-hidden="true">▦</span>Newsfeed</button>
  <button data-rail="today"><span class="bn-icon" aria-hidden="true">☀</span>Today</button>
  <button data-rail="starred"><span class="bn-icon" aria-hidden="true">★</span>Starred</button>
  <button data-rail="feeds"><span class="bn-icon" aria-hidden="true">☰</span>Feeds</button>
  <button data-rail="settings"><span class="bn-icon" aria-hidden="true">⚙</span>Options</button>
</nav>
<dialog id="help-dialog" aria-labelledby="help-title">
  <h2 id="help-title">Keyboard shortcuts</h2>
  <table>
    <tr><td><kbd>j</kbd> / <kbd>k</kbd></td><td>Next / previous article</td></tr>
    <tr><td><kbd>n</kbd> / <kbd>p</kbd></td><td>Next / previous article</td></tr>
    <tr><td><kbd>Space</kbd> / <kbd>Shift</kbd>+<kbd>Space</kbd></td><td>Next / previous; at the end, jump to the next feed with unread</td></tr>
    <tr><td><kbd>o</kbd> / <kbd>Enter</kbd></td><td>Open / close the selected article</td></tr>
    <tr><td><kbd>m</kbd></td><td>Mark read / unread</td></tr>
    <tr><td><kbd>f</kbd></td><td>Star / unstar</td></tr>
    <tr><td><kbd>v</kbd></td><td>Open original in a new tab</td></tr>
    <tr><td><kbd>Shift</kbd>+<kbd>A</kbd></td><td>Mark all in section read (with undo)</td></tr>
    <tr><td><kbd>Shift</kbd>+<kbd>M</kbd></td><td>Mark below read</td></tr>
    <tr><td><kbd>Ctrl</kbd>+<kbd>M</kbd></td><td>Mark above read</td></tr>
    <tr><td><kbd>1</kbd>–<kbd>5</kbd></td><td>Layout: List, Expanded, Column, Card, Magazine</td></tr>
    <tr><td><kbd>Shift</kbd>+<kbd>1</kbd> / <kbd>Shift</kbd>+<kbd>2</kbd></td><td>Unread only / all articles</td></tr>
    <tr><td><kbd>Shift</kbd>+<kbd>J</kbd> / <kbd>Shift</kbd>+<kbd>K</kbd></td><td>Next / previous feed in the sidebar</td></tr>
    <tr><td><kbd>g</kbd> then <kbd>n</kbd>/<kbd>t</kbd>/<kbd>s</kbd></td><td>Go to Newsfeed / Today / Starred</td></tr>
    <tr><td><kbd>/</kbd></td><td>Search</td></tr>
    <tr><td><kbd>r</kbd></td><td>Refresh feeds</td></tr>
    <tr><td><kbd>d</kbd></td><td>Show / hide sidebar</td></tr>
    <tr><td><kbd>+</kbd> / <kbd>−</kbd> / <kbd>0</kbd></td><td>Article text size / reset</td></tr>
    <tr><td><kbd>?</kbd></td><td>This help</td></tr>
    <tr><td><kbd>Esc</kbd></td><td>Close article / dialog</td></tr>
  </table>
  <p style="font-size:0.85rem;color:var(--muted)">On touch screens: swipe an article right to mark it read, left to star it; swipe right on an open article to close it.</p>
  <button class="btn" id="close-help">Close</button>
</dialog>
<script>
const STATE = {
  toc: null, mode: 'unread', query: '', current: null, section: 'newsfeed', folder: null, navGen: 0,
  feeds: {}, art: {}, open: null, limit: 200, unreadOnly: true,
  entriesByKey: {}, bodyPromises: {}, feedPromises: {},
  layout: 'magazine', density: 'comfort', sort: 'newest', group: 'none',
};
const SECTIONS = [
  { id: 'newsfeed', label: 'Newsfeed', icon: '▦' },
  { id: 'today', label: 'Today', icon: '☀' },
  { id: 'starred', label: 'Starred', icon: '★' },
];
const KEY = 'localreader.read.';
const COLLAPSED_KEY = 'localreader.collapsedFolders';
function collapsedFolders() {
  try {
    const raw = JSON.parse(localStorage.getItem(COLLAPSED_KEY) || '[]');
    return new Set(Array.isArray(raw) ? raw.filter(x => typeof x === 'string') : []);
  } catch (e) { return new Set(); }
}
const COLLAPSED = collapsedFolders();
function saveCollapsed() {
  try { localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...COLLAPSED])); } catch (e) {}
}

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
    const r = await fetch('api?feed=' + encodeURIComponent(file) + '&meta=1');
    if (!r.ok) throw new Error('feed ' + file + ' failed');
    return r.json();
  },
  /* Full feeds (with bodies) are promise-cached: expanded layout asks
     for many bodies from the same feed at once, and without the
     in-flight promise each one refetched and reparsed the whole feed.
     Bounded LRU (8 feeds): bodies are the largest thing the page
     holds, and retaining every feed forever is a slow leak. */
  _fullCache: {},
  _fullPromises: {},
  clearBodyCache() { this._fullCache = {}; this._fullPromises = {}; },
  async _full(file) {
    const hit = this._fullCache[file];
    if (hit) {
      delete this._fullCache[file];
      this._fullCache[file] = hit;
      return hit;
    }
    if (!this._fullPromises[file]) {
      this._fullPromises[file] = (async () => {
        const r = await fetch('api?feed=' + encodeURIComponent(file));
        if (!r.ok) throw new Error('feed ' + file + ' failed');
        return r.json();
      })();
    }
    try {
      const full = await this._fullPromises[file];
      this._fullCache[file] = full;
      const keys = Object.keys(this._fullCache);
      while (keys.length > 8) delete this._fullCache[keys.shift()];
      return full;
    } finally {
      delete this._fullPromises[file];
    }
  },
  async body(file, item) {
    const full = await this._full(file);
    const hit = (full.items || []).find(i =>
      (i.guid || i.link || i.title) === (item.guid || item.link || item.title));
    return hit ? hit.desc_html : '';
  },
};
/* ADAPTER:END */

/* ---------- persistence ---------- */
function feedOfKey(k) { const i = k.indexOf('::'); return i < 0 ? '' : k.slice(0, i); }
function guidKey(feedFile, guid) { return feedFile + '::' + guid; }
function itemKey(feedFile, it) { return guidKey(feedFile, it.guid || it.link || it.title); }

/* Feed-file renames. Read/starred keys embed the feed file, so a rename
   orphans every mark unless the keys migrate. This map is the migration
   record: old file -> current file. Add an entry here whenever a feed
   file is renamed (the reader subscription itself is the user's to
   update; their marks are ours to keep). */
const FEED_ALIASES = {
  // Scene split (2026-12-24): one old file, two new ones -- marks
  // migrate to the movies side; episode GUIDs there never match, so
  // episode marks simply do not carry in the web reader.
  'reddit-scenereleases.xml': 'predb-movies.xml',
  'predb-releases.xml': 'predb-movies.xml',
  // Mirror failover (2026-12-20): each duplicate pair collapsed to one
  // feed; both old files migrate their marks to it. Item GUIDs also
  // changed to identity GUIDs, so existing items still reshuffle once.
  'filmehd-cc-filme.xml': 'filmehd-movies.xml',
  'serialeonline-movies.xml': 'filmehd-movies.xml',
  'filmehd-cc-seriale.xml': 'filmehd-episodes.xml',
  'serialeonline-episodes.xml': 'filmehd-episodes.xml',
  'fsonline-film.xml': 'fsonline-movies.xml',
  'seriale-online-movies.xml': 'fsonline-movies.xml',
  'fsonline-episoade.xml': 'fsonline-episodes.xml',
  'seriale-online-episodes.xml': 'fsonline-episodes.xml',
};
function aliasFeedFile(file) { return FEED_ALIASES[file] || file; }
function aliasKey(k) {
  const file = feedOfKey(k);
  const mapped = FEED_ALIASES[file];
  return mapped ? mapped + k.slice(file.length) : k;
}

/* Multi-tab safety: each tab remembers the set it last saw (its
   baseline). A save applies only this tab's intended adds/removes --
   the diff against the baseline -- onto whatever is currently stored,
   so a stale tab can no longer turn another tab's fresh marks into
   tombstoned removals. The storage listener below keeps baselines
   honest when another tab writes. */
let readBaseline = null;
let starBaseline = null;
function applyIntendedDiff(stored, baseline, next) {
  const result = new Set(stored);
  next.forEach(k => { if (!baseline.has(k)) result.add(k); });
  baseline.forEach(k => { if (!next.has(k)) result.delete(k); });
  return result;
}
function readSet() { try { return new Set(JSON.parse(localStorage.getItem(KEY + 'set') || '[]')); } catch (e) { return new Set(); } }
function saveSet(s) {
  const stored = readSet();
  const result = readBaseline
    ? applyIntendedDiff(stored, readBaseline, s) : new Set(s);
  trackStateDiff('read', stored, result);
  READ = result;
  readBaseline = new Set(result);
  try { localStorage.setItem(KEY + 'set', JSON.stringify([...result])); } catch (e) {}
  scheduleSync();
}
let READ = readSet();
readBaseline = new Set(READ);

/* Starred state, same key shape as READ (feed file + guid). Unlike READ,
   STARRED is never pruned against the current feed contents: a star is
   a save, and the snapshot below is what makes the save durable. */
const STAR_KEY = 'localreader.starred';
function starSet() { try { return new Set(JSON.parse(localStorage.getItem(STAR_KEY) || '[]')); } catch (e) { return new Set(); } }
function saveStars() {
  const stored = starSet();
  const result = starBaseline
    ? applyIntendedDiff(stored, starBaseline, STARRED) : new Set(STARRED);
  trackStateDiff('starred', stored, result);
  STARRED = result;
  starBaseline = new Set(result);
  try { localStorage.setItem(STAR_KEY, JSON.stringify([...result])); } catch (e) {}
  scheduleSync();
}
let STARRED = starSet();
starBaseline = new Set(STARRED);

/* Starred-item snapshots: feed/guid/title/link/date/snippet/thumb
   captured when an item is starred (or first seen starred), stored and
   synced alongside the star keys. When the item ages out of its feed --
   or the feed itself is renamed/removed -- the Starred section renders
   the snapshot instead of deleting the save. Unstarring deletes the
   snapshot. Writes are read-modify-write per key so two tabs starring
   different items cannot overwrite each other's snapshots. */
const SNAP_KEY = 'localreader.starredSnapshots';
const SNAP_MAX = 5000;
function cleanSnapshot(key, raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const str = (v, cap) => (typeof v === 'string' ? v.slice(0, cap) : '');
  const httpUrl = (v) => {
    const s = str(v, 2000);
    return /^https?:\/\//i.test(s) ? s : '';
  };
  const feed = str(raw.feed, 200) || feedOfKey(key);
  const title = str(raw.title, 500);
  if (!feed || !title) return null;
  let starredAt = Number(raw.starredAt);
  if (!Number.isFinite(starredAt) || starredAt < 0) starredAt = 0;
  starredAt = Math.min(starredAt, Date.now());
  return {
    feed: aliasFeedFile(feed),
    guid: str(raw.guid, 600),
    title: title,
    link: httpUrl(raw.link),
    date: str(raw.date, 40),
    snippet: str(raw.snippet, 1000),
    thumb: httpUrl(raw.thumb),
    author: str(raw.author, 200),
    feedName: str(raw.feedName, 200),
    starredAt: starredAt,
  };
}
function cleanSnapshots(raw) {
  const out = {};
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
  for (const [k, v] of Object.entries(raw)) {
    if (Object.keys(out).length >= SNAP_MAX) break;
    if (typeof k !== 'string' || k.length > 600 || !k.includes('::')) continue;
    const snap = cleanSnapshot(aliasKey(k), v);
    if (snap) out[aliasKey(k)] = snap;
  }
  return out;
}
function loadSnapshots() {
  try { return cleanSnapshots(JSON.parse(localStorage.getItem(SNAP_KEY) || '{}')); }
  catch (e) { return {}; }
}
let STARRED_SNAPSHOTS = loadSnapshots();
function persistSnapshots() {
  try { localStorage.setItem(SNAP_KEY, JSON.stringify(STARRED_SNAPSHOTS)); }
  catch (e) {}
}
function snapshotFromItem(feed, it) {
  return cleanSnapshot(itemKey(feed.file, it), {
    feed: feed.file,
    guid: it.guid || it.link || it.title,
    title: it.title || '',
    link: it.link || '',
    date: it.date || '',
    snippet: it.snippet || '',
    thumb: it.thumb || '',
    author: it.author || '',
    feedName: feed.name || feed.title || feed.file,
    starredAt: Date.now(),
  });
}
function rememberStarred(feed, it) {
  const key = itemKey(feed.file, it);
  const snap = snapshotFromItem(feed, it);
  if (!snap) return;
  // Read-modify-write: merge into the stored map so a concurrent tab's
  // snapshots survive this write.
  const stored = loadSnapshots();
  const existing = stored[key];
  stored[key] = existing && existing.starredAt
    ? { ...snap, starredAt: existing.starredAt } : snap;
  STARRED_SNAPSHOTS = stored;
  persistSnapshots();
  scheduleSync();
}
function forgetStarred(key) {
  const stored = loadSnapshots();
  delete stored[key];
  STARRED_SNAPSHOTS = stored;
  persistSnapshots();
  scheduleSync();
}
/* Backfill snapshots for stars recorded before snapshots existed (or
   synced from a device that had none): any starred item a loaded feed
   still contains gets its snapshot captured before it can age out. */
function backfillSnapshots(feed) {
  if (!feed || !feed.items) return;
  let changed = false;
  const stored = loadSnapshots();
  for (const it of feed.items) {
    const key = itemKey(feed.file, it);
    if (STARRED.has(key) && !stored[key]) {
      const snap = snapshotFromItem(feed, it);
      if (snap) { stored[key] = snap; changed = true; }
    }
  }
  if (changed) {
    STARRED_SNAPSHOTS = stored;
    persistSnapshots();
    scheduleSync();
  }
}

const SEEN_KEY = 'localreader.seen';
function seenMap() { try { return JSON.parse(localStorage.getItem(SEEN_KEY) || 'null'); } catch (e) { return null; } }
function saveSeen(m) { try { localStorage.setItem(SEEN_KEY, JSON.stringify(m)); } catch (e) {} }

const LAYOUTS = ['list', 'expanded', 'column', 'card', 'magazine'];
/* Layout/density/sort/group are GLOBAL sticky preferences: changing one
   anywhere applies to every feed and section and survives reload.
   (Phase 2 stored them per feed/section, so picking Ultra on one feed
   silently reverted to Comfort on the next -- Ionut's bug report. The
   old per-context blob migrates: Newsfeed's entry wins, else the first
   stored entry.) */
const VIEW_KEY = 'localreader.views';
const VIEW_DEFAULTS = { layout: 'magazine', density: 'comfort', sort: 'newest', group: 'none' };
function cleanView(v) {
  v = v || {};
  return {
    layout: LAYOUTS.includes(v.layout) ? v.layout : VIEW_DEFAULTS.layout,
    density: ['comfort', 'compact', 'ultra'].includes(v.density) ? v.density : 'comfort',
    sort: v.sort === 'oldest' ? 'oldest' : 'newest',
    group: ['date', 'feed'].includes(v.group) ? v.group : 'none',
  };
}
function loadViews() {
  let raw;
  try { raw = JSON.parse(localStorage.getItem(VIEW_KEY) || '{}') || {}; }
  catch (e) { raw = {}; }
  if (raw.global) return { global: cleanView(raw.global) };
  const legacy = raw['section:newsfeed'] || Object.values(raw)[0];
  return { global: cleanView(legacy) };
}
function viewFor() { return loadViews().global; }
function saveView(view) {
  try {
    localStorage.setItem(VIEW_KEY, JSON.stringify({ global: cleanView(view) }));
  } catch (e) {}
  touchSettings();
  scheduleSync();
}
const MODE_KEY = 'localreader.mode';
function storedMode() {
  try { return localStorage.getItem(MODE_KEY) === 'all' ? 'all' : 'unread'; }
  catch (e) { return 'unread'; }
}
/* Sidebar feed filter: Updated (only feeds with unread) is the default,
   Inoreader-style; All shows every feed. The choice is sticky/global. */
const UPDATED_KEY = 'localreader.updatedOnly';
function storedUpdatedOnly() {
  try { return localStorage.getItem(UPDATED_KEY) !== '0'; }
  catch (e) { return true; }
}
function applyUpdatedOnly(on) {
  STATE.unreadOnly = !!on;
  document.querySelectorAll('#feed-filter button').forEach(b => {
    const active = (b.dataset.updated === 'updated') === STATE.unreadOnly;
    b.classList.toggle('on', active);
    b.setAttribute('aria-pressed', String(active));
  });
  const box = document.getElementById('unread-only');
  if (box) box.checked = STATE.unreadOnly;
}
function setUpdatedOnly(on) {
  applyUpdatedOnly(on);
  try { localStorage.setItem(UPDATED_KEY, STATE.unreadOnly ? '1' : '0'); }
  catch (e) {}
  touchSettings(); scheduleSync();
  renderTree();
}
const SCROLL_KEY = 'localreader.scrollmark';
function scrollMarkPref() {
  try { const v = localStorage.getItem(SCROLL_KEY); return v === null ? null : v === '1'; }
  catch (e) { return null; }
}
/* Unread expiry: articles older than 30 days count as read (Inoreader
   semantics) without polluting READ, so All still shows them. */
const EXPIRY_DAYS = 30;
function isExpiredDate(dateStr, nowMs) {
  if (!dateStr) return false;
  const t = Date.parse(String(dateStr).replace(' ', 'T'));
  if (Number.isNaN(t)) return false;
  return (nowMs || Date.now()) - t > EXPIRY_DAYS * 86400000;
}
/* ---------- library: custom folders / rename / hide / saved / mutes ----------
   The reader's own organisation layer over the published folders.
   Static and local: stored in localStorage, synced through the same
   Gist snapshot as read state (last-write-wins by libraryAt, like
   settings), and applied as a view over STATE.toc -- the published
   manifest is never rewritten, so a feed rename/hide cannot corrupt
   read/starred keys (they key on the feed file, not the name). */
const LIBRARY_KEY = 'localreader.library';
const LIBRARY_AT_KEY = 'localreader.libraryAt';
function cleanLibrary(raw) {
  const out = { folders: [], overrides: {}, savedSearches: [], mutes: [] };
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
  const str = (v, max) => typeof v === 'string' ? v.trim().slice(0, max) : '';
  if (Array.isArray(raw.folders)) {
    for (const f of raw.folders.slice(0, 100)) {
      if (!f || typeof f !== 'object') continue;
      const id = str(f.id, 80), name = str(f.name, 80);
      if (id && name && !out.folders.some(x => x.id === id)) {
        out.folders.push({ id: id, name: name });
      }
    }
  }
  const folderIds = new Set(out.folders.map(f => f.id));
  if (raw.overrides && typeof raw.overrides === 'object'
      && !Array.isArray(raw.overrides)) {
    for (const [file, o] of Object.entries(raw.overrides).slice(0, 500)) {
      if (!o || typeof o !== 'object' || file.length > 200) continue;
      const entry = {};
      const name = str(o.name, 120);
      if (name) entry.name = name;
      if (o.hidden === true) entry.hidden = true;
      if (typeof o.folder === 'string' && folderIds.has(o.folder)) {
        entry.folder = o.folder;
      }
      if (Object.keys(entry).length) out.overrides[file] = entry;
    }
  }
  if (Array.isArray(raw.savedSearches)) {
    for (const q of raw.savedSearches.slice(0, 100)) {
      if (!q || typeof q !== 'object') continue;
      const id = str(q.id, 80), query = str(q.query, 200);
      const name = str(q.name, 80) || query;
      if (id && query && !out.savedSearches.some(x => x.id === id)) {
        out.savedSearches.push({ id: id, name: name, query: query });
      }
    }
  }
  if (Array.isArray(raw.mutes)) {
    for (const term of raw.mutes.slice(0, 200)) {
      const t = str(term, 80).toLowerCase();
      if (t && !out.mutes.includes(t)) out.mutes.push(t);
    }
  }
  return out;
}
function loadLibrary() {
  try { return cleanLibrary(JSON.parse(localStorage.getItem(LIBRARY_KEY) || 'null')); }
  catch (e) { return cleanLibrary(null); }
}
let LIBRARY = loadLibrary();
function libraryAt() {
  try {
    const v = Number(localStorage.getItem(LIBRARY_AT_KEY)) || 0;
    return v > 0 ? clampStamp(v) : 0;
  } catch (e) { return 0; }
}
function saveLibrary() {
  LIBRARY = cleanLibrary(LIBRARY);
  try {
    localStorage.setItem(LIBRARY_KEY, JSON.stringify(LIBRARY));
    localStorage.setItem(LIBRARY_AT_KEY, String(Date.now()));
  } catch (e) {}
  if (typeof scheduleSync === 'function') scheduleSync();
  if (typeof renderLibraryUi === 'function') renderLibraryUi();
  if (STATE.toc && typeof renderTree === 'function') {
    renderTree();
    if (typeof renderNews === 'function') renderNews();
  }
}
function newLibraryId(prefix) {
  return prefix + '-' + Date.now().toString(36) + '-'
    + Math.random().toString(36).slice(2, 8);
}
/* The sidebar/aggregate view of the TOC: hidden feeds out, renames
   applied, feeds assigned to a custom folder moved there (custom
   folders show even when empty, so a new one is visible to fill). */
function effectiveToc() {
  if (!STATE.toc) return [];
  const custom = new Map(LIBRARY.folders.map(f => [f.id, { folder: f.name, customId: f.id, feeds: [] }]));
  const groups = [];
  for (const group of STATE.toc) {
    const kept = [];
    for (const feed of group.feeds) {
      const o = LIBRARY.overrides[feed.file] || {};
      if (o.hidden) continue;
      const meta = o.name ? { ...feed, name: o.name } : feed;
      if (o.folder && custom.has(o.folder)) custom.get(o.folder).feeds.push(meta);
      else kept.push(meta);
    }
    if (kept.length) groups.push({ folder: group.folder, feeds: kept });
  }
  return groups.concat([...custom.values()]);
}
function rawFeedMetas() {
  return STATE.toc ? STATE.toc.flatMap(g => g.feeds) : [];
}
function isMuted(entry) {
  if (!LIBRARY.mutes.length) return false;
  const hay = (entry.it.title + ' ' + (entry.it.snippet || '')).toLowerCase();
  return LIBRARY.mutes.some(term => hay.includes(term));
}

/* ---------- sync (optional, off by default) ----------
   Cross-device state via a private GitHub Gist the user owns. No backend
   of ours exists; the token the user pastes in Options is stored only in
   this browser's localStorage, sent only to api.github.com as an
   Authorization header, and never written into the synced snapshot, a
   URL, or a log. Merge semantics: read/starred are per-key
   last-event-wins -- every add/remove records a timestamp (tombstones),
   so marking unread on the phone un-marks it on the desktop instead of
   the union resurrecting it. Legacy keys with no timestamp count as
   time 0. Settings (theme/mode/view/text size/scroll-mark) are
   last-write-wins by their settings timestamp. */
const SYNC_KEY = 'localreader.sync';
const EVENTS_KEY = 'localreader.stateEvents';
const SETTINGS_AT_KEY = 'localreader.settingsAt';
const SYNC_FILE = 'reader-state.json';
const SYNC_MAX_KEYS = 200000;
let syncTimer = null;
let syncInFlight = false;
let syncDirty = false;
/* Bumped on connect/disconnect. An in-flight sync captures the
   generation it started in; if it changed (the user disconnected, or
   reconnected with another token) the sync aborts instead of writing
   the old token/config back over the wipe. */
let syncGeneration = 0;

/* A timestamp from a device with a fast clock would win every merge
   until real time caught up. Clamp future stamps to now (sign kept:
   negative is a tombstone), with a small skew allowance. */
function clampStamp(v) {
  const cap = Date.now() + 5 * 60000;
  return Math.abs(v) > cap ? Math.sign(v) * Date.now() : v;
}
function stateEvents() {
  try {
    const raw = JSON.parse(localStorage.getItem(EVENTS_KEY) || '{}') || {};
    const clean = (m) => {
      const out = {};
      if (m && typeof m === 'object') {
        for (const [k, v] of Object.entries(m)) {
          if (typeof k === 'string' && k.includes('::') && Number.isFinite(v)) {
            const key = aliasKey(k);
            const stamp = clampStamp(v);
            // Alias migration can collide two keys; latest event wins.
            if (!(key in out) || Math.abs(stamp) >= Math.abs(out[key])) {
              out[key] = stamp;
            }
          }
        }
      }
      return out;
    };
    return { read: clean(raw.read), starred: clean(raw.starred) };
  } catch (e) { return { read: {}, starred: {} }; }
}
function saveStateEvents(ev) {
  // Prune tombstones/adds older than 90 days: the item has aged out of
  // every feed long before that, and the map must not grow without bound.
  const cutoff = Date.now() - 90 * 86400000;
  for (const kind of ['read', 'starred']) {
    for (const k of Object.keys(ev[kind])) {
      if (Math.abs(ev[kind][k]) < cutoff) delete ev[kind][k];
    }
  }
  try { localStorage.setItem(EVENTS_KEY, JSON.stringify(ev)); } catch (e) {}
}
/* Record adds/removes with timestamps. Called from saveSet/saveStars
   with the stored set and the merged result, so only this tab's
   intended changes (see applyIntendedDiff) become events -- another
   tab's marks are neither re-stamped nor tombstoned. Pruning an
   aged-out READ key records a remove -- harmless, it only stops a
   stale device resurrecting a mark for an item that no longer exists.
   STARRED keys are never pruned, so no star tombstone is ever written
   by anything but an explicit unstar. */
function trackStateDiff(kind, before, after) {
  const ev = stateEvents();
  const now = Date.now();
  let changed = false;
  after.forEach(k => {
    if (!before.has(k)) { ev[kind][k] = now; changed = true; }
  });
  before.forEach(k => {
    if (!after.has(k)) { ev[kind][k] = -now; changed = true; }
  });
  if (changed) saveStateEvents(ev);
}
function settingsAt() {
  try {
    const v = Number(localStorage.getItem(SETTINGS_AT_KEY)) || 0;
    return v > 0 ? clampStamp(v) : 0;
  } catch (e) { return 0; }
}
function touchSettings() {
  try { localStorage.setItem(SETTINGS_AT_KEY, String(Date.now())); } catch (e) {}
}
function currentSettings() {
  let theme = 'catppuccin';
  try {
    const t = localStorage.getItem('rss-player-theme');
    if (['dark', 'midnight', 'slate', 'catppuccin', 'light'].includes(t)) theme = t;
  } catch (e) {}
  let textSize = 16;
  try { textSize = Math.min(22, Math.max(13, parseInt(localStorage.getItem('localreader.textsize'), 10) || 16)); } catch (e) {}
  return {
    theme: theme, mode: storedMode(), view: viewFor(),
    scrollMark: scrollMarkPref(), textSize: textSize,
  };
}
function exportState() {
  return {
    version: 4, exported: new Date().toISOString(),
    read: [...READ], starred: [...STARRED], views: loadViews(),
    starredSnapshots: STARRED_SNAPSHOTS,
    events: stateEvents(), settings: currentSettings(),
    settingsAt: settingsAt(),
    library: cleanLibrary(LIBRARY), libraryAt: libraryAt(),
  };
}
/* Validate an untrusted snapshot (gist content, imported file). Returns a
   cleaned copy or null. Caps keep a hostile/corrupt gist from wedging
   localStorage; keys must look like feed::guid. The token is never part
   of a snapshot, and a snapshot carrying one is treated as junk. */
function cleanSyncState(data, strict) {
  strict = strict !== false;
  if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
  if (strict && ('token' in data || 'sync' in data)) return null;
  const cleanKeys = (arr) => {
    if (!Array.isArray(arr)) return strict ? null : [];
    if (arr.length > SYNC_MAX_KEYS) return null;
    const out = [];
    for (const k of arr) {
      if (typeof k !== 'string' || k.length > 600 || !k.includes('::')) {
        if (strict) return null;
        continue;  // import filters junk entries, gist sync rejects the file
      }
      // Feed-alias migration applies to synced/imported keys too, so a
      // device still holding pre-rename keys converges instead of
      // resurrecting the old feed file's marks.
      out.push(aliasKey(k));
    }
    return [...new Set(out)];
  };
  const read = cleanKeys(data.read || []);
  const starred = cleanKeys(data.starred || []);
  if (!read || !starred) return null;
  const cleanEvents = (m) => {
    const out = {};
    if (!m || typeof m !== 'object' || Array.isArray(m)) return out;
    const entries = Object.entries(m);
    if (entries.length > SYNC_MAX_KEYS) return null;
    for (const [k, v] of entries) {
      if (typeof k !== 'string' || k.length > 600 || !k.includes('::')
          || !Number.isFinite(v)) return null;
      const key = aliasKey(k);
      const stamp = clampStamp(v);
      if (!(key in out) || Math.abs(stamp) >= Math.abs(out[key])) {
        out[key] = stamp;
      }
    }
    return out;
  };
  const evRaw = (data.events && typeof data.events === 'object') ? data.events : {};
  const evRead = cleanEvents(evRaw.read);
  const evStar = cleanEvents(evRaw.starred);
  if (!evRead || !evStar) return null;
  let settings = null;
  if (data.settings && typeof data.settings === 'object') {
    const st = data.settings;
    settings = {
      theme: ['dark', 'midnight', 'slate', 'catppuccin', 'light'].includes(st.theme)
        ? st.theme : 'catppuccin',
      mode: st.mode === 'all' ? 'all' : 'unread',
      view: cleanView(st.view),
      scrollMark: typeof st.scrollMark === 'boolean' ? st.scrollMark : null,
      textSize: Math.min(22, Math.max(13, parseInt(st.textSize, 10) || 16)),
    };
  }
  return {
    version: 4, read: read, starred: starred,
    library: cleanLibrary(data.library),
    libraryAt: Number.isFinite(data.libraryAt) && data.libraryAt > 0
      ? clampStamp(data.libraryAt) : 0,
    // Invalid snapshot entries are dropped, not fatal: the star keys
    // still merge, and a snapshot can be recaptured while the item is
    // still in its feed.
    starredSnapshots: cleanSnapshots(data.starredSnapshots),
    events: { read: evRead, starred: evStar },
    settings: settings,
    settingsAt: Number.isFinite(data.settingsAt) && data.settingsAt > 0
      ? clampStamp(data.settingsAt) : 0,
  };
}
/* Merge two cleaned snapshots. Per key, the latest event wins: a positive
   timestamp is an add, negative is a remove (tombstone). A key present in
   a set with no event counts as added at time 0 (legacy state), so any
   real event beats it. Settings: newer settingsAt wins wholesale. */
function mergeSyncStates(local, remote) {
  const mergeKind = (lKeys, rKeys, lEv, rEv) => {
    const events = {};
    const keys = new Set([...lKeys, ...rKeys,
      ...Object.keys(lEv), ...Object.keys(rEv)]);
    const present = [];
    keys.forEach(k => {
      const lt = k in lEv ? lEv[k] : (lKeys.includes(k) ? 0 : null);
      const rt = k in rEv ? rEv[k] : (rKeys.includes(k) ? 0 : null);
      let winner;
      if (lt === null) winner = rt;
      else if (rt === null) winner = lt;
      else if (Math.abs(lt) !== Math.abs(rt)) {
        winner = Math.abs(lt) > Math.abs(rt) ? lt : rt;
      } else {
        // Same-millisecond add vs remove on two devices: the remove
        // wins deterministically on every device, so merges converge
        // instead of depending on which side was "local".
        winner = Math.min(lt, rt);
      }
      if (winner !== 0) events[k] = winner;
      if (winner >= 0) present.push(k);
    });
    return { keys: present.sort(), events: events };
  };
  const read = mergeKind(local.read, remote.read,
    local.events.read, remote.events.read);
  const starred = mergeKind(local.starred, remote.starred,
    local.events.starred, remote.events.starred);
  // Snapshots union by key (newer starredAt wins; ties keep the richer
  // snippet), then drop snapshots whose star did not survive the merge
  // -- an unstar on any device deletes the saved copy everywhere.
  const snapshots = {};
  for (const source of [local.starredSnapshots, remote.starredSnapshots]) {
    for (const [k, snap] of Object.entries(source || {})) {
      const existing = snapshots[k];
      if (!existing || snap.starredAt > existing.starredAt
          || (snap.starredAt === existing.starredAt
              && (snap.snippet || '').length > (existing.snippet || '').length)) {
        snapshots[k] = snap;
      }
    }
  }
  for (const k of Object.keys(snapshots)) {
    if (!starred.keys.includes(k)) delete snapshots[k];
  }
  const remoteSettingsNewer = remote.settings
    && remote.settingsAt > local.settingsAt;
  // Library (custom folders/renames/hides/saved/mutes) merges
  // last-write-wins wholesale, like settings: it is one person's
  // organisation, and per-entry merging would resurrect deletions.
  const remoteLibraryNewer = (remote.libraryAt || 0) > (local.libraryAt || 0);
  return {
    version: 4, exported: new Date().toISOString(),
    library: remoteLibraryNewer ? remote.library : local.library,
    libraryAt: Math.max(local.libraryAt || 0, remote.libraryAt || 0),
    read: read.keys, starred: starred.keys,
    starredSnapshots: snapshots,
    events: { read: read.events, starred: starred.events },
    settings: remoteSettingsNewer ? remote.settings : local.settings,
    settingsAt: Math.max(local.settingsAt, remote.settingsAt),
    views: { global: (remoteSettingsNewer ? remote.settings : local.settings)
      ? (remoteSettingsNewer ? remote.settings : local.settings).view
      : viewFor() },
  };
}
function applySyncState(state) {
  READ = new Set(state.read);
  STARRED = new Set(state.starred);
  readBaseline = new Set(READ);
  starBaseline = new Set(STARRED);
  STARRED_SNAPSHOTS = cleanSnapshots(state.starredSnapshots);
  LIBRARY = cleanLibrary(state.library);
  try {
    localStorage.setItem(LIBRARY_KEY, JSON.stringify(LIBRARY));
    localStorage.setItem(LIBRARY_AT_KEY, String(state.libraryAt || 0));
  } catch (e) {}
  if (typeof renderLibraryUi === 'function') renderLibraryUi();
  saveStateEvents(state.events);
  try {
    localStorage.setItem(KEY + 'set', JSON.stringify([...READ]));
    localStorage.setItem(STAR_KEY, JSON.stringify([...STARRED]));
    localStorage.setItem(SNAP_KEY, JSON.stringify(STARRED_SNAPSHOTS));
  } catch (e) {}
  if (state.settings) {
    const st = state.settings;
    try {
      localStorage.setItem('rss-player-theme', st.theme);
      localStorage.setItem(MODE_KEY, st.mode);
      localStorage.setItem(VIEW_KEY, JSON.stringify({ global: cleanView(st.view) }));
      if (st.scrollMark === null) localStorage.removeItem(SCROLL_KEY);
      else localStorage.setItem(SCROLL_KEY, st.scrollMark ? '1' : '0');
      localStorage.setItem('localreader.textsize', String(st.textSize));
      localStorage.setItem(SETTINGS_AT_KEY, String(state.settingsAt || 0));
    } catch (e) {}
    if (typeof document !== 'undefined') {
      document.documentElement.dataset.theme = st.theme;
      const sel = document.getElementById('themeSelect');
      if (sel) sel.value = st.theme;
    }
  }
}
function importState(data) {
  const remote = cleanSyncState(data, false);
  if (!remote) throw new Error('not a state file');
  // A v1 export has no events/settings: union semantics via time-0 adds,
  // and local settings survive (remote settingsAt is 0).
  if (!data.events && data.views && typeof data.views === 'object') {
    const imported = data.views.global
      || data.views['section:newsfeed'] || Object.values(data.views)[0];
    if (imported) {
      remote.settings = { ...currentSettings(), view: cleanView(imported) };
      remote.settingsAt = settingsAt() + 1;
    }
  }
  const merged = mergeSyncStates(cleanSyncState(exportState()), remote);
  applySyncState(merged);
  scheduleSync();
  return { read: READ.size, starred: STARRED.size };
}
function syncConfig() {
  try {
    const raw = JSON.parse(localStorage.getItem(SYNC_KEY) || 'null');
    if (!raw || typeof raw.token !== 'string' || !raw.token) return null;
    return {
      token: raw.token,
      gistId: typeof raw.gistId === 'string' ? raw.gistId : '',
      lastSync: Number(raw.lastSync) || 0,
    };
  } catch (e) { return null; }
}
function saveSyncConfig(cfg) {
  try {
    if (!cfg) localStorage.removeItem(SYNC_KEY);
    else localStorage.setItem(SYNC_KEY, JSON.stringify(cfg));
  } catch (e) {}
}
function scheduleSync() {
  if (!syncConfig()) return;
  syncDirty = true;
  if (syncTimer) clearTimeout(syncTimer);
  syncTimer = setTimeout(() => { syncNow('change').catch(() => {}); }, 4000);
}
async function gistRequestFull(cfg, method, path, body, extraHeaders) {
  const res = await fetch('https://api.github.com' + path, {
    method: method,
    headers: {
      'Authorization': 'Bearer ' + cfg.token,
      'Accept': 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      ...(body ? { 'Content-Type': 'application/json' } : {}),
      ...(extraHeaders || {}),
    },
    body: body ? JSON.stringify(body) : undefined,
    cache: 'no-store',
  });
  if (res.status === 304) return { status: 304, data: null, etag: null };
  if (!res.ok) {
    const hint = res.status === 401 || res.status === 403
      ? 'token rejected -- check it has Gist read/write access and has not expired'
      : res.status === 404 ? 'gist not found (deleted?)'
      : 'GitHub API HTTP ' + res.status;
    throw new Error(hint);
  }
  return {
    status: res.status,
    data: await res.json(),
    etag: res.headers && res.headers.get ? res.headers.get('ETag') : null,
  };
}
async function gistRequest(cfg, method, path, body) {
  return (await gistRequestFull(cfg, method, path, body)).data;
}
/* Every gist carrying the sync file. Two devices connecting at the same
   moment can each create one (split-brain); the caller merges all of
   them and converges on the oldest as canonical. */
async function findSyncGists(cfg) {
  const gists = await gistRequest(cfg, 'GET', '/gists?per_page=100');
  return (Array.isArray(gists) ? gists : [])
    .filter(g => g && g.id && g.files && g.files[SYNC_FILE])
    .sort((a, b) => String(a.created_at || '').localeCompare(
      String(b.created_at || '')) || String(a.id).localeCompare(String(b.id)));
}
/* One gist's synced state, or null when it carries no usable file yet.
   A truncated file (GitHub caps inline content at 1 MB) is fetched via
   its raw_url -- host-validated, and WITHOUT the Authorization header:
   the token only ever goes to api.github.com. Unparseable content is an
   error, never an excuse to overwrite the remote with local state. */
async function fetchGistState(cfg, gistId) {
  const full = await gistRequestFull(
    cfg, 'GET', '/gists/' + encodeURIComponent(gistId));
  const gist = full.data;
  const file = gist && gist.files && gist.files[SYNC_FILE];
  if (!file) return { state: null, etag: full.etag };
  let content = typeof file.content === 'string' ? file.content : null;
  if (file.truncated) {
    const raw = String(file.raw_url || '');
    let host = '';
    try { host = new URL(raw).hostname; } catch (e) {}
    if (host !== 'gist.githubusercontent.com') {
      throw new Error('synced file is truncated and its raw URL is untrusted');
    }
    const res = await fetch(raw, { cache: 'no-store' });
    if (!res.ok) throw new Error('could not fetch the full synced file');
    content = await res.text();
  }
  if (content === null) return { state: null, etag: full.etag };
  let parsed;
  try { parsed = JSON.parse(content); }
  catch (e) { throw new Error('synced file is not valid reader state'); }
  const state = cleanSyncState(parsed);
  if (!state) throw new Error('synced file is not valid reader state');
  return { state: state, etag: full.etag };
}
/* Pull, merge, push. Returns a status string for the Options dialog.
   Never throws the token into an error message or the snapshot.

   Race handling: before pushing, the canonical gist is revalidated
   with its ETag; if another device wrote in between, the fresh remote
   is merged and the push retried (bounded), instead of the PATCH
   silently overwriting that device's marks. Split-brain gists found on
   connect/load/manual sync are all merged and all rewritten with the
   merged state, so whichever one a device still points at converges. */
async function syncNow(reason) {
  const cfg = syncConfig();
  if (!cfg) return 'off';
  if (syncInFlight) { syncDirty = true; return 'busy'; }
  const generation = syncGeneration;
  const stillCurrent = () => {
    const now = syncConfig();
    return generation === syncGeneration && now && now.token === cfg.token;
  };
  syncInFlight = true;
  try {
    let gistIds = cfg.gistId ? [cfg.gistId] : [];
    if (!cfg.gistId || reason !== 'change') {
      const found = await findSyncGists(cfg);
      if (!stillCurrent()) return 'aborted';
      if (found.length) {
        // Canonical first (oldest); a stored id that still exists stays
        // in the list so it gets the merged rewrite too.
        gistIds = found.map(g => g.id);
        if (cfg.gistId && !gistIds.includes(cfg.gistId)) {
          gistIds.push(cfg.gistId);
        }
      }
    }
    let merged = cleanSyncState(exportState());
    let canonicalEtag = null;
    for (const gistId of gistIds) {
      const remote = await fetchGistState(cfg, gistId);
      if (!stillCurrent()) return 'aborted';
      if (gistId === gistIds[0]) canonicalEtag = remote.etag;
      if (remote.state) merged = mergeSyncStates(merged, remote.state);
    }
    const local = cleanSyncState(exportState());
    const changed = JSON.stringify(merged.read) !== JSON.stringify(local.read)
      || JSON.stringify(merged.starred) !== JSON.stringify(local.starred)
      || JSON.stringify(merged.starredSnapshots)
        !== JSON.stringify(local.starredSnapshots)
      || merged.settingsAt !== local.settingsAt;
    if (changed) {
      applySyncState(merged);
      if (typeof renderTree === 'function' && STATE.toc) {
        applyMode(storedMode()); applyView(); renderTree(); renderNews();
      }
    }
    const payloadFor = (state) => ({
      description: 'Feed Reader state (read/starred/settings) -- managed by the reader, do not edit by hand',
      files: { [SYNC_FILE]: { content: JSON.stringify(state, null, 1) } },
    });
    if (!gistIds.length) {
      const created = await gistRequest(cfg, 'POST', '/gists',
        { ...payloadFor(merged), public: false });
      if (!stillCurrent()) return 'aborted';
      gistIds = [created.id];
    } else {
      // ETag revalidation loop on the canonical gist.
      for (let attempt = 0; attempt < 3 && canonicalEtag; attempt++) {
        const check = await gistRequestFull(
          cfg, 'GET', '/gists/' + encodeURIComponent(gistIds[0]), null,
          { 'If-None-Match': canonicalEtag });
        if (!stillCurrent()) return 'aborted';
        if (check.status === 304) break;
        const fresh = await fetchGistState(cfg, gistIds[0]);
        if (!stillCurrent()) return 'aborted';
        canonicalEtag = fresh.etag;
        if (fresh.state) {
          merged = mergeSyncStates(
            cleanSyncState(exportState()), fresh.state);
          applySyncState(merged);
          if (typeof renderTree === 'function' && STATE.toc) {
            applyMode(storedMode()); applyView(); renderTree(); renderNews();
          }
        }
      }
      for (const gistId of gistIds) {
        await gistRequest(cfg, 'PATCH',
          '/gists/' + encodeURIComponent(gistId), payloadFor(merged));
        if (!stillCurrent()) return 'aborted';
      }
    }
    if (!stillCurrent()) return 'aborted';
    saveSyncConfig({ token: cfg.token, gistId: gistIds[0], lastSync: Date.now() });
    syncDirty = false;
    if (typeof refreshSyncUi === 'function') refreshSyncUi();
    return 'ok';
  } finally {
    syncInFlight = false;
    if (syncDirty && syncConfig()) scheduleSync();
  }
}
/* Rewrite read/starred/event/snapshot keys for renamed feed files
   (FEED_ALIASES). Only when the new file is live and the old one is not:
   if both exist the rename has not happened (or was reverted) and the
   keys must stay put. Event timestamps are preserved exactly -- a
   migration that re-stamped "now" would beat a genuine unstar/unread
   recorded on another device after the rename. Writes go directly to
   storage (no diff/tombstone) and baselines reset to the migrated sets. */
function migrateFeedAliases(live) {
  const active = Object.entries(FEED_ALIASES)
    .filter(([oldFile, newFile]) => live.has(newFile) && !live.has(oldFile));
  if (!active.length) return false;
  const mapKey = (k) => {
    const file = feedOfKey(k);
    const hit = active.find(([oldFile]) => oldFile === file);
    return hit ? hit[1] + k.slice(file.length) : k;
  };
  const touches = (keys) => keys.some(k => mapKey(k) !== k);
  const ev = stateEvents();
  const snapKeys = Object.keys(STARRED_SNAPSHOTS);
  if (!touches([...READ]) && !touches([...STARRED])
      && !touches(Object.keys(ev.read)) && !touches(Object.keys(ev.starred))
      && !touches(snapKeys)) {
    return false;
  }
  READ = new Set([...READ].map(mapKey));
  STARRED = new Set([...STARRED].map(mapKey));
  readBaseline = new Set(READ);
  starBaseline = new Set(STARRED);
  for (const kind of ['read', 'starred']) {
    const next = {};
    for (const [k, v] of Object.entries(ev[kind])) {
      const key = mapKey(k);
      if (!(key in next) || Math.abs(v) >= Math.abs(next[key])) next[key] = v;
    }
    ev[kind] = next;
  }
  const snapshots = {};
  for (const [k, snap] of Object.entries(STARRED_SNAPSHOTS)) {
    snapshots[mapKey(k)] = { ...snap, feed: aliasFeedFile(snap.feed) };
  }
  STARRED_SNAPSHOTS = snapshots;
  saveStateEvents(ev);
  try {
    localStorage.setItem(KEY + 'set', JSON.stringify([...READ]));
    localStorage.setItem(STAR_KEY, JSON.stringify([...STARRED]));
    localStorage.setItem(SNAP_KEY, JSON.stringify(STARRED_SNAPSHOTS));
  } catch (e) {}
  scheduleSync();
  return true;
}

/* Reconcile stored read state with the feed list the backend just returned.
   Returns the number of feeds whose read state was reset, so the caller can say so.

   Two independent jobs, and the order matters:

   0. Migrate. Keys for renamed feed files move to the new file
      (FEED_ALIASES) before anything judges them against the live list.

   1. Prune READ keys for feeds that no longer exist, and -- when the
      backend supplies `guids` -- keys for items that have aged out of a
      feed that does. Without this localStorage grows without bound as
      old items fall off the end of a feed. STARRED keys are never
      pruned: the snapshot keeps an aged-out save renderable.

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
  migrateFeedAliases(live);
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
  // STARRED is deliberately NOT pruned here. A star is a save: when the
  // item ages out of its feed (or the feed is renamed/removed) the
  // snapshot keeps it in the Starred section, and only an explicit
  // unstar removes it. Pruning here used to delete the save and write a
  // tombstone that propagated the deletion to every synced device.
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
  return feed.items.filter(i => !READ.has(guidKey(feed.file, i.guid || i.link || i.title)) &&
    !isExpiredDate(i.date)).length;
}
function feedItems(feed) {
  return feed.items.map(i => ({ ...i,
    expired: isExpiredDate(i.date),
    read: READ.has(guidKey(feed.file, i.guid || i.link || i.title)) || isExpiredDate(i.date) }));
}
function isStarred(feedFile, it) { return STARRED.has(itemKey(feedFile, it)); }
/* Deterministic letter-tile colour per feed name (favicon substitute until
   build-time favicon caching lands; no third-party hotlinking). */
function tileHue(name) {
  let n = 0;
  for (const ch of String(name || '?')) n = (n * 31 + ch.codePointAt(0)) % 360;
  return n;
}
function tileHtml(name, cls) {
  const label = String(name || '?').trim();
  const initial = h(label.charAt(0) || '?');
  return '<span class="' + cls + '" aria-hidden="true" style="background:hsl(' +
    tileHue(label) + ' 45% 30%)">' + initial + '</span>';
}
/* Build-time favicon (data URI inlined by generate_reader; see
   scripts/feed_icons.py). Only a validated image data URI may render --
   anything else in the manifest is treated as no icon, so a poisoned
   manifest cannot smuggle a URL the reader would fetch. */
const ICON_OK = /^data:image\/(png|jpe?g|gif|webp|x-icon|svg\+xml);base64,[A-Za-z0-9+/=]+$/;
function feedIconHtml(fmeta) {
  if (fmeta.icon && ICON_OK.test(fmeta.icon)) {
    return '<img class="feed-icon" alt="" aria-hidden="true" src="' + h(fmeta.icon) + '">';
  }
  return tileHtml(fmeta.name, 'feed-tile');
}
function relTime(dateStr) {
  if (!dateStr) return '';
  const t = Date.parse(dateStr.replace(' ', 'T'));
  if (Number.isNaN(t)) return dateStr;
  const mins = Math.round((Date.now() - t) / 60000);
  if (mins < -60) return dateStr.slice(5, 16);
  if (mins < 1) return 'now';
  if (mins < 60) return mins + 'm';
  const hours = Math.round(mins / 60);
  if (hours < 24) return hours + 'h';
  const days = Math.round(hours / 24);
  if (days < 30) return days + 'd';
  return dateStr.slice(0, 10);
}
function allFeedMetas() { return effectiveToc().flatMap(g => g.feeds); }
function metaFor(file) {
  // Effective first (rename applied); raw fallback so a hidden feed
  // opened by deep link still shows its real name.
  return allFeedMetas().find(f => f.file === file)
    || rawFeedMetas().find(f => f.file === file) || null;
}
function metaFolder(file) {
  for (const g of effectiveToc()) {
    if (g.feeds.some(f => f.file === file)) return g.folder;
  }
  return null;
}
function applyView() {
  const v = viewFor();
  STATE.layout = v.layout; STATE.density = v.density;
  STATE.sort = v.sort; STATE.group = v.group;
  const set = (id, val) => { const el = document.getElementById(id); if (el) el.value = val; };
  set('layout-select', v.layout); set('density-select', v.density);
  set('sort-select', v.sort); set('group-select', v.group);
  const pref = scrollMarkPref();
  const box = document.getElementById('scroll-mark');
  if (box) box.checked = pref === null ? v.layout === 'expanded' : pref;
}
function persistView() {
  saveView({ layout: STATE.layout, density: STATE.density,
    sort: STATE.sort, group: STATE.group });
}
function sectionLabel() {
  if (STATE.section === 'search' && !STATE.current && !STATE.folder) {
    return STATE.searchName || ('Search: ' + STATE.query);
  }
  if (STATE.folder) return STATE.folder;
  if (STATE.current) {
    const m = metaFor(STATE.current);
    return m ? m.name : STATE.current;
  }
  const s = SECTIONS.find(x => x.id === STATE.section);
  return s ? s.label : 'Newsfeed';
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
    fmeta.guids.forEach((g, idx) => {
      const date = fmeta.dates ? fmeta.dates[idx] : '';
      if (!READ.has(guidKey(fmeta.file, g)) && !isExpiredDate(date)) n++;
    });
    return n;
  }
  return fmeta.unread_count;
}

function renderSections(totalUnread) {
  const nav = document.getElementById('sections');
  if (!nav) return;
  nav.innerHTML = '';
  const _now = new Date(); const todayStr = _now.getFullYear() + '-' + String(_now.getMonth()+1).padStart(2,'0') + '-' + String(_now.getDate()).padStart(2,'0');
  let todayCount = 0;
  for (const f of allFeedMetas()) {
    if (f.guids && f.dates) {
      f.guids.forEach((g, idx) => {
        if ((f.dates[idx] || '').startsWith(todayStr) &&
            !READ.has(guidKey(f.file, g))) todayCount++;
      });
    }
  }
  const counts = { newsfeed: totalUnread, today: todayCount || '', starred: STARRED.size || '' };
  for (const sec of SECTIONS) {
    const btn = document.createElement('button');
    const active = !STATE.current && !STATE.folder && STATE.section === sec.id;
    btn.className = 'section-item' + (active ? ' active' : '');
    btn.dataset.section = sec.id;
    if (active) btn.setAttribute('aria-current', 'true');
    btn.innerHTML = '<span aria-hidden="true">' + sec.icon + '</span>' + h(sec.label) +
      '<span class="s-count" aria-hidden="true">' + (counts[sec.id] || '') + '</span>';
    btn.onclick = () => selectSection(sec.id);
    nav.appendChild(btn);
  }
  for (const saved of LIBRARY.savedSearches) {
    const btn = document.createElement('button');
    const active = STATE.section === 'search' && STATE.query === saved.query
      && !STATE.current && !STATE.folder;
    btn.className = 'section-item' + (active ? ' active' : '');
    if (active) btn.setAttribute('aria-current', 'true');
    btn.innerHTML = '<span aria-hidden="true">⌕</span>' + h(saved.name);
    btn.title = 'Saved search: ' + saved.query;
    btn.onclick = () => selectSearch(saved.query, saved.name);
    nav.appendChild(btn);
  }
  document.querySelectorAll('#rail .rail-btn[data-rail]').forEach(b => {
    const id = b.dataset.rail;
    b.classList.toggle('on', !STATE.current && !STATE.folder && STATE.section === id);
  });
  document.querySelectorAll('#bottom-nav button[data-rail]').forEach(b => {
    const id = b.dataset.rail;
    b.classList.toggle('on', !STATE.current && !STATE.folder && STATE.section === id);
    if (!STATE.current && STATE.section === id) b.setAttribute('aria-current', 'true');
    else b.removeAttribute('aria-current');
  });
  const badge = document.getElementById('rail-badge');
  if (badge) {
    badge.hidden = !totalUnread;
    badge.textContent = totalUnread > 999 ? '999+' : String(totalUnread || '');
  }
  const title = document.getElementById('section-title');
  if (title) title.textContent = sectionLabel();
}

function renderTree() {
  const tree = document.getElementById('feed-tree');
  tree.innerHTML = '';
  let totalUnread = 0;
  for (const group of effectiveToc()) {
    const fU = group.feeds.reduce((a, f) => a + unreadFor(f), 0);
    totalUnread += fU;
    if (STATE.unreadOnly && !fU && STATE.folder !== group.folder &&
        !group.feeds.some(f => f.file === STATE.current)) continue;
    const folder = document.createElement('div');
    // Collapse state survives renderTree rebuilds (mark-read, sync,
    // refresh) and reloads: it is a choice the reader made, not a
    // property of the DOM node that happened to carry it.
    folder.className = 'folder' + (COLLAPSED.has(group.folder) ? ' collapsed' : '');
    // Chevron and folder name are separate buttons (Ionut, after
    // Inoreader): the chevron only expands/collapses the tree, the name
    // opens the aggregated folder view. Mark-read is its own button too,
    // so no interactive element nests inside another.
    const head = document.createElement('div');
    head.className = 'folder-head';
    const chevron = document.createElement('button');
    chevron.className = 'folder-chevron';
    chevron.setAttribute('aria-expanded', String(!COLLAPSED.has(group.folder)));
    chevron.setAttribute('aria-label', 'Expand or collapse ' + group.folder);
    chevron.innerHTML = '<span class="caret" aria-hidden="true">▼</span>';
    chevron.onclick = () => {
      const collapsed = folder.classList.toggle('collapsed');
      if (collapsed) COLLAPSED.add(group.folder); else COLLAPSED.delete(group.folder);
      saveCollapsed();
      chevron.setAttribute('aria-expanded', String(!collapsed));
    };
    const toggle = document.createElement('button');
    toggle.className = 'folder-toggle' + (STATE.folder === group.folder ? ' active' : '');
    if (STATE.folder === group.folder) toggle.setAttribute('aria-current', 'true');
    toggle.setAttribute('aria-label', group.folder + ' folder' +
      (fU ? ', ' + fU + ' unread' : ''));
    toggle.innerHTML = h(group.folder) +
      '<span class="folder-count" aria-hidden="true">' + (fU || '') + '</span>';
    toggle.onclick = () => selectFolder(group.folder);
    head.appendChild(chevron);
    head.appendChild(toggle);
    if (fU) {
      const folderMark = document.createElement('button');
      folderMark.className = 'folder-mark';
      folderMark.textContent = '✓';
      folderMark.title = 'Mark all as read';
      folderMark.setAttribute('aria-label', 'Mark all ' + group.folder + ' as read');
      folderMark.onclick = () => markFolderRead(group);
      head.appendChild(folderMark);
    }
    folder.appendChild(head);
    for (const fmeta of group.feeds) {
      const un = unreadFor(fmeta);
      if (STATE.unreadOnly && !un && STATE.current !== fmeta.file) continue;
      const btn = document.createElement('button');
      btn.className = 'feed-item' + (STATE.current === fmeta.file ? ' active' : '');
      btn.dataset.file = fmeta.file;
      btn.title = fmeta.name;
      if (STATE.current === fmeta.file) btn.setAttribute('aria-current', 'true');
      btn.setAttribute('aria-label', fmeta.name + (un ? ', ' + un + ' unread' : ''));
      btn.innerHTML =
        feedIconHtml(fmeta) +
        '<span class="fname" aria-hidden="true">' + h(fmeta.name) + '</span>' +
        (un ? '<span class="mark-read" aria-hidden="true" title="Mark all as read">✓</span>' : '') +
        '<span class="s-count" aria-hidden="true" style="margin-left:' + (un ? '2px' : 'auto') +
          ';font-size:0.75rem;color:var(--muted)">' + (un || '') + '</span>';
      btn.onclick = () => { selectFeed(fmeta.file); };
      const markAll = btn.querySelector('.mark-read');
      if (markAll) markAll.onclick = (e) => { e.stopPropagation(); markFeedRead(fmeta); };
      folder.appendChild(btn);
    }
    tree.appendChild(folder);
  }
  const totalFeeds = allFeedMetas().length;
  document.getElementById('aside-sub').textContent = totalUnread + ' unread / ' +
    totalFeeds + ' feeds';
  renderSections(totalUnread);
  tree.querySelectorAll('img.feed-icon').forEach(img => {
    img.addEventListener('error', () => {
      const btn = img.closest('.feed-item');
      const meta = btn ? metaFor(btn.dataset.file) : null;
      const tile = document.createElement('span');
      tile.className = 'feed-tile';
      tile.setAttribute('aria-hidden', 'true');
      const label = (meta && meta.name) || '?';
      tile.style.background = 'hsl(' + tileHue(label) + ' 45% 30%)';
      tile.textContent = label.trim().charAt(0) || '?';
      img.replaceWith(tile);
    });
  });
}

async function loadFeedAny(file) {
  if (STATE.feeds[file]) return STATE.feeds[file];
  if (!STATE.feedPromises[file]) {
    STATE.feedPromises[file] = ADAPTER.feed(file)
      .finally(() => { delete STATE.feedPromises[file]; });
  }
  const feed = await STATE.feedPromises[file];
  STATE.feeds[file] = feed;
  // Capture snapshots for pre-snapshot stars while their items are
  // still in the feed to be captured from.
  backfillSnapshots(feed);
  return feed;
}

async function selectFeed(file) {
  const gen = ++STATE.navGen;
  STATE.query = ''; STATE.searchName = null;
  STATE.current = file;
  STATE.folder = null;
  STATE.open = null;
  applyView();
  STATE.limit = 200;
  const news = document.getElementById('news');
  if (!STATE.feeds[file]) news.innerHTML = '<div class="loader" role="status">Loading…</div>';
  try { await loadFeedAny(file); } catch (e) {
    if (gen !== STATE.navGen) return;
    renderTree();
    news.innerHTML = '<div class="error" role="alert">Could not load this feed. ' +
      h(e.message || '') + '<br>Pick another feed, or refresh to try again.</div>';
    return;
  }
  if (gen !== STATE.navGen) return;
  // Rebuild the tree rather than toggling .active by hand: only now is the real
  // unread count of this feed known, and the tree draws the current feed as
  // active from STATE.current itself. Without this the sidebar keeps the count
  // the backend reported before the feed was parsed, so a feed you have read
  // articles in still shows itself fully unread after a reload.
  renderTree();
  renderNews();
  writeRoute();
}

/* ---------- virtual sections (Newsfeed / Today / Starred) ---------- */
/* Aggregate items across feeds for a virtual section. Newsfeed/Today load
   every feed (cached in STATE.feeds after first open); Starred only loads
   feeds that actually hold a starred item. Bounded concurrency so the
   static reader does not fire 57 raw.githubusercontent fetches at once. */
async function loadMany(files, gen) {
  // Progress writes are generation-guarded: a slow boot/newsfeed load
  // must not paint its loader over a section the user already opened.
  const queue = files.filter(f => !STATE.feeds[f]);
  let done = 0;
  const news = document.getElementById('news');
  async function worker() {
    while (queue.length) {
      const file = queue.shift();
      try { await loadFeedAny(file); } catch (e) { /* one dead feed must not sink the section */ }
      done++;
      if (news && queue.length && gen === STATE.navGen) {
        news.innerHTML = '<div class="loader" role="status">Loading feeds… ' +
          done + ' / ' + (done + queue.length) + '</div>';
      }
    }
  }
  await Promise.all(Array.from({ length: Math.min(6, queue.length) }, worker));
}

async function selectFolder(name) {
  const gen = ++STATE.navGen;
  STATE.query = ''; STATE.searchName = null;
  STATE.folder = name;
  STATE.current = null;
  // A folder is an aggregate of its feeds, not a filter over the last
  // virtual section: Starred/Today must not leak into it.
  STATE.section = 'newsfeed';
  STATE.open = null;
  STATE.limit = 200;
  renderTree();
  const news = document.getElementById('news');
  news.innerHTML = '<div class="loader" role="status">Loading…</div>';
  const group = effectiveToc().find(g => g.folder === name);
  await loadMany(group ? group.feeds.map(f => f.file) : [], gen);
  if (gen !== STATE.navGen) return;
  renderTree();
  renderNews();
  writeRoute();
  if (window.matchMedia('(max-width: 640px)').matches) {
    document.body.classList.add('sidebar-hidden');
  }
}

async function selectSection(id) {
  const gen = ++STATE.navGen;
  STATE.query = ''; STATE.searchName = null;
  STATE.section = id;
  STATE.current = null;
  STATE.folder = null;
  STATE.open = null;
  applyView();
  STATE.limit = 200;
  renderTree();
  const news = document.getElementById('news');
  news.innerHTML = '<div class="loader" role="status">Loading…</div>';
  let files;
  if (id === 'starred') {
    files = [...new Set([...STARRED].map(feedOfKey))].filter(f => metaFor(f));
  } else {
    files = allFeedMetas().map(f => f.file);
  }
  await loadMany(files, gen);
  if (gen !== STATE.navGen) return;
  renderTree();
  renderNews();
  writeRoute();
}

/* Global search: every visible feed, not just the one on screen.
   Loads the aggregate like Newsfeed, then currentItems filters by
   the query (multi-term AND). Read items stay visible in search --
   looking something up is not the unread queue. */
async function selectSearch(query, name) {
  const gen = ++STATE.navGen;
  STATE.section = 'search';
  STATE.query = query || '';
  STATE.searchName = name || null;
  STATE.current = null;
  STATE.folder = null;
  STATE.open = null;
  applyView();
  STATE.limit = 200;
  const input = document.getElementById('search');
  if (input && input.value !== STATE.query) input.value = STATE.query;
  const saveBtn = document.getElementById('save-search');
  if (saveBtn) saveBtn.hidden = !STATE.query.trim();
  renderTree();
  const news = document.getElementById('news');
  news.innerHTML = '<div class="loader" role="status">Searching…</div>';
  await loadMany(allFeedMetas().map(f => f.file), gen);
  if (gen !== STATE.navGen) return;
  renderTree();
  renderNews();
  writeRoute();
}

/* Items for whatever is on screen, each tagged with its feed so rows,
   stars and read marks work the same in a section as in a single feed. */
function currentItems() {
  let entries = [];
  if (STATE.current) {
    const feed = STATE.feeds[STATE.current];
    if (!feed) return null;
    entries = feedItems(feed).map(it => ({ feed, it }));
  } else {
    const today = new Date();
    const todayStr = today.getFullYear() + '-' +
      String(today.getMonth() + 1).padStart(2, '0') + '-' +
      String(today.getDate()).padStart(2, '0');
    for (const meta of allFeedMetas()) {
      if (STATE.folder && metaFolder(meta.file) !== STATE.folder) continue;
      const feed = STATE.feeds[meta.file];
      if (!feed) continue;
      for (const it of feedItems(feed)) {
        if (!STATE.folder && STATE.section === 'today' &&
            !(it.date || '').startsWith(todayStr)) continue;
        if (!STATE.folder && STATE.section === 'starred' &&
            !isStarred(feed.file, it)) continue;
        entries.push({ feed, it });
      }
    }
    if (!STATE.folder && STATE.section === 'starred') {
      // Saved copies for stars whose item aged out of its feed (or whose
      // feed is gone): the snapshot renders in place of the live item.
      // A star with neither a live item nor a snapshot (recorded before
      // snapshots existed, item already gone) still lists, titled by its
      // link/guid, so it can be opened or unstarred instead of being
      // silently deleted.
      const liveKeys = new Set(entries.map(e => itemKey(e.feed.file, e.it)));
      for (const key of STARRED) {
        if (liveKeys.has(key)) continue;
        const snap = STARRED_SNAPSHOTS[key];
        const file = snap ? snap.feed : feedOfKey(key);
        const meta = metaFor(file);
        const guid = snap ? snap.guid : key.slice(file.length + 2);
        entries.push({
          feed: {
            file: file,
            name: (snap && snap.feedName) || (meta && meta.name) || file,
            folder: metaFolder(file),
            items: [],
          },
          it: snap ? {
            guid: snap.guid, title: snap.title, link: snap.link,
            date: snap.date, snippet: snap.snippet, thumb: snap.thumb,
            author: snap.author, desc_html: '', words: 0,
            snapshot: true, read: READ.has(key),
          } : {
            guid: guid,
            title: /^https?:\/\//i.test(guid) ? guid : '(saved article)',
            link: /^https?:\/\//i.test(guid) ? guid : '',
            date: '', snippet: 'Saved before snapshots existed; ' +
              'the original may still open from the title link.',
            thumb: '', author: '', desc_html: '', words: 0,
            snapshot: true, read: READ.has(key),
          },
        });
      }
    }
  }
  entries.sort((a, b) => STATE.sort === 'oldest'
    ? (a.it.date || '').localeCompare(b.it.date || '')
    : (b.it.date || '').localeCompare(a.it.date || ''));
  if (STATE.group === 'feed') {
    entries.sort((a, b) => (a.feed.name || '').localeCompare(b.feed.name || '') ||
      (STATE.sort === 'oldest'
        ? (a.it.date || '').localeCompare(b.it.date || '')
        : (b.it.date || '').localeCompare(a.it.date || '')));
  }
  if (STATE.mode === 'unread' && STATE.section !== 'search'
      && (STATE.folder || STATE.section !== 'starred')) {
    entries = entries.filter(e => !e.it.read);
  }
  // Mutes hide everywhere except Starred (explicitly saved) and
  // search (explicitly looked up).
  if (STATE.section !== 'starred' && STATE.section !== 'search') {
    entries = entries.filter(e => !isMuted(e));
  }
  const terms = STATE.query.toLowerCase().split(/\s+/).filter(Boolean);
  if (terms.length) {
    entries = entries.filter(e => {
      const hay = (e.it.title + ' ' + e.it.snippet + ' '
        + (e.feed.name || '')).toLowerCase();
      return terms.every(t => hay.includes(t));
    });
  }
  return entries;
}

/* ---------- news list ---------- */
let scrollObserver = null;
function groupLabel(entry) {
  if (STATE.group === 'feed') return entry.feed.name || entry.feed.file;
  if (STATE.group !== 'date') return '';
  const d = (entry.it.date || '').slice(0, 10);
  if (!d) return 'Undated';
  const now = new Date();
  const fmt = (dt) => dt.getFullYear() + '-' + String(dt.getMonth() + 1).padStart(2, '0') +
    '-' + String(dt.getDate()).padStart(2, '0');
  if (d === fmt(now)) return 'Today';
  if (d === fmt(new Date(now - 86400000))) return 'Yesterday';
  if (Date.now() - Date.parse(d) < 7 * 86400000) return 'This week';
  if (Date.now() - Date.parse(d) < 30 * 86400000) return 'This month';
  return 'Older';
}
function renderNews() {
  const news = document.getElementById('news');
  const keepScroll = news.scrollTop;
  const entries = currentItems();
  news.className = 'layout-' + STATE.layout + ' density-' + STATE.density;
  document.body.classList.toggle('layout-single',
    STATE.layout === 'list' || STATE.layout === 'expanded');
  document.body.classList.toggle('layout-card', STATE.layout === 'card');
  if (entries === null) { news.innerHTML = '<div class="loader" role="status">Loading…</div>'; return; }
  if (!entries.length) {
    const msg = STATE.section === 'starred' && !STATE.current
      ? 'Nothing starred yet — star an article and it lands here.'
      : (STATE.mode === 'unread' && STATE.query === ''
          ? 'All caught up — you are up to date.' : 'No articles match.');
    news.innerHTML = '<div class="empty" role="status">' + msg + '</div>';
    return;
  }
  news.innerHTML = '';
  // Registry for keyboard/swipe lookups: a snapshot entry's feed may not
  // be loaded (or may no longer exist), so STATE.feeds cannot answer.
  STATE.entriesByKey = {};
  for (const entry of entries) {
    STATE.entriesByKey[itemKey(entry.feed.file, entry.it)] = entry;
  }
  let lastGroup = null;
  for (const entry of entries.slice(0, STATE.limit)) {
    const label = groupLabel(entry);
    if (label && label !== lastGroup) {
      lastGroup = label;
      const head = document.createElement('div');
      head.className = 'group-head';
      head.textContent = label;
      news.appendChild(head);
    }
    news.appendChild(articleRow(entry.feed, entry.it));
  }
  if (entries.length > STATE.limit) {
    const more = document.createElement('button');
    more.className = 'btn show-more';
    more.textContent = 'Show more (' + (entries.length - STATE.limit) + ' remaining)';
    more.onclick = () => { STATE.limit += 200; renderNews(); };
    news.appendChild(more);
  }
  news.scrollTop = keepScroll;
  setupScrollTracking(news);
  if (STATE.layout === 'expanded') setupLazyFill(news);
}

/* Expanded layout fills bodies lazily as rows approach the viewport.
   Filling all 200 up front fetched and DOM-parsed every feed's XML
   (concurrently, before the promise cache) for articles the reader
   may never scroll to; the snippet is already in the row either way. */
let fillObserver = null;
function setupLazyFill(news) {
  if (fillObserver) fillObserver.disconnect();
  const bodies = news.querySelectorAll('.art .inline-body');
  if (typeof IntersectionObserver === 'undefined') {
    bodies.forEach(el => fillInline(el));
    return;
  }
  fillObserver = new IntersectionObserver((records) => {
    for (const rec of records) {
      if (rec.isIntersecting) {
        fillObserver.unobserve(rec.target);
        fillInline(rec.target);
      }
    }
  }, { root: news, rootMargin: '800px 0px' });
  bodies.forEach(el => fillObserver.observe(el));
}

/* Scroll tracking: an article scrolled past the top of the list is read.
   Expanded defaults on; the sidebar toggle overrides for every layout. */
function setupScrollTracking(news) {
  if (scrollObserver) scrollObserver.disconnect();
  const pref = scrollMarkPref();
  const enabled = pref === null ? STATE.layout === 'expanded' : pref;
  if (!enabled || typeof IntersectionObserver === 'undefined') return;
  const seen = new WeakSet();
  scrollObserver = new IntersectionObserver((records) => {
    for (const rec of records) {
      if (rec.isIntersecting) { seen.add(rec.target); continue; }
      if (seen.has(rec.target) && rec.boundingClientRect.bottom < rec.rootBounds.top + 4) {
        const key = rec.target.dataset.key;
        if (key && !READ.has(key)) {
          READ.add(key); saveSet(READ);
          rec.target.classList.add('visited'); rec.target.classList.remove('dot');
          renderTree();
        }
      }
    }
  }, { root: news, threshold: 0 });
  news.querySelectorAll('.art').forEach(row => scrollObserver.observe(row));
}

async function ensureBody(feed, it) {
  if (it.desc_html) return it.desc_html;
  // A saved copy has no body to fetch: the item left its feed, and
  // asking the adapter would fetch a feed that no longer contains it.
  if (it.snapshot) return '';
  const key = itemKey(feed.file, it);
  // Concurrent opens/fills of the same article share one fetch.
  if (!STATE.bodyPromises[key]) {
    STATE.bodyPromises[key] = (async () => {
      const cached = (STATE.feeds[feed.file] || {}).items || [];
      const hit = cached.find(i => itemKey(feed.file, i) === key);
      if (hit && hit.desc_html) { it.desc_html = hit.desc_html; return hit.desc_html; }
      const html = await ADAPTER.body(feed.file, it);
      it.desc_html = html || '';
      if (hit) hit.desc_html = it.desc_html;
      return it.desc_html;
    })().finally(() => { delete STATE.bodyPromises[key]; });
  }
  return STATE.bodyPromises[key];
}
async function fillInline(el) {
  const row = el.closest('.art');
  if (!row || el.dataset.filled) return;
  el.dataset.filled = '1';
  el.innerHTML = '<div class="panel-desc">' + h(row.dataset.snippet || '') + '</div>';
  try {
    const registered = STATE.entriesByKey[row.dataset.key];
    const feed = registered ? registered.feed : STATE.feeds[row.dataset.feed];
    const it = registered ? registered.it
      : feed && feed.items.find(i => itemKey(feed.file, i) === row.dataset.key);
    if (!it) return;
    const body = await ensureBody(feed, it);
    el.innerHTML = '<div class="panel-desc">' +
      (body ? safeDescHtml(body) : h(it.snippet || '')) + '</div>';
  } catch (e) { /* snippet stays */ }
}

function articleRow(feed, it) {
  const row = document.createElement('div');
  const starred = isStarred(feed.file, it);
  row.className = 'art' + (it.read ? ' visited' : ' dot');
  row.dataset.key = itemKey(feed.file, it);
  row.dataset.feed = feed.file;
  row.dataset.snippet = it.snippet || '';
  row.tabIndex = 0;
  row.setAttribute('role', 'button');
  row.setAttribute('aria-label', it.title + (it.read ? '' : ' (unread)'));
  const source = feed.name || feed.title || feed.file;
  const thumb = it.thumb && /^https?:\\/\\//i.test(it.thumb)
    ? '<img class="thumb" alt="" loading="lazy" referrerpolicy="no-referrer" src="' + h(it.thumb) + '">'
    : tileHtml(source, 'thumb-tile');
  row.innerHTML =
    '<span class="dot-mark" aria-hidden="true"></span>' +
    '<div class="bd">' +
      '<div class="title">' + h(it.title) + '</div>' +
      (it.snippet ? '<div class="snippet">' + h(it.snippet) + '</div>' : '') +
      '<div class="meta"><span class="src">' + h(source) + '</span>' +
        (it.date ? '<span aria-hidden="true">·</span><span>' + h(relTime(it.date)) + '</span>' : '') +
        (it.snapshot ? '<span class="saved-badge" title="Saved copy: this article has aged out of its feed">saved copy</span>' : '') +
        '<button class="star-btn' + (starred ? ' on' : '') + '" title="Star (F)" ' +
          'aria-label="' + (starred ? 'Unstar' : 'Star') + ' article" aria-pressed="' + starred + '">' +
          (starred ? '★' : '☆') + '</button>' +
      '</div>' +
      '<div class="inline-body"></div>' +
    '</div>' + thumb;
  const img = row.querySelector('img.thumb');
  if (img) img.addEventListener('error', () => { img.replaceWith(tileNode(source)); });
  const star = row.querySelector('.star-btn');
  star.onclick = (e) => { e.stopPropagation(); toggleStar(feed, it); };
  const open = () => {
    document.querySelectorAll('#news .art.selected').forEach(r => r.classList.remove('selected'));
    row.classList.add('selected');
    STATE.open = { feedFile: feed.file, key: itemKey(feed.file, it) };
    writeRoute(true);
    markRead(feed, it, row);
    if (STATE.layout === 'list') {
      const was = row.classList.contains('expanded');
      document.querySelectorAll('#news .art.expanded').forEach(r => r.classList.remove('expanded'));
      if (!was) {
        row.classList.add('expanded');
        fillInline(row.querySelector('.inline-body'));
      }
    } else if (STATE.layout !== 'expanded') {
      openPanel(feed, it);
    }
  };
  row.onclick = open;
  row.onkeydown = (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(); }
  };
  return row;
}

function tileNode(name) {
  const span = document.createElement('span');
  span.className = 'thumb-tile';
  span.setAttribute('aria-hidden', 'true');
  span.style.background = 'hsl(' + tileHue(name) + ' 45% 30%)';
  span.textContent = String(name || '?').trim().charAt(0) || '?';
  return span;
}

function toggleStar(feed, it) {
  const key = itemKey(feed.file, it);
  if (STARRED.has(key)) {
    STARRED.delete(key);
    saveStars();
    forgetStarred(key);
  } else {
    STARRED.add(key);
    saveStars();
    // Capture the snapshot now, while the item is in front of us; after
    // it ages out there is nothing left to capture from.
    if (!it.snapshot) rememberStarred(feed, it);
  }
  renderTree();
  renderNews();
  if (STATE.open && STATE.open.key === key) openPanel(feed, it);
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
  if (STATE.folder === group.folder ||
      (STATE.current && group.feeds.some(f => f.file === STATE.current))) renderNews();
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
    'class',
    'srcdoc', 'formaction', 'ping', 'background', 'manifest', 'codebase',
    'classid', 'archive', 'usemap', 'longdesc', 'dynsrc', 'lowsrc',
    'autoplay', 'contenteditable', 'accesskey', 'autofocus', 'tabindex',
    'id', 'name', 'action', 'data', 'form', 'formtarget', 'xlink:href',
  ]);
  const STYLE_PROPS = new Set((
    'color background background-color width height max-width min-width ' +
    'max-height min-height display border border-top border-right ' +
    'border-bottom border-left border-color border-style border-width ' +
    'border-radius border-collapse border-spacing object-fit text-align ' +
    'font-weight ' +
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
      // Article classes can invoke reader UI classes; only the
      // pipeline's own generated markers survive.
      if (name === 'class' && (el.tagName === 'P' || el.tagName === 'TABLE') &&
          ['feed-links', 'feed-meta', 'feed-synopsis'].includes(value.trim())) {
        drop = false;
      }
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
  STATE.open = null;
  if (typeof writeRoute === 'function') writeRoute(true);
  panel.innerHTML = '<div class="panel-empty">Select an article to read it here.</div>';
}

const TEXTSIZE_KEY = 'localreader.textsize';
function applyTextSize() {
  let px = 16;
  try { px = Math.min(22, Math.max(13, parseInt(localStorage.getItem(TEXTSIZE_KEY), 10) || 16)); } catch (e) {}
  document.documentElement.style.setProperty('--article-font-size', px + 'px');
  return px;
}
function bumpTextSize(delta) {
  const px = Math.min(22, Math.max(13, applyTextSize() + delta));
  try { localStorage.setItem(TEXTSIZE_KEY, String(px)); } catch (e) {}
  touchSettings(); scheduleSync();
  applyTextSize();
}

function openPanel(feed, it) {
  const panel = document.getElementById('panel');
  // Only http(s) may become the title link: a javascript: item link would
  // otherwise run in the reader's origin on click.
  const articleLink = /^https?:\\/\\//i.test(it.link || '') ? it.link : '#';
  const articleId = 'article_title_link_' + (it.guid || it.link || '').replace(/[^a-zA-Z0-9]/g, '');
  const key = itemKey(feed.file, it);
  const starred = STARRED.has(key);
  const isRead = READ.has(key);
  const source = feed.name || feed.title || feed.file;
  const mins = it.words ? Math.max(1, Math.round(it.words / 200)) : 0;
  const metaBits = [it.author, it.date, mins ? mins + ' min read' : ''].filter(Boolean);
  panel.innerHTML =
    '<div class="panel-inner">' +
    '<button class="panel-close" aria-label="Close article" onclick="closePanel()">✕</button>' +
    '<div class="panel-source">' + h(source) + (feed.folder ? ' · ' + h(feed.folder) : '') + '</div>' +
    '<h2 class="panel-title"><a class="article_title_link" id="' + articleId + '" target="_blank" rel="noopener noreferrer" href="' + h(articleLink) + '">' + h(it.title) + '</a></h2>' +
    (metaBits.length ? '<div class="panel-meta">' + h(metaBits.join(' · ')) + '</div>' : '') +
    '<div class="panel-tools" role="toolbar" aria-label="Article actions">' +
      '<button class="btn' + (starred ? ' on' : '') + '" data-act="star" aria-pressed="' + starred + '">' +
        (starred ? '★ Starred' : '☆ Star') + ' (F)</button>' +
      '<button class="btn" data-act="toggle-read">' + (isRead ? 'Mark unread' : 'Mark read') + ' (M)</button>' +
      '<a class="btn" data-act="original" target="_blank" rel="noopener noreferrer" href="' + h(articleLink) + '" style="text-decoration:none">↗ Original (V)</a>' +
      '<button class="btn" data-act="copy">Copy link</button>' +
      '<span style="flex:1"></span>' +
      '<button class="btn" data-act="smaller" aria-label="Smaller article text">A−</button>' +
      '<button class="btn" data-act="bigger" aria-label="Larger article text">A+</button>' +
    '</div>' +
    (it.snapshot
      ? '<p class="panel-saved-note">Saved copy — this article has aged out of its feed. ' +
        'The summary below is what was captured when you starred it; open the original for the full text.</p>'
      : '') +
    '<div class="panel-desc" data-body>' + (it.desc_html ? safeDescHtml(it.desc_html) : h(it.snippet)) + '</div>' +
    '</div>';
  panel.querySelector('[data-act="star"]').onclick = () => toggleStar(feed, it);
  panel.querySelector('[data-act="toggle-read"]').onclick = () => toggleRead(feed, it);
  panel.querySelector('[data-act="copy"]').onclick = async () => {
    try { await navigator.clipboard.writeText(it.link || ''); flashNote('Link copied'); }
    catch (e) { flashNote('Copy failed — link is in the title'); }
  };
  panel.querySelector('[data-act="smaller"]').onclick = () => bumpTextSize(-1);
  panel.querySelector('[data-act="bigger"]').onclick = () => bumpTextSize(1);
  panel.classList.add('open');
  panel.scrollTop = 0;
  if (!it.desc_html) {
    ensureBody(feed, it).then(body => {
      if (STATE.open && STATE.open.key === key && body) {
        const el = panel.querySelector('[data-body]');
        if (el) el.innerHTML = safeDescHtml(body);
      }
    }).catch(() => {});
  }
}

function toggleRead(feed, it) {
  const key = itemKey(feed.file, it);
  if (READ.has(key)) READ.delete(key); else READ.add(key);
  saveSet(READ);
  renderTree();
  renderNews();
  if (STATE.open && STATE.open.key === key) openPanel(feed, it);
}

/* ---------- mode / search / toolbar ---------- */
function applyMode(mode) {
  STATE.mode = mode === 'all' ? 'all' : 'unread';
  document.querySelectorAll('#mode-seg button').forEach(b => {
    b.classList.toggle('on', b.dataset.mode === STATE.mode);
    b.setAttribute('aria-pressed', String(b.dataset.mode === STATE.mode));
  });
}
document.getElementById('mode-seg').addEventListener('click', (e) => {
  if (!e.target.dataset.mode) return;
  STATE.mode = e.target.dataset.mode;
  try { localStorage.setItem(MODE_KEY, STATE.mode); } catch (err) {}
  touchSettings(); scheduleSync();
  STATE.limit = 200;
  writeRoute(true);
  document.querySelectorAll('#mode-seg button').forEach(b => {
    b.classList.toggle('on', b.dataset.mode === STATE.mode);
    b.setAttribute('aria-pressed', String(b.dataset.mode === STATE.mode));
  });
  renderNews();
});
let searchTimer = null;
document.getElementById('search').addEventListener('input', (e) => {
  // Debounced: global search loads every feed, and doing that per
  // keystroke would thrash. Clearing the box returns to Newsfeed.
  const value = e.target.value;
  const saveBtn = document.getElementById('save-search');
  if (saveBtn) saveBtn.hidden = !value.trim();
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    if (value.trim()) selectSearch(value.trim());
    else if (STATE.section === 'search') {
      STATE.query = ''; STATE.searchName = null;
      selectSection('newsfeed');
    }
  }, 150);
});
document.getElementById('save-search').addEventListener('click', () => {
  const query = document.getElementById('search').value.trim();
  if (!query) return;
  if (LIBRARY.savedSearches.some(q => q.query === query)) {
    flashNote('Search already saved');
    return;
  }
  LIBRARY.savedSearches.push({ id: newLibraryId('search'), name: query, query: query });
  saveLibrary();
  flashNote('Search saved');
});
document.getElementById('refresh').addEventListener('click', () => boot(true));
for (const [id, field] of [['layout-select', 'layout'], ['density-select', 'density'],
                           ['sort-select', 'sort'], ['group-select', 'group']]) {
  document.getElementById(id).addEventListener('change', (e) => {
    STATE[field] = e.target.value;
    persistView();
    if (field === 'layout') applyView();
    renderNews();
  });
}
document.getElementById('scroll-mark').addEventListener('change', (e) => {
  try { localStorage.setItem(SCROLL_KEY, e.target.checked ? '1' : '0'); } catch (err) {}
  touchSettings(); scheduleSync();
  renderNews();
});
document.getElementById('export-state').addEventListener('click', () => {
  const blob = new Blob([JSON.stringify(exportState(), null, 2)],
    { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'reader-state.json';
  a.click();
  URL.revokeObjectURL(a.href);
  flashNote('State exported');
});
document.getElementById('import-state').addEventListener('click', () =>
  document.getElementById('import-file').click());
document.getElementById('import-file').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  try {
    const merged = importState(JSON.parse(await file.text()));
    if (STATE.toc) syncReadState(rawFeedMetas());
    applyView(); renderTree(); renderNews();
    flashNote('Imported: ' + merged.read + ' read, ' + merged.starred + ' starred');
  } catch (err) { flashNote('Import failed: ' + (err.message || 'bad file')); }
  e.target.value = '';
});
/* ---------- sync + PWA wiring (Options) ---------- */
function syncStatus(text, bad) {
  const el = document.getElementById('sync-status');
  if (el) { el.textContent = text; el.className = bad ? 'bad' : ''; }
}
function refreshSyncUi() {
  const cfg = syncConfig();
  const connect = document.getElementById('sync-connect');
  const now = document.getElementById('sync-now');
  const disc = document.getElementById('sync-disconnect');
  const input = document.getElementById('sync-token');
  if (!connect) return;
  connect.hidden = !!cfg;
  input.hidden = !!cfg;
  now.hidden = !cfg;
  disc.hidden = !cfg;
  if (cfg) {
    syncStatus('Sync on via private Gist' + (cfg.gistId ? ' ' + cfg.gistId.slice(0, 8) + '…' : '')
      + (cfg.lastSync ? ' · last synced ' + new Date(cfg.lastSync).toLocaleString() : ''));
  } else {
    syncStatus('Sync is off. State stays in this browser (export/import still works).');
  }
}
document.getElementById('sync-connect').addEventListener('click', async () => {
  const input = document.getElementById('sync-token');
  const token = input.value.trim();
  if (!token) { syncStatus('Paste a token with Gist access only first.', true); return; }
  input.value = '';
  syncGeneration++;
  saveSyncConfig({ token: token, gistId: '', lastSync: 0 });
  syncStatus('Connecting…');
  try {
    await syncNow('connect');
    syncStatus('Connected and synced.');
  } catch (e) {
    saveSyncConfig(null);
    syncStatus('Connect failed: ' + (e.message || 'network error'), true);
  }
  refreshSyncUi();
});
document.getElementById('sync-now').addEventListener('click', async () => {
  syncStatus('Syncing…');
  try { await syncNow('manual'); syncStatus('Synced just now.'); }
  catch (e) { syncStatus('Sync failed: ' + (e.message || 'network error'), true); }
  refreshSyncUi();
});
document.getElementById('sync-disconnect').addEventListener('click', () => {
  // Wipe token and gist id from this device; the gist itself is left
  // untouched on GitHub (delete it there if you want it gone). Bumping
  // the generation aborts any in-flight sync before it can write the
  // wiped config back; cancelling the timer stops a queued one.
  syncGeneration++;
  if (syncTimer) { clearTimeout(syncTimer); syncTimer = null; }
  saveSyncConfig(null);
  syncDirty = false;
  refreshSyncUi();
  syncStatus('Disconnected. Token wiped from this browser.');
});
/* Another tab of this reader wrote state: adopt it instead of letting
   this tab go stale (its next save would diff against a baseline the
   other tab already moved). Baselines reset to the stored sets, the
   list re-renders, and a sync-config change refreshes the Options UI.
   This tab's own writes do not fire the event, so there is no loop. */
window.addEventListener('storage', (e) => {
  if (!e.key) return;
  if (e.key === KEY + 'set' || e.key === STAR_KEY || e.key === SNAP_KEY) {
    READ = readSet();
    readBaseline = new Set(READ);
    STARRED = starSet();
    starBaseline = new Set(STARRED);
    STARRED_SNAPSHOTS = loadSnapshots();
    if (STATE.toc) { renderTree(); renderNews(); }
  } else if (e.key === VIEW_KEY || e.key === MODE_KEY
      || e.key === 'rss-player-theme') {
    applyMode(storedMode());
    applyView();
    if (STATE.toc) renderNews();
  } else if (e.key === SYNC_KEY) {
    refreshSyncUi();
  }
});
const themeSelectEl = document.getElementById('themeSelect');
if (themeSelectEl) themeSelectEl.addEventListener('change', () => {
  touchSettings(); scheduleSync();
});
window.addEventListener('online', () => { if (syncDirty) scheduleSync(); });
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden' && syncDirty) {
    syncNow('hide').catch(() => {});
  }
});

/* ---------- PWA: install + service worker ---------- */
let deferredInstall = null;
window.addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault();
  deferredInstall = e;
  const btn = document.getElementById('pwa-install');
  if (btn) btn.hidden = false;
});
document.getElementById('pwa-install').addEventListener('click', async () => {
  if (!deferredInstall) return;
  deferredInstall.prompt();
  const choice = await deferredInstall.userChoice.catch(() => null);
  deferredInstall = null;
  document.getElementById('pwa-install').hidden = true;
  pwaStatus(choice && choice.outcome === 'accepted'
    ? 'Installed. The reader now opens as an app and works offline.'
    : 'Install dismissed; the reader still works offline in the browser.');
});
function pwaStatus(text, bad) {
  const el = document.getElementById('pwa-status');
  if (el) { el.textContent = text; el.className = bad ? 'bad' : ''; }
}
let swRegistration = null;
let swReloading = false;
async function registerServiceWorker() {
  if (!('serviceWorker' in navigator)) {
    pwaStatus('Offline app mode is not supported in this browser.');
    return;
  }
  if (!window.isSecureContext) {
    pwaStatus('Offline app mode needs https (or localhost).');
    return;
  }
  try {
    // sw.js must sit next to reader.html: a worker only controls pages at
    // or below its own path. Relative URL keeps the GitHub Pages subpath
    // scope correct.
    swRegistration = await navigator.serviceWorker.register('sw.js');
    const showUpdate = () => {
      const btn = document.getElementById('pwa-update');
      if (btn) btn.hidden = false;
      pwaStatus('A reader update is ready.');
    };
    if (swRegistration.waiting && navigator.serviceWorker.controller) showUpdate();
    swRegistration.addEventListener('updatefound', () => {
      const worker = swRegistration.installing;
      if (!worker) return;
      worker.addEventListener('statechange', () => {
        if (worker.state === 'installed' && navigator.serviceWorker.controller) {
          showUpdate();
        }
      });
    });
    navigator.serviceWorker.addEventListener('controllerchange', () => {
      if (swReloading) return;
      swReloading = true;
      // The hash route already names the place; stash scroll so the
      // update reload restores it instead of losing the reader's spot.
      if (typeof saveScroll === 'function') saveScroll();
      // No writeRoute here: on first install this can fire before
      // boot applied a deep-link hash, and writing the default route
      // would clobber it. The hash already names the place.
      window.location.reload();
    });
    pwaStatus(navigator.serviceWorker.controller
      ? 'Offline ready: last synced articles stay readable without a connection.'
      : 'Offline cache is being prepared for the next visit.');
  } catch (e) {
    // Expected until the publish workflow copies sw.js to the site root;
    // the reader itself is unaffected.
    pwaStatus('Offline app mode unavailable (service worker not published yet).');
  }
}
document.getElementById('pwa-update').addEventListener('click', () => {
  if (swRegistration && swRegistration.waiting) {
    swRegistration.waiting.postMessage({ type: 'SKIP_WAITING' });
  }
});
/* ---------- library UI (Options) ---------- */
function renderLibraryUi() {
  const folderList = document.getElementById('lib-folder-list');
  if (!folderList) return;
  folderList.innerHTML = '';
  for (const folder of LIBRARY.folders) {
    const row = document.createElement('div');
    row.className = 'lib-item';
    const label = document.createElement('span');
    label.textContent = folder.name;
    const del = document.createElement('button');
    del.className = 'btn';
    del.textContent = 'Delete';
    del.setAttribute('aria-label', 'Delete folder ' + folder.name);
    del.onclick = () => {
      LIBRARY.folders = LIBRARY.folders.filter(f => f.id !== folder.id);
      for (const o of Object.values(LIBRARY.overrides)) {
        if (o.folder === folder.id) delete o.folder;
      }
      if (STATE.folder === folder.name) STATE.folder = null;
      saveLibrary();
    };
    row.append(label, del);
    folderList.appendChild(row);
  }
  const feedSelect = document.getElementById('lib-feed');
  const current = feedSelect.value;
  feedSelect.innerHTML = '';
  for (const meta of rawFeedMetas()) {
    const opt = document.createElement('option');
    opt.value = meta.file;
    const o = LIBRARY.overrides[meta.file] || {};
    opt.textContent = (o.name || meta.name) + (o.hidden ? ' (hidden)' : '');
    feedSelect.appendChild(opt);
  }
  if (current) feedSelect.value = current;
  const folderSelect = document.getElementById('lib-feed-folder');
  folderSelect.innerHTML = '';
  const def = document.createElement('option');
  def.value = '';
  def.textContent = 'Default folder';
  folderSelect.appendChild(def);
  for (const folder of LIBRARY.folders) {
    const opt = document.createElement('option');
    opt.value = folder.id;
    opt.textContent = folder.name;
    folderSelect.appendChild(opt);
  }
  syncLibraryFeedForm();
  const savedList = document.getElementById('lib-saved-list');
  savedList.innerHTML = '';
  for (const saved of LIBRARY.savedSearches) {
    const row = document.createElement('div');
    row.className = 'lib-item';
    const label = document.createElement('span');
    label.textContent = saved.name;
    label.title = saved.query;
    const del = document.createElement('button');
    del.className = 'btn';
    del.textContent = 'Delete';
    del.setAttribute('aria-label', 'Delete saved search ' + saved.name);
    del.onclick = () => {
      LIBRARY.savedSearches = LIBRARY.savedSearches.filter(q => q.id !== saved.id);
      saveLibrary();
    };
    row.append(label, del);
    savedList.appendChild(row);
  }
  const muteList = document.getElementById('lib-mute-list');
  muteList.innerHTML = '';
  for (const term of LIBRARY.mutes) {
    const row = document.createElement('div');
    row.className = 'lib-item';
    const label = document.createElement('span');
    label.textContent = term;
    const del = document.createElement('button');
    del.className = 'btn';
    del.textContent = 'Unmute';
    del.setAttribute('aria-label', 'Unmute ' + term);
    del.onclick = () => {
      LIBRARY.mutes = LIBRARY.mutes.filter(t => t !== term);
      saveLibrary();
    };
    row.append(label, del);
    muteList.appendChild(row);
  }
}
function syncLibraryFeedForm() {
  const feedSelect = document.getElementById('lib-feed');
  if (!feedSelect || !feedSelect.value) return;
  const o = LIBRARY.overrides[feedSelect.value] || {};
  document.getElementById('lib-feed-name').value = o.name || '';
  document.getElementById('lib-feed-hidden').checked = !!o.hidden;
  document.getElementById('lib-feed-folder').value = o.folder || '';
}
document.getElementById('lib-folder-create').addEventListener('click', () => {
  const input = document.getElementById('lib-folder-name');
  const name = input.value.trim();
  if (!name) return;
  if (LIBRARY.folders.some(f => f.name.toLowerCase() === name.toLowerCase())) {
    flashNote('Folder already exists');
    return;
  }
  LIBRARY.folders.push({ id: newLibraryId('folder'), name: name });
  input.value = '';
  saveLibrary();
  flashNote('Folder created');
});
document.getElementById('lib-feed').addEventListener('change', syncLibraryFeedForm);
document.getElementById('lib-feed-apply').addEventListener('click', () => {
  const file = document.getElementById('lib-feed').value;
  if (!file) return;
  const entry = {};
  const name = document.getElementById('lib-feed-name').value.trim();
  if (name) entry.name = name;
  if (document.getElementById('lib-feed-hidden').checked) entry.hidden = true;
  const folder = document.getElementById('lib-feed-folder').value;
  if (folder) entry.folder = folder;
  if (Object.keys(entry).length) LIBRARY.overrides[file] = entry;
  else delete LIBRARY.overrides[file];
  saveLibrary();
  flashNote('Feed updated');
});
document.getElementById('lib-mute-add').addEventListener('click', () => {
  const input = document.getElementById('lib-mute-term');
  const term = input.value.trim().toLowerCase();
  if (!term) return;
  if (!LIBRARY.mutes.includes(term)) LIBRARY.mutes.push(term);
  input.value = '';
  saveLibrary();
  flashNote('Muted: ' + term);
});

function openSettings() {
  refreshSyncUi();
  renderLibraryUi();
  const dlg = document.getElementById('settings-dialog');
  if (dlg && !dlg.open) dlg.showModal();
}
document.getElementById('feed-filter').addEventListener('click', (e) => {
  if (e.target.dataset.updated) setUpdatedOnly(e.target.dataset.updated === 'updated');
});
/* Clicking the backdrop (outside the dialog box) closes Options. */
document.getElementById('settings-dialog').addEventListener('click', (e) => {
  const dlg = e.currentTarget;
  if (e.target !== dlg) return;
  const r = dlg.getBoundingClientRect();
  if (e.clientX < r.left || e.clientX > r.right ||
      e.clientY < r.top || e.clientY > r.bottom) dlg.close();
});
document.getElementById('close-settings').addEventListener('click', () =>
  document.getElementById('settings-dialog').close());
document.getElementById('unread-only').addEventListener('change', (e) => {
  setUpdatedOnly(e.target.checked);
});
function railAction(id) {
  if (id === 'search') document.getElementById('search').focus();
  else if (id === 'settings') openSettings();
  else if (id === 'help') openHelp();
  else if (id === 'collapse' || id === 'feeds') {
    document.body.classList.toggle('sidebar-hidden');
  } else {
    selectSection(id);
    if (window.matchMedia('(max-width: 640px)').matches) {
      document.body.classList.add('sidebar-hidden');
    }
  }
}
document.querySelectorAll('#rail .rail-btn, #bottom-nav button').forEach(btn => {
  btn.onclick = () => railAction(btn.dataset.rail);
});
document.getElementById('close-help').addEventListener('click', () =>
  document.getElementById('help-dialog').close());
document.getElementById('open-help').addEventListener('click', () => {
  document.getElementById('settings-dialog').close();
  openHelp();
});
document.getElementById('text-smaller').addEventListener('click', () => bumpTextSize(-1));
document.getElementById('text-bigger').addEventListener('click', () => bumpTextSize(1));
document.getElementById('reset-widths').addEventListener('click', () => {
  writeWidths({});
  document.documentElement.style.removeProperty('--sidebar-w');
  document.documentElement.style.removeProperty('--panel-w');
  flashNote('Column widths reset');
});

/* Mark everything in the current section/feed read, with undo. The
   snapshot is the previous READ set; restoring it is exact. */
async function markAllRead() {
  let entries = currentItems();
  if (entries === null || (!STATE.current && STATE.section !== 'starred' &&
      allFeedMetas().some(f => !STATE.feeds[f.file]))) {
    if (STATE.folder) await selectFolder(STATE.folder);
    else await selectSection(STATE.section);
    entries = currentItems() || [];
  }
  const ageDays = parseInt(document.getElementById('mark-age').value, 10) || 0;
  const keys = entries
    .filter(e => !ageDays || (e.it.date &&
      Date.now() - Date.parse(e.it.date.replace(' ', 'T')) > ageDays * 86400000))
    .map(e => itemKey(e.feed.file, e.it)).filter(k => !READ.has(k));
  if (!keys.length) { flashNote('Nothing unread here'); return; }
  const before = new Set(READ);
  keys.forEach(k => READ.add(k));
  saveSet(READ);
  renderTree();
  renderNews();
  flashNote('Marked ' + keys.length + ' read', () => {
    READ = before;
    saveSet(READ);
    renderTree();
    renderNews();
  });
}
document.getElementById('mark-all').addEventListener('click', markAllRead);

/* ---------- keyboard (Phase 3: full Inoreader-like set) ---------- */
function selectedRow() {
  return document.querySelector('#news .art.selected');
}
function entryForKey(key, feedFile) {
  const registered = STATE.entriesByKey[key];
  if (registered) return registered;
  const feed = STATE.feeds[feedFile];
  const it = feed && feed.items.find(i => itemKey(feed.file, i) === key);
  return it ? { feed, it } : null;
}
function selectedEntry() {
  const row = selectedRow();
  if (!row) return null;
  const entry = entryForKey(row.dataset.key, row.dataset.feed);
  return entry ? { ...entry, row } : null;
}
function openEntry() {
  if (STATE.open) {
    const entry = entryForKey(STATE.open.key, STATE.open.feedFile);
    if (entry) return entry;
  }
  return selectedEntry();
}
/* Move selection by delta rows; returns false at either end. */
function moveSelection(delta) {
  const rows = [...document.querySelectorAll('#news .art')];
  if (!rows.length) return false;
  const idx = rows.findIndex(r => r.classList.contains('selected'));
  const target = idx < 0 ? (delta > 0 ? 0 : rows.length - 1) : idx + delta;
  if (target < 0 || target >= rows.length) return false;
  rows[target].click();
  rows[target].scrollIntoView({ block: 'nearest' });
  return true;
}
/* Space at the end of a list jumps to the next feed with unread, the
   Inoreader flow for clearing a folder feed by feed. */
async function advanceToNextFeed() {
  const metas = allFeedMetas();
  const from = STATE.current
    ? metas.findIndex(f => f.file === STATE.current) : -1;
  for (let step = 1; step <= metas.length; step++) {
    const meta = metas[(from + step) % metas.length];
    if (unreadFor(meta) > 0) {
      await selectFeed(meta.file);
      flashNote(meta.name + ' — ' + unreadFor(meta) + ' unread');
      moveSelection(1);
      return true;
    }
  }
  flashNote('All caught up — no feed has unread articles');
  return false;
}
function markRange(direction) {
  const entries = currentItems() || [];
  const sel = selectedEntry();
  const idx = sel
    ? entries.findIndex(e => itemKey(e.feed.file, e.it) === itemKey(sel.feed.file, sel.it))
    : -1;
  if (idx < 0) { flashNote('Select an article first'); return; }
  const slice = direction === 'above' ? entries.slice(0, idx) : entries.slice(idx + 1);
  const keys = slice.map(e => itemKey(e.feed.file, e.it)).filter(k => !READ.has(k));
  if (!keys.length) { flashNote('Nothing unread ' + direction); return; }
  const before = new Set(READ);
  keys.forEach(k => READ.add(k));
  saveSet(READ);
  renderTree();
  renderNews();
  flashNote('Marked ' + keys.length + ' ' + direction + ' read', () => {
    READ = before; saveSet(READ); renderTree(); renderNews();
  });
}
function moveInTree(delta) {
  const items = [...document.querySelectorAll('#feed-tree .feed-item')];
  if (!items.length) return;
  const idx = items.findIndex(b => b.dataset.file === STATE.current);
  const target = idx < 0 ? 0 : Math.min(items.length - 1, Math.max(0, idx + delta));
  items[target].click();
  items[target].scrollIntoView({ block: 'nearest' });
}
function openHelp() {
  const dlg = document.getElementById('help-dialog');
  if (dlg && !dlg.open) dlg.showModal();
}
let gPendingUntil = 0;
document.addEventListener('keydown', (e) => {
  const tag = (e.target.tagName || '').toLowerCase();
  const typing = tag === 'input' || tag === 'select' || tag === 'textarea' || e.target.isContentEditable;
  if (e.key === 'Escape') {
    const openDlg = document.querySelector('dialog[open]');
    if (openDlg) { openDlg.close(); return; }
    if (typing) { e.target.blur(); return; }
    closePanel();
    return;
  }
  if (typing) return;
  // A modal dialog owns the keyboard; reader shortcuts must not leak
  // through it (Escape above is the one exception).
  if (document.querySelector('dialog[open]')) return;
  if (e.ctrlKey && (e.key === 'm' || e.key === 'M')) {
    e.preventDefault(); markRange('above'); return;
  }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  const key = e.key;
  if (Date.now() < gPendingUntil) {
    gPendingUntil = 0;
    const go = { n: 'newsfeed', t: 'today', s: 'starred' }[key];
    if (go) { e.preventDefault(); selectSection(go); return; }
  }
  if (['1', '2', '3', '4', '5'].includes(key) && !e.shiftKey) {
    STATE.layout = LAYOUTS[Number(key) - 1];
    persistView(); applyView(); renderNews();
  } else if (key === '!' || key === '@') {
    document.getElementById(key === '!' ? 'mode-unread' : 'mode-all').click();
  } else if (key === '/') { e.preventDefault(); document.getElementById('search').focus(); }
  else if (key === '?' || key === 'h') { e.preventDefault(); openHelp(); }
  else if (key === 'g') { gPendingUntil = Date.now() + 900; }
  else if (key === 'd' || key === 'D') document.body.classList.toggle('sidebar-hidden');
  else if (key === 'r') boot(true);
  else if (key === 'A') markAllRead();
  else if (key === 'M') markRange('below');
  else if (key === 'J') { e.preventDefault(); moveInTree(1); }
  else if (key === 'K') { e.preventDefault(); moveInTree(-1); }
  else if (key === '+' || key === '=') bumpTextSize(1);
  else if (key === '-') bumpTextSize(-1);
  else if (key === '0') {
    try { localStorage.setItem(TEXTSIZE_KEY, '16'); } catch (err) {}
    touchSettings(); scheduleSync();
    applyTextSize();
  }
  else if (key === 'j' || key === 'n') { e.preventDefault(); moveSelection(1); }
  else if (key === 'k' || key === 'p') { e.preventDefault(); moveSelection(-1); }
  else if (key === ' ') {
    if (e.target.closest && e.target.closest('button, a, .art')) return;
    e.preventDefault();
    if (!moveSelection(e.shiftKey ? -1 : 1) && !e.shiftKey) advanceToNextFeed();
  }
  else if (key === 'o' || key === 'Enter') {
    if (key === 'Enter' && e.target.closest &&
        e.target.closest('button, a, .art')) return;
    const row = selectedRow();
    if (!row) return;
    e.preventDefault();
    if (STATE.open && STATE.open.key === row.dataset.key &&
        STATE.layout !== 'list' && STATE.layout !== 'expanded') closePanel();
    else row.click();
  }
  else if (key === 'f' || key === 'm' || key === 'v') {
    const entry = openEntry();
    if (!entry) return;
    if (key === 'f') toggleStar(entry.feed, entry.it);
    else if (key === 'm') toggleRead(entry.feed, entry.it);
    else if (/^https?:\/\//i.test(entry.it.link || '')) {
      window.open(entry.it.link, '_blank', 'noopener');
    }
  }
});

let noteTimer = null;
function flashNote(msg, undo) {
  const el = document.getElementById('gen-note');
  el.textContent = msg;
  if (undo) {
    const btn = document.createElement('button');
    btn.textContent = 'Undo';
    btn.onclick = () => { undo(); el.classList.remove('show'); };
    el.appendChild(btn);
  }
  el.classList.add('show');
  clearTimeout(noteTimer);
  noteTimer = setTimeout(() => el.classList.remove('show'), undo ? 8000 : 4000);
}
document.getElementById('clear-read').addEventListener('click', () => {
  READ = new Set();
  saveSet(READ);
  renderTree();
  renderNews();
  flashNote('All articles marked unread');
});

/* ---------- touch: swipe rows / panel (Phase 3 mobile) ----------
   Right on a row marks read, left stars; right on the open panel closes
   it. Horizontal-dominant, thresholded, and click-suppressed afterwards
   so a swipe does not also open the article. */
let swipeStart = null;
let swipeSuppressClickUntil = 0;
document.addEventListener('touchstart', (e) => {
  const t = e.changedTouches[0];
  swipeStart = { x: t.clientX, y: t.clientY,
                 row: e.target.closest ? e.target.closest('#news .art') : null,
                 panel: !!(e.target.closest && e.target.closest('#panel.open')) };
}, { passive: true });
document.addEventListener('touchend', (e) => {
  if (!swipeStart) return;
  const t = e.changedTouches[0];
  const dx = t.clientX - swipeStart.x;
  const dy = t.clientY - swipeStart.y;
  const start = swipeStart;
  swipeStart = null;
  if (Math.abs(dx) < 70 || Math.abs(dx) < Math.abs(dy) * 1.6) return;
  swipeSuppressClickUntil = Date.now() + 400;
  if (start.panel && dx > 0) { closePanel(); return; }
  if (!start.row) return;
  const entry = entryForKey(start.row.dataset.key, start.row.dataset.feed);
  if (!entry) return;
  const { feed, it } = entry;
  if (dx > 0) {
    if (!READ.has(itemKey(feed.file, it))) {
      markRead(feed, it, start.row);
      flashNote('Marked read');
      if (STATE.mode === 'unread') renderNews();
    }
  } else {
    toggleStar(feed, it);
    flashNote(isStarred(feed.file, it) ? 'Starred' : 'Unstarred');
  }
}, { passive: true });
document.addEventListener('click', (e) => {
  if (Date.now() < swipeSuppressClickUntil && e.target.closest &&
      e.target.closest('#news .art')) {
    e.stopPropagation();
    e.preventDefault();
  }
}, true);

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

/* ---------- hash routing / session restoration ----------
   The URL names where you are: #/section/starred, #/folder/<name>,
   #/feed/<file>, #/search?q=<terms>, with ?mode=all and
   &a=<feed::guid> for the open article. Reload, Back/Forward, deep
   links and the service-worker update reload all land back in the
   same place; scroll position rides in sessionStorage per route. */
let routeApplying = false;
let lastRouteHash = '';
function currentRouteHash() {
  let path;
  if (STATE.current) path = '#/feed/' + encodeURIComponent(STATE.current);
  else if (STATE.folder) path = '#/folder/' + encodeURIComponent(STATE.folder);
  else if (STATE.section === 'search') path = '#/search';
  else path = '#/section/' + encodeURIComponent(STATE.section || 'newsfeed');
  const params = new URLSearchParams();
  if (STATE.section === 'search' && STATE.query) params.set('q', STATE.query);
  if (STATE.mode === 'all') params.set('mode', 'all');
  if (STATE.open) params.set('a', STATE.open.key);
  const qs = params.toString();
  return path + (qs ? '?' + qs : '');
}
function writeRoute(replace) {
  const hash = currentRouteHash();
  if (hash === location.hash) { lastRouteHash = hash; return; }
  lastRouteHash = hash;
  try {
    history[replace || routeApplying ? 'replaceState' : 'pushState'](
      null, '', hash);
  } catch (e) { location.hash = hash; }
}
function parseRoute(hash) {
  const raw = (hash || '').replace(/^#/, '');
  if (!raw.startsWith('/')) return null;
  const [path, qs] = raw.split('?');
  const parts = path.split('/').filter(Boolean).map(decodeURIComponent);
  const params = new URLSearchParams(qs || '');
  return { parts: parts, params: params };
}
function saveScroll() {
  const news = document.getElementById('news');
  if (!news) return;
  try {
    sessionStorage.setItem(
      'localreader.scroll.' + currentRouteHash(), String(news.scrollTop));
  } catch (e) {}
}
function restoreScroll() {
  const news = document.getElementById('news');
  if (!news) return;
  try {
    const v = Number(sessionStorage.getItem(
      'localreader.scroll.' + currentRouteHash()));
    if (v > 0) news.scrollTop = v;
  } catch (e) {}
}
async function applyRoute() {
  const route = parseRoute(location.hash);
  if (!route) return false;
  routeApplying = true;
  try {
    const mode = route.params.get('mode');
    if (mode === 'all' || mode === 'unread') {
      applyMode(mode);
      try { localStorage.setItem(MODE_KEY, STATE.mode); } catch (e) {}
    }
    const [kind, arg] = route.parts;
    if (kind === 'feed' && arg) await selectFeed(arg);
    else if (kind === 'folder' && arg) await selectFolder(arg);
    else if (kind === 'search') {
      await selectSearch(route.params.get('q') || '');
    } else if (kind === 'section'
        && ['newsfeed', 'today', 'starred'].includes(arg)) {
      await selectSection(arg);
    } else {
      return false;
    }
    const openKey = route.params.get('a');
    if (openKey) {
      const row = [...document.querySelectorAll('#news .art')]
        .find(r => r.dataset.key === openKey);
      if (row) { row.click(); row.scrollIntoView({ block: 'nearest' }); }
    }
    restoreScroll();
    lastRouteHash = location.hash;
    return true;
  } finally {
    routeApplying = false;
  }
}
window.addEventListener('hashchange', () => {
  if (location.hash === lastRouteHash) return;
  saveScroll();
  applyRoute().catch(() => {});
});
document.getElementById('news').addEventListener('scroll', () => {
  saveScroll();
}, { passive: true });

async function boot(reload) {
  const news = document.getElementById('news');
  if (reload) news.innerHTML = '<div class="loader" role="status">Refreshing…</div>';
  try {
    STATE.toc = await ADAPTER.toc();
    // Before rendering: a regenerated feed's items are all unread again.
    const reset = syncReadState(STATE.toc.flatMap(g => g.feeds));
    if (reload) {
      STATE.feeds = {};
      // Bodies live in the adapter's XML cache (static build); without
      // clearing it Refresh re-served the previous generation's bodies.
      if (ADAPTER.clearBodyCache) ADAPTER.clearBodyCache();
      STATE.open = null;
    }
    renderTree();
    if (!reload && location.hash && await applyRoute()) {
      // Deep link / reload / SW-update recovery landed where the
      // URL said; nothing else to restore.
    } else if (!allFeedMetas().length) {
      news.innerHTML = '<div class="empty" role="status">No feeds found.' +
        (ADAPTER.emptyHint ? '<br>' + h(ADAPTER.emptyHint) : '') + '</div>';
    } else if (STATE.current) {
      await selectFeed(STATE.current);
    } else if (STATE.folder) {
      await selectFolder(STATE.folder);
    } else {
      // Newsfeed is home, Inoreader-style; a refresh stays where you were.
      await selectSection(STATE.section || 'newsfeed');
    }
    if (reset) flashNote(reset + ' feed' + (reset === 1 ? '' : 's') + ' regenerated — read state reset');
  } catch (e) {
    news.innerHTML = '<div class="error" role="alert">Could not load the feed list. ' + h(e.message) + '<br>Use Refresh feeds to try again.</div>';
  }
}
__THEME_PICKER_JS__
applyTextSize();
if (window.matchMedia('(max-width: 640px)').matches) {
  document.body.classList.add('sidebar-hidden');
}
applyMode(storedMode());
applyUpdatedOnly(storedUpdatedOnly());
refreshSyncUi();
registerServiceWorker();
boot(false).then(() => {
  if (syncConfig()) syncNow('load').catch((e) =>
    syncStatus('Sync failed: ' + (e.message || 'network error'), true));
});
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
        if parsed.path in ("/", "/reader", "/reader.html"):
            self._send(200, "text/html; charset=utf-8", HTML_PAGE)
        elif parsed.path == "/sw.js":
            # Same generated worker the published site carries at its root;
            # served from the template so local PWA behaviour matches.
            self._send(200, "text/javascript; charset=utf-8",
                       sw_source(version_stamp(HTML_PAGE)))
        elif parsed.path == "/feeds/reader-pwa/manifest.webmanifest":
            self._send(200, "application/manifest+json",
                       json.dumps(pwa_manifest()))
        elif parsed.path in ("/feeds/reader-pwa/icon-192.png",
                             "/feeds/reader-pwa/icon-512.png",
                             "/feeds/reader-pwa/icon-maskable-512.png"):
            # Fixed allowlist of icon names; nothing off the request
            # reaches a filesystem path (icons are generated in memory).
            name = parsed.path.rsplit("/", 1)[-1]
            size = 192 if "192" in name else 512
            self._send_bytes(200, "image/png",
                             icon_png(size, maskable="maskable" in name))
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
        feed = parse_feed(path)
        if qs.get("meta", [None])[0] == "1":
            # Metadata only: bodies are fetched per article via body(), so
            # Newsfeed first-open is not the whole 14 MB of feed XML.
            feed = {**feed, "items": [
                {k: v for k, v in item.items() if k != "desc_html"}
                for item in feed["items"]
            ]}
        self._send(200, "application/json", json.dumps(feed))

    def _send_bytes(self, code: int, ctype: str, data: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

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
    parser.add_argument(
        "--host", default="127.0.0.1",
        help="Bind address (default loopback; the reader is unauthenticated, "
             "so only widen this on a trusted network)",
    )
    args = parser.parse_args()

    if not any(FEEDS_DIR.glob("*.xml")):
        print("No feeds found yet. Generate them first:")
        print(f"    PYTHONPATH=. python3 {REPO_ROOT / 'scripts' / 'generate_feeds.py'}")
        return 1

    server = ThreadingHTTPServer((args.host, args.port), Handler)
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