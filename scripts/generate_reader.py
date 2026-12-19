#!/usr/bin/env python3
"""Build the static reader page deployed to GitHub Pages.

The local reader (``scripts/local_reader.py``) serves the same page from a
Python HTTP server with a JSON API behind it. GitHub Pages serves static files
only, so this script renders the *same* page with its data layer replaced:

- ``reader.html`` at the repo root -- the page, byte-identical to the local one
  except for the block between the ``ADAPTER:BEGIN``/``ADAPTER:END`` sentinels,
  which is swapped for a browser-side implementation, and the password gate the
  *published* page carries (``scripts/pages_gate.py``; the local reader is not
  gated -- it is not public, and neither is the password).
- ``feeds/manifest.json`` -- the sidebar table of contents: folders, feed names,
  item counts, guids and dates, so the tree (and Today/expiry counts) renders
  from one small request instead of parsing 14 MB of XML up front.
- ``feeds/reader/<feed>.json`` -- per-feed article *metadata* (title, snippet,
  thumbnail, date; no bodies). Newsfeed/Today/Starred load these instead of
  every feed's XML; a body is fetched from the feed XML only when an article
  is opened. The Pages artifact copies all of ``feeds/``, so no workflow
  change is needed to publish them.

The static adapter fetches ``feeds/<file>.xml`` on demand from
raw.githubusercontent.com and parses it with the browser's own DOMParser.
Feed XML is served from a different origin (raw.githubusercontent.com sends
``Access-Control-Allow-Origin: *``), so CORS is handled by the server.
The feed is fetched from raw.githubusercontent.com rather than the Pages
origin to bypass the GitHub Pages CDN cache, which can serve stale feed
files for hours after a regeneration.

What deliberately differs from the local reader: the published reader carries no
``token`` per feed. The local token is ``mtime_ns-size``, which moves whenever a
feed is rewritten -- on Pages that is every hour, for every feed, so read state
would be wiped continuously. Instead the manifest carries each feed's item
``guids``, which lets :func:`syncReadState` in the shared page prune keys for
items that aged out while keeping the marks for everything still present.

Run:
    PYTHONPATH=. python scripts/generate_reader.py
"""
from __future__ import annotations

import json
import os
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from local_reader import (
    ADAPTER_BEGIN,
    ADAPTER_END,
    HTML_PAGE,
    iter_feed_files,
    parse_feed,
)

# Imported by its package path, unlike the flat `local_reader` above: the
# sys.path fix on line 43 only covers `scripts/`, and this module needs the repo
# root (the same PYTHONPATH=. that generate_index.py already requires).
from scripts.feed_icons import fetch_icon, site_urls
from scripts.pages_gate import inject as inject_gate
from scripts.reader_pwa import sw_source, version_stamp, write_pwa_assets

REPO_ROOT = Path(__file__).resolve().parent.parent
FEEDS_DIR = REPO_ROOT / "feeds"
OUTPUT_FILE = REPO_ROOT / "reader.html"
MANIFEST_FILE = FEEDS_DIR / "manifest.json"
CONFIG_FILE = REPO_ROOT / "config" / "sites.yaml"
# Icons are refetched at most weekly; the previous manifest is the cache.
ICON_CACHE_MAX_AGE = timedelta(days=7)

# Mirrors core/feed.py's content namespace, used for the article body.
CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}encoded"

# Feed XML is fetched from raw.githubusercontent.com rather than the Pages
# origin. GitHub Pages sits behind a Fastly CDN that caches static files for
# hours, so a freshly regenerated feed can sit stale next to a reader that
# already points at it. raw.githubusercontent.com is not cached the same way
# and sends Access-Control-Allow-Origin: *, so the cross-origin fetch works.
# The manifest stays on Pages: it is tiny, and it carries the folder structure
# the sidebar needs.
RAW_FEED_BASE = "https://raw.githubusercontent.com/ibaciu6/rss-generator/main/feeds/"

