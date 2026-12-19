#!/usr/bin/env python3
"""PWA assets for the published reader: manifest, icons, service worker.

Everything here is generated, never committed as binary: ``generate_reader``
writes the assets next to the other build artifacts. The manifest and icons
live under ``feeds/reader-pwa/`` because the Pages artifact copies all of
``feeds/`` wholesale, so they publish with no workflow change. The service
worker is the exception: a worker may only control pages at or below its own
path, so to control ``reader.html`` at the site root the script itself must
sit at the root as ``sw.js``. ``generate_reader`` writes it there; the
publish workflow copies it into the artifact (one ``cp`` line).

Password gate interaction, stated plainly: the worker caches the exact
public bytes of ``reader.html`` the browser already received -- gate script
included -- plus the public feed metadata/XML. It cannot bypass the gate:
the unlock flag lives in ``sessionStorage``, which is never cached, so an
offline launch still asks for the password. What caching changes is only
that the (already public) page and feeds remain readable offline on a
device that has visited before. The sync token and GitHub API responses are
never cached: non-GET and ``api.github.com`` requests bypass the worker.
"""
from __future__ import annotations

import hashlib
import json
import struct
import zlib
from pathlib import Path

# Catppuccin Mocha, matching the reader default theme.
BG = (0x1E, 0x1E, 0x2E)       # base
PANEL = (0x18, 0x18, 0x25)    # mantle
MAUVE = (0xCB, 0xA6, 0xF7)
BLUE = (0x89, 0xB4, 0xFA)
TEXT = (0xCD, 0xD6, 0xF4)

ASSET_DIR = "reader-pwa"
MANIFEST_NAME = "manifest.webmanifest"
ICON_NAMES = ("icon-192.png", "icon-512.png", "icon-maskable-512.png")


def manifest() -> dict:
    """Web app manifest. Lives at feeds/reader-pwa/, so start_url/scope
    climb two levels back to the site root where reader.html sits."""
    return {
        "name": "Feed Reader",
        "short_name": "Reader",
        "description": "Read the generated RSS feeds, offline-capable.",
        "id": "../../reader.html",
        "start_url": "../../reader.html",
        "scope": "../../",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#1e1e2e",
        "theme_color": "#1e1e2e",
        "icons": [
            {"src": "icon-192.png", "sizes": "192x192", "type": "image/png",
             "purpose": "any"},
            {"src": "icon-512.png", "sizes": "512x512", "type": "image/png",
             "purpose": "any"},
            {"src": "icon-maskable-512.png", "sizes": "512x512",
             "type": "image/png", "purpose": "maskable"},
        ],
    }


def _png(width: int, height: int, rows: list[bytes]) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + row for row in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def icon_png(size: int, maskable: bool = False) -> bytes:
    """Catppuccin reader icon drawn in pure Python (no external assets).

    An open book: two text-coloured pages with a mauve spine on the Mocha
    base, a blue unread dot. Maskable keeps the glyph inside the central
    safe zone; the regular icon lets it breathe a little wider.
    """
    inset = size * (0.22 if maskable else 0.14)
    book_w = size - 2 * inset
    book_h = book_w * 0.72
    x0, y0 = inset, (size - book_h) / 2
    spine_w = max(2.0, size * 0.018)
    rows: list[bytes] = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            r, g, b = BG
            # Soft panel disc behind the book.
            dx, dy = x - size / 2, y - size / 2
            if dx * dx + dy * dy < (size * 0.46) ** 2:
                r, g, b = PANEL
            in_book = x0 <= x < x0 + book_w and y0 <= y < y0 + book_h
            if in_book:
                # Pages curve: top/bottom edges bow toward the spine.
                t = abs(x - size / 2) / (book_w / 2)  # 0 spine, 1 edge
                bow = book_h * 0.10 * (1 - t * t)
                if y0 + bow <= y < y0 + book_h - bow * 0.4:
                    r, g, b = TEXT
                    # Text lines on each page.
                    line = (y - y0) % (book_h / 5)
                    margin = book_w * 0.10
                    if (line < max(2.0, size * 0.012)
                            and x0 + margin < x < x0 + book_w - margin
                            and abs(x - size / 2) > margin * 0.8):
                        r, g, b = BG
                if abs(x - size / 2) < spine_w:
                    r, g, b = MAUVE
            # Unread dot, top-right of the book.
            cx, cy, rad = x0 + book_w * 0.94, y0 - size * 0.02, size * 0.055
            if (x - cx) ** 2 + (y - cy) ** 2 < rad * rad:
                r, g, b = BLUE
            row += bytes((r, g, b))
        rows.append(bytes(row))
    return _png(size, size, rows)


