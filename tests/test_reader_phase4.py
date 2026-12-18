"""Phase 4: optional Gist sync + PWA (manifest/icons/service worker).

Sync logic is the page's own JavaScript driven under node (merge semantics,
junk rejection, token never entering a snapshot). PWA assets are generated
by scripts/reader_pwa.py; the worker's gate/sync exclusions are asserted
on the generated source.
"""
from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
import textwrap

import pytest

from scripts import local_reader as lr
from scripts.generate_reader import build_page, generate_reader
from scripts.reader_pwa import (
    icon_png,
    manifest,
    sw_source,
    version_stamp,
    write_pwa_assets,
)

requires_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


def _run_node(source: str) -> str:
    result = subprocess.run(
        ["node", "-e", source], capture_output=True, text=True,
        timeout=60, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _sync_harness(body: str) -> str:
    start = lr.HTML_PAGE.index("/* ---------- persistence ---------- */")
    end = lr.HTML_PAGE.index("/* ---------- helpers ---------- */")
    return textwrap.dedent(
        f"""
        const store = {{}};
        global.localStorage = {{
          getItem: (k) => (k in store ? store[k] : null),
          setItem: (k, v) => {{ store[k] = String(v); }},
          removeItem: (k) => {{ delete store[k]; }},
        }};
        const KEY = 'localreader.read.';
        {lr.HTML_PAGE[start:end]}
        {body}
        """
    )


def _snap(read, starred, ev_read=None, ev_star=None, settings=None, at=0):
    return {
        "version": 2, "read": read, "starred": starred,
        "events": {"read": ev_read or {}, "starred": ev_star or {}},
        "settings": settings, "settingsAt": at,
    }


@requires_node
class TestSyncMerge:
    def test_union_and_tombstone_latest_event_wins(self):
        local = _snap(["a.xml::1", "a.xml::2"], [], {"a.xml::1": 100, "a.xml::2": 100})
        remote = _snap(["a.xml::2", "a.xml::3"], ["b.xml::9"],
                       {"a.xml::1": -200, "a.xml::3": 50}, {"b.xml::9": 60})
        out = _run_node(_sync_harness(f"""
            const merged = mergeSyncStates(
              cleanSyncState({json.dumps(local)}),
              cleanSyncState({json.dumps(remote)}));
            console.log(JSON.stringify({{read: merged.read, starred: merged.starred}}));
        """))
        # a::1 removed remotely at t=200 beats local add t=100; a::2/a::3 union.
        assert json.loads(out) == {
            "read": ["a.xml::2", "a.xml::3"], "starred": ["b.xml::9"],
        }

    def test_legacy_keys_without_events_union(self):
        out = _run_node(_sync_harness("""
            const merged = mergeSyncStates(
              cleanSyncState({read: ['a.xml::1'], starred: []}),
              cleanSyncState({read: ['a.xml::2'], starred: []}));
            console.log(JSON.stringify(merged.read));
        """))
        assert json.loads(out) == ["a.xml::1", "a.xml::2"]

    def test_newer_settings_win_wholesale(self):
        settings = {"theme": "dark", "mode": "all",
                    "view": {"layout": "list", "density": "ultra",
                             "sort": "oldest", "group": "date"},
                    "scrollMark": True, "textSize": 19}
        local = _snap([], [], settings=None, at=10)
        remote = _snap([], [], settings=settings, at=20)
        out = _run_node(_sync_harness(f"""
            const merged = mergeSyncStates(
              cleanSyncState({json.dumps(local)}),
              cleanSyncState({json.dumps(remote)}));
            console.log(JSON.stringify(merged.settings));
        """))
        assert json.loads(out)["theme"] == "dark"
        assert json.loads(out)["view"]["density"] == "ultra"

    @pytest.mark.parametrize("junk", [
        "null", "[]", "'text'", "{read: 'nope'}",
        "{read: ['no-separator']}", "{read: [42]}",
        "{token: 'ghp_secret', read: []}",
        "{events: {read: {'a.xml::1': 'soon'}}}",
    ])
    def test_junk_snapshots_rejected(self, junk):
        out = _run_node(_sync_harness(
            f"console.log(JSON.stringify(cleanSyncState({junk})));"
        ))
        assert json.loads(out) is None

    def test_snapshot_never_contains_token(self):
        out = _run_node(_sync_harness("""
            saveSyncConfig({token: 'ghp_TESTTOKEN', gistId: 'abc', lastSync: 1});
            READ.add('a.xml::1'); saveSet(READ);
            const snap = JSON.stringify(exportState());
            console.log(JSON.stringify({
              leaks: snap.includes('ghp_TESTTOKEN'),
              cfg: syncConfig().gistId,
            }));
            saveSyncConfig(null);
            console.log(JSON.stringify({after: syncConfig()}));
        """))
        lines = [json.loads(line) for line in out.splitlines()]
        assert lines[0] == {"leaks": False, "cfg": "abc"}
        assert lines[1] == {"after": None}  # disconnect wipes token+id

    def test_track_diff_records_tombstone(self):
        out = _run_node(_sync_harness("""
            READ.add('a.xml::1'); saveSet(READ);
            const added = stateEvents().read['a.xml::1'] > 0;
            READ.delete('a.xml::1'); saveSet(READ);
            const removed = stateEvents().read['a.xml::1'] < 0;
            console.log(JSON.stringify({added, removed}));
        """))
        assert json.loads(out) == {"added": True, "removed": True}

    def test_import_v1_union_keeps_local_settings(self):
        out = _run_node(_sync_harness("""
            const r = importState({version: 1, read: ['a.xml::1'],
              starred: [], views: {global: {layout: 'card', density: 'ultra',
              sort: 'newest', group: 'none'}}});
            console.log(JSON.stringify({r, view: viewFor(),
              theme: currentSettings().theme}));
        """))
        data = json.loads(out)
        assert data["r"] == {"read": 1, "starred": 0}
        assert data["view"]["layout"] == "card"
        assert data["theme"] == "catppuccin"


class TestSyncUi:
    def test_options_has_sync_section_off_by_default(self):
        page = build_page()
        assert 'id="sync-token"' in page
        assert 'type="password" id="sync-token"' in page
        assert "Gist read/write access" in page
        assert "stored only in this browser" in page
        # No token value is ever baked into the page.
        assert not re.search(r"ghp_[A-Za-z0-9]{20,}", page)

    def test_gist_api_shape(self):
        page = lr.HTML_PAGE
        assert "fetch(" in page and "gistRequest" in page
        assert "'Authorization': 'Bearer ' + cfg.token" in page
        assert "public: false" in page  # created gists are private
        assert "reader-state.json" in page


class TestPwaAssets:
    def test_manifest_shape_and_scope(self):
        m = manifest()
        assert m["display"] == "standalone"
        assert m["start_url"] == "../../reader.html"
        assert m["scope"] == "../../"
        assert m["theme_color"] == "#1e1e2e"
        sizes = {i["sizes"] for i in m["icons"]}
        assert {"192x192", "512x512"} <= sizes
        assert any(i["purpose"] == "maskable" for i in m["icons"])

    @pytest.mark.parametrize("size,maskable", [(192, False), (512, False), (512, True)])
    def test_icons_are_real_pngs_of_the_right_size(self, size, maskable):
        data = icon_png(size, maskable)
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        w, h = struct.unpack(">II", data[16:24])
        assert (w, h) == (size, size)

    def test_write_assets(self, tmp_path):
        paths = write_pwa_assets(tmp_path, "<html>page</html>")
        for name in ("manifest.webmanifest", "icon-192.png", "icon-512.png",
                     "icon-maskable-512.png", "sw.js"):
            assert paths[name].is_file(), name
        m = json.loads(paths["manifest.webmanifest"].read_text())
        assert m["name"] == "Feed Reader"

    def test_sw_exclusions_and_caches(self):
        sw = sw_source("abc123")
        assert "abc123" in sw
        # Sync traffic and non-GET never cached.
        assert "hostname ===" in sw  # sync host bypass, see reader_pwa
        assert "req.method !== 'GET'" in sw
        # Shell + data caches, SWR for metadata/XML, update via message.
        assert "reader-shell-" in sw and "reader-data-v1" in sw
        assert "SKIP_WAITING" in sw
        assert "manifest" in sw and "reader-pwa" in sw
        # No credential material in the worker.
        assert "Authorization" not in sw and "token" not in sw.lower()

    def test_version_stamp_changes_with_page(self):
        assert version_stamp("a") != version_stamp("b")
        assert version_stamp("a") == version_stamp("a")

    def test_page_links_manifest_and_registers_sw(self):
        page = build_page()
        assert 'rel="manifest" href="feeds/reader-pwa/manifest.webmanifest"' in page
        assert "navigator.serviceWorker.register('sw.js')" in page
        assert 'id="pwa-install"' in page
        assert 'id="pwa-update"' in page
        # Gate still injected on the published page.
        assert "rssgate" in page

    def test_generate_reader_writes_pwa_assets(self, tmp_path):
        feeds = tmp_path / "feeds"
        feeds.mkdir()
        (feeds / "alpha.xml").write_text(
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<title>A</title><link>https://a.example/</link>"
            "<item><title>One</title><link>https://a.example/1</link>"
            "<guid>g1</guid></item></channel></rss>",
            encoding="utf-8",
        )
        out = tmp_path / "reader.html"
        generate_reader(feeds_dir=feeds, output_file=out,
                        manifest_file=feeds / "manifest.json")
        assert (feeds / "reader-pwa" / "manifest.webmanifest").is_file()
        assert (feeds / "reader-pwa" / "icon-512.png").is_file()
        sw = (tmp_path / "sw.js").read_text(encoding="utf-8")
        assert "reader-shell-" in sw
        assert "__VERSION__" not in sw