STATIC_ADAPTER = """const RAW_FEED_BASE = "https://raw.githubusercontent.com/ibaciu6/rss-generator/main/feeds/";
const ADAPTER = {
  emptyHint: 'feeds/manifest.json lists no feeds \\u2014 run generate_feeds.py, then generate_reader.py. A missing manifest raises instead of landing here.',
  async toc() {
    const r = await fetch('feeds/manifest.json', { cache: 'no-store' });
    if (!r.ok) throw new Error('manifest.json failed (HTTP ' + r.status + ')');
    return (await r.json()).folders;
  },
  /* Metadata first: feeds/reader/<feed>.json carries everything the list
     needs without article bodies, so Newsfeed first-open is ~1 MB of JSON
     instead of ~14 MB of XML. Bodies load per article via body(). A meta
     404 (older deploy) falls back to parsing the XML whole. */
  async feed(file) {
    const stem = file.replace(/\\.xml$/, '');
    const r = await fetch('feeds/reader/' + encodeURIComponent(stem) + '.json',
      { cache: 'no-store' });
    if (r.ok) return r.json();
    return this._feedXml(file);
  },
  async body(file, item) {
    const full = await this._feedXml(file);
    const hit = full.items.find(i =>
      (i.guid || i.link || i.title) === (item.guid || item.link || item.title));
    return hit ? hit.desc_html : '';
  },
  /* Promise-cached and bounded: expanded layout used to fetch and
     DOM-parse the same feed XML once per row concurrently, and the
     cache then retained every feed's bodies for the page's life.
     In-flight requests dedupe on _xmlPromises; settled feeds live in
     an 8-entry LRU. A failed fetch clears its promise so a retry
     (Refresh, reopening) can succeed. */
  _xmlCache: {},
  _xmlPromises: {},
  clearBodyCache() { this._xmlCache = {}; this._xmlPromises = {}; },
  async _feedXml(file) {
    const hit = this._xmlCache[file];
    if (hit) {
      delete this._xmlCache[file];
      this._xmlCache[file] = hit;
      return hit;
    }
    if (!this._xmlPromises[file]) {
      this._xmlPromises[file] = this._fetchFeedXml(file)
        .finally(() => { delete this._xmlPromises[file]; });
    }
    const feed = await this._xmlPromises[file];
    this._xmlCache[file] = feed;
    const keys = Object.keys(this._xmlCache);
    while (keys.length > 8) delete this._xmlCache[keys.shift()];
    return feed;
  },
  async _fetchFeedXml(file) {
    const r = await fetch(RAW_FEED_BASE + encodeURIComponent(file), { cache: 'no-store' });
    if (!r.ok) throw new Error('feed ' + file + ' failed (HTTP ' + r.status + ')');
    const doc = new DOMParser().parseFromString(await r.text(), 'application/xml');
    if (doc.querySelector('parsererror')) throw new Error('feed ' + file + ' is not valid XML');
    let channel = doc.documentElement;
    if (channel.localName !== 'channel') {
      channel = doc.getElementsByTagName('channel')[0] || channel;
    }
    const text = (el, tag) => {
      const n = el.getElementsByTagName(tag)[0];
      return n ? (n.textContent || '').trim() : '';
    };
    const feed = {
      file: file,
      name: '', folder: '', title: text(channel, 'title'),
      link: text(channel, 'link'), description: text(channel, 'description'),
      items: [],
    };
    for (const item of channel.getElementsByTagName('item')) {
      const encoded = item.getElementsByTagNameNS(
        'http://purl.org/rss/1.0/modules/content/', 'encoded')[0];
      const summary = text(item, 'description');
      const desc = (encoded && encoded.textContent ? encoded.textContent
                    : summary) || '';
      const mediaThumb = item.getElementsByTagNameNS(
        'http://search.yahoo.com/mrss/', 'thumbnail')[0];
      const thumbUrl = mediaThumb ? (mediaThumb.getAttribute('url') || '').trim() : '';
      const raw = text(item, 'pubDate');
      const guid = text(item, 'guid') || text(item, 'link');
      const creator = item.getElementsByTagNameNS(
        'http://purl.org/dc/elements/1.1/', 'creator')[0];
      const bodyText = plainText(desc);
      feed.items.push({
        title: text(item, 'title'),
        link: text(item, 'link'),
        date: raw ? stamp(raw) : '',
        guid: guid,
        author: creator ? (creator.textContent || '').trim() : text(item, 'author'),
        desc_html: desc.trim(),
        snippet: (summary && !summary.includes('<') ? summary : bodyText).slice(0, 320),
        thumb: /^https?:\/\//i.test(thumbUrl) ? thumbUrl : thumbOf(desc),
        words: bodyText ? bodyText.split(/\s+/).length : 0,
      });
    }
    feed.items.sort((a, b) => {
      if (!a.date && !b.date) return 0;
      if (!a.date) return 1;
      if (!b.date) return -1;
      return new Date(b.date) - new Date(a.date);
    });
    feed.item_count = feed.items.length;
    return feed;
  },
};

/* RFC 822 -> 'YYYY-MM-DD HH:MM', rendered in the offset the feed itself gave.

   Not the browser's timezone. Python's _feed_date does the same, and the two
   readers are meant to agree: using local time here would show 09:30 for an
   item stamped 07:30 +0000 to anyone east of Greenwich, and shift every date
   again for anyone west. Only numeric offsets (and Z/UT/GMT) are handled,
   which is all the feeds use; a named zone falls back to offset 0 rather than
   to a guess. */
function stamp(raw) {
  const m = /(?:([+-])(\\d{2})(\\d{2})|(?:Z|UT|GMT))\\s*$/.exec(raw.trim());
  let offsetMin = 0;
  if (m && m[1]) offsetMin = (Number(m[2]) * 60 + Number(m[3])) * (m[1] === '-' ? -1 : 1);
  const t = Date.parse(raw);
  if (Number.isNaN(t)) return '';
  const d = new Date(t + offsetMin * 60000);
  const p = (n) => String(n).padStart(2, '0');
  return d.getUTCFullYear() + '-' + p(d.getUTCMonth() + 1) + '-' + p(d.getUTCDate()) +
         ' ' + p(d.getUTCHours()) + ':' + p(d.getUTCMinutes());
}

/* Same helper as the Python side (plain_text), so a
   search hit matches what the local reader would have found. */
function plainText(html) {
  // A <template> parses inertly: article HTML is untrusted, and assigning it
  // to a live element's innerHTML would fire an <img onerror> before the
  // article is even opened. The fallback keeps the node test shim working.
  const d = document.createElement('template');
  d.innerHTML = html;
  const root = d.content || d;
  return (root.textContent || '').replace(/\\s+/g, ' ').trim();
}
/* First article image for the magazine row; absolute http(s) only, the
   same rule as extract_thumb on the Python side. */
function thumbOf(html) {
  const m = /<img[^>]+src\\s*=\\s*["']([^"']+)["']/gi;
  let hit;
  while ((hit = m.exec(html)) !== null) {
    const ta = document.createElement('textarea');
    ta.innerHTML = hit[1];
    const url = ta.value.trim();
    if (/^https?:\\/\\//i.test(url)) return url;
  }
  return '';
}
"""