# The worker. __VERSION__ is stamped from the page+template hash at
# generation time, so any reader change produces a new shell cache and the
# update prompt in Options; the data cache keeps its name across versions
# so offline articles survive an update.
SW_TEMPLATE = """/* Feed Reader service worker -- generated by scripts/reader_pwa.py.
   Shell: reader.html + manifest + icons. Data: feed manifest, per-feed
   metadata JSON and feed XML (stale-while-revalidate), so the last synced
   articles stay readable offline. The password gate is part of the cached
   page bytes and still runs on every launch; the unlock flag is in
   sessionStorage and is never cached. Sync traffic (api.github.com) and
   every non-GET request bypass the worker entirely. */
'use strict';
var VERSION = '__VERSION__';
var SHELL_CACHE = 'reader-shell-' + VERSION;
var DATA_CACHE = 'reader-data-v1';
var DATA_CACHE_MAX = 160;
var SHELL = [
  './reader.html',
  './feeds/manifest.json',
  './feeds/reader-pwa/manifest.webmanifest',
  './feeds/reader-pwa/icon-192.png',
  './feeds/reader-pwa/icon-512.png',
  './feeds/reader-pwa/icon-maskable-512.png'
];

self.addEventListener('install', function (event) {
  event.waitUntil(
    caches.open(SHELL_CACHE).then(function (cache) {
      // Best-effort precache: one missing asset must not block install.
      return Promise.all(SHELL.map(function (url) {
        return cache.add(url).catch(function () { /* filled on first use */ });
      }));
    })
  );
  // No skipWaiting here: an update waits until the reader's Options
  // "Update available" button (or all tabs closing) activates it, so a
  // session is never swapped mid-read.
});

function trimDataCache(cache) {
  return cache.keys().then(function (keys) {
    var excess = keys.length - DATA_CACHE_MAX;
    if (excess <= 0) return null;
    // cache.keys() is insertion-ordered: oldest entries go first.
    return Promise.all(keys.slice(0, excess).map(function (req) {
      return cache.delete(req);
    }));
  });
}

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys().then(function (names) {
      return Promise.all(names.map(function (name) {
        // Only this reader's own caches: the worker's scope is the site
        // root, so other apps on the origin keep their caches.
        if (name.indexOf('reader-') === 0 &&
            name !== SHELL_CACHE && name !== DATA_CACHE) {
          return caches.delete(name);
        }
        return null;
      }));
    }).then(function () {
      return caches.open(DATA_CACHE).then(trimDataCache);
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener('message', function (event) {
  if (event.data && event.data.type === 'SKIP_WAITING') self.skipWaiting();
});

function staleWhileRevalidate(event, cacheName) {
  return caches.open(cacheName).then(function (cache) {
    return cache.match(event.request).then(function (hit) {
      var refresh = fetch(event.request).then(function (res) {
        if (res && res.ok) {
          var put = cache.put(event.request, res.clone());
          if (cacheName === DATA_CACHE) {
            event.waitUntil(put.then(function () {
              return trimDataCache(cache);
            }).catch(function () {}));
          }
        }
        return res;
      }).catch(function (err) {
        if (hit) return hit;
        throw err;
      });
      event.waitUntil(refresh.catch(function () {}));
      return hit || refresh;
    });
  });
}

self.addEventListener('fetch', function (event) {
  var req = event.request;
  if (req.method !== 'GET') return;
  var url = new URL(req.url);
  // Sync and anything else on the GitHub API: network only, never cached.
  if (url.hostname === 'api.github.com') return;

  var sameOrigin = url.origin === self.location.origin;
  var isFeedXml = url.hostname === 'raw.githubusercontent.com' &&
    /\/feeds\/[^/]+\.xml$/.test(url.pathname);
  if (!sameOrigin && !isFeedXml) return;

  if (req.mode === 'navigate') {
    // Only the reader's own navigation is ours to cache/serve. The
    // worker controls the whole origin (it must sit at the root), so
    // index/player navigations must pass through untouched -- caching
    // them under ./reader.html poisoned the offline shell.
    if (!/\/(reader\.html|reader)$/.test(url.pathname)) return;
    // Network first so a fresh deploy wins; cached shell when offline.
    event.respondWith(
      fetch(req).then(function (res) {
        if (res && res.ok) {
          var copy = res.clone();
          caches.open(SHELL_CACHE).then(function (c) { c.put('./reader.html', copy); });
        }
        return res;
      }).catch(function () {
        return caches.match('./reader.html', { ignoreSearch: true });
      })
    );
    return;
  }
  if (isFeedXml || /\/feeds\/(manifest\.json|reader\/[^/]+\.json)$/.test(url.pathname)
      || /\/api$/.test(url.pathname)) {
    // /api is the local reader's data layer; caching it the same way makes
    // the localhost reader offline-capable too. The query string is part
    // of the cache key, so list/meta/body stay distinct.
    event.respondWith(staleWhileRevalidate(event, DATA_CACHE));
    return;
  }
  if (/\/(reader\.html|feeds\/reader-pwa\/[^/]+)$/.test(url.pathname)) {
    event.respondWith(staleWhileRevalidate(event, SHELL_CACHE));
  }
});
"""


def sw_source(version: str) -> str:
    return SW_TEMPLATE.replace("__VERSION__", version)


def version_stamp(page_html: str) -> str:
    return hashlib.sha256((page_html + SW_TEMPLATE).encode("utf-8")).hexdigest()[:12]


def write_pwa_assets(feeds_dir: Path, page_html: str) -> dict[str, Path]:
    """Write manifest + icons under feeds/reader-pwa/; return name -> path.

    The service worker text is returned via :func:`sw_source` for the caller
    to place at the site root (``sw.js`` next to ``reader.html``); a copy
    also lands in the asset dir so the published bytes can be inspected.
    """
    out = feeds_dir / ASSET_DIR
    out.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    manifest_path = out / MANIFEST_NAME
    manifest_path.write_text(
        json.dumps(manifest(), indent=2) + "\n", encoding="utf-8"
    )
    paths[MANIFEST_NAME] = manifest_path
    for name, size, maskable in (
        ("icon-192.png", 192, False),
        ("icon-512.png", 512, False),
        ("icon-maskable-512.png", 512, True),
    ):
        p = out / name
        p.write_bytes(icon_png(size, maskable))
        paths[name] = p
    sw_copy = out / "sw.js"
    sw_copy.write_text(sw_source(version_stamp(page_html)), encoding="utf-8")
    paths["sw.js"] = sw_copy
    return paths