def swap_adapter(page: str, adapter: str) -> str:
    """Replace the block between the two adapter sentinels.

    Everything outside the sentinels is the shared UI and must survive
    untouched, otherwise the published reader can drift from the local one.
    """
    start = page.index(ADAPTER_BEGIN)
    end = page.index(ADAPTER_END)
    if start > end:
        raise ValueError("adapter sentinels are out of order")
    # tail starts *after* the end sentinel -- it is re-emitted below, so slicing
    # from `end` would duplicate it.
    head = page[:start]
    tail = page[end + len(ADAPTER_END) :]
    return f"{head}{ADAPTER_BEGIN}\n{adapter}\n{ADAPTER_END}{tail}"


def _item_guids(path: Path) -> list[str]:
    """Item guids of one feed, in feed order.

    Only the ids are needed -- the reader's stored read state is keyed on them
    -- so this reads the guid element and stops there rather than building the
    description, snippet and tag list for every item.
    """
    guids: list[str] = []
    try:
        channel = ET.parse(path).getroot().find("channel")
        if channel is None:
            return guids
        for item in channel.findall("item"):

            def _txt(name: str, _item=item) -> str:
                el = _item.find(name)
                return el.text.strip() if el is not None and el.text else ""

            guids.append(_txt("guid") or _txt("link") or _txt("title"))
    except ET.ParseError:
        # A feed that will not parse still belongs in the tree, so the sidebar
        # can show it and the reader can report the error when it is opened.
        return guids
    return guids


def _disabled_feed_files() -> set[str]:
    """Feed files whose site is `enabled: false` in sites.yaml.

    The reader is generated before the publish orphan sweep removes a
    disabled site's stale file, so without this the manifest would
    list a feed whose XML the same run then deletes from main
    (reddit-scenereleases, disabled 2026-12-19). Orphan files with no
    config entry are not disabled and stay listed.
    """
    try:
        from core.config import load_config

        return {
            site.feed_file
            for site in load_config(CONFIG_FILE).sites
            if not site.enabled
        }
    except Exception:
        return set()


def build_manifest(feeds_dir: Path = FEEDS_DIR, icons: dict[str, str] | None = None) -> dict:
    """The sidebar TOC: one small request instead of parsing every feed."""
    disabled = _disabled_feed_files()
    folders: dict[str, list[dict]] = {}
    for path in sorted(feeds_dir.glob("*.xml")):
        if path.name in disabled:
            continue
        feed = parse_feed(path, with_items=False)
        folders.setdefault(feed["folder"], []).append(
            {
                "file": feed["file"],
                "name": feed["name"],
                "title": feed["title"],
                "link": feed["link"],
                "unread_count": feed["item_count"],
                "item_count": feed["item_count"],
                # No `token` on purpose -- see the module docstring. `guids` is
                # what lets the page prune read state without wiping it;
                # `dates` (parallel) drives Today + 30-day expiry counts.
                "guids": feed["guids"],
                "dates": feed["dates"],
                "meta": f"reader/{path.stem}.json",
                # Build-time favicon as a data URI ("" = letter tile).
                # Inlined, never hotlinked: see scripts/feed_icons.py.
                "icon": (icons or {}).get(path.name, ""),
            }
        )
    return {
        "generated": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "folders": [
            {"folder": folder, "feeds": feeds}
            for folder, feeds in sorted(folders.items(), key=lambda kv: kv[0])
        ],
    }


def resolve_icons(manifest_file: Path = MANIFEST_FILE) -> dict[str, str]:
    """feed_file -> icon data URI, cached in the previous manifest.

    Fresh cache (< a week) is reused wholesale so the hourly publish does
    not re-fetch 57 sites; a stale cache refetches, keeping the last good
    icon per feed when a fetch fails (403 sites keep their tile or their
    previous icon, never a broken image). RSS_READER_SKIP_ICONS=1 opts
    out entirely (offline generation, tests).
    """
    if os.environ.get("RSS_READER_SKIP_ICONS") == "1":
        return {}
    cached: dict[str, str] = {}
    fresh = False
    try:
        old = json.loads(manifest_file.read_text(encoding="utf-8"))
        cached = {
            f["file"]: f.get("icon", "")
            for g in old.get("folders", [])
            for f in g.get("feeds", [])
            if f.get("icon")
        }
        stamp = datetime.strptime(old.get("generated", ""), "%Y-%m-%d %H:%M UTC")
        fresh = datetime.now(UTC).replace(tzinfo=None) - stamp < ICON_CACHE_MAX_AGE
    except Exception:
        cached, fresh = {}, False
    if fresh and cached:
        return cached
    icons = dict(cached)
    # Bounded parallel fetch: 57 sequential sites (some timing out at 6s)
    # would add minutes to the hourly publish for decoration.
    from concurrent.futures import ThreadPoolExecutor

    urls = site_urls(CONFIG_FILE)
    with ThreadPoolExecutor(max_workers=8) as pool:
        for feed_file, fetched in zip(
            urls, pool.map(fetch_icon, urls.values()), strict=True
        ):
            if fetched:
                icons[feed_file] = fetched
    return icons


def write_meta_files(feeds_dir: Path = FEEDS_DIR) -> int:
    """Per-feed metadata JSON under feeds/reader/, bodies stripped.

    Returns total metadata bytes. Stale meta files for feeds that no longer
    exist are removed so Pages does not keep serving dead sections.
    """
    meta_dir = feeds_dir / "reader"
    meta_dir.mkdir(parents=True, exist_ok=True)
    live = set()
    total = 0
    disabled = _disabled_feed_files()
    for path in sorted(feeds_dir.glob("*.xml")):
        if path.name in disabled:
            continue
        feed = parse_feed(path)
        meta = {
            **{k: feed[k] for k in ("file", "name", "folder", "title", "link",
                                     "description", "item_count")},
            # No bodies, and no `id`/`tags`: the page keys state on
            # guid and never rendered tags, and the two fields were
            # ~33% of the metadata payload Newsfeed downloads.
            "items": [
                {k: v for k, v in item.items()
                 if k not in ("desc_html", "id", "tags")}
                for item in feed["items"]
            ],
        }
        raw = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
        (meta_dir / f"{path.stem}.json").write_text(raw, encoding="utf-8")
        live.add(f"{path.stem}.json")
        total += len(raw.encode("utf-8"))
    for stale in meta_dir.glob("*.json"):
        if stale.name not in live:
            stale.unlink()
    return total


def build_page() -> str:
    """The exact bytes of reader.html: shared UI, static adapter, password gate.

    Exposed so a test can syntax-check *the deployed page* rather than a
    near-copy: reader.html is a build artifact and is not in the tree.
    """
    return inject_gate(swap_adapter(HTML_PAGE, STATIC_ADAPTER))


def generate_reader(
    feeds_dir: Path = FEEDS_DIR,
    output_file: Path = OUTPUT_FILE,
    manifest_file: Path = MANIFEST_FILE,
) -> tuple[int, int]:
    """Write reader.html and feeds/manifest.json. Returns (feeds, items)."""
    if not any(feeds_dir.glob("*.xml")):
        raise SystemExit(
            f"No feeds in {feeds_dir} (generate them first: "
            f"PYTHONPATH=. python3 scripts/generate_feeds.py)"
        )

    write_meta_files(feeds_dir)
    # PWA: manifest + icons under feeds/reader-pwa/ (published with feeds/),
    # service worker at the site root next to reader.html -- a worker only
    # controls pages at/below its own path, so sw.js must live there. The
    # publish workflow copies it into the Pages artifact.
    page = build_page()
    write_pwa_assets(feeds_dir, page)
    (output_file.parent / "sw.js").write_text(
        sw_source(version_stamp(page)), encoding="utf-8"
    )
    # Icon fetching is for the real publish only: a tmp feeds_dir (tests,
    # previews) must not hit the network for 57 sites.
    icons = resolve_icons(manifest_file) if feeds_dir == FEEDS_DIR else {}
    manifest = build_manifest(feeds_dir, icons=icons)
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(
        json.dumps(manifest, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )

    output_file.write_text(page, encoding="utf-8")

    n_feeds = sum(len(f["feeds"]) for f in manifest["folders"])
    n_items = sum(f["item_count"] for f in manifest["folders"] for f in f["feeds"])
    return n_feeds, n_items


def main() -> int:
    feeds, items = generate_reader()
    print(
        f"Generated {OUTPUT_FILE} and {MANIFEST_FILE} "
        f"({feeds} feeds, {items} items, {len(list(iter_feed_files()))} feed files)."
    )
    print(
        "The page reads feeds/manifest.json and feeds/<file>.xml relative to its "
        "own URL, so keep reader.html and feeds/ side by side when deploying."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
