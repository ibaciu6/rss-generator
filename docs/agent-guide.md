# RSS Generator — Complete System Guide

**Read this first if you are a new agent (human or AI) picking up this repository.**
It describes what the project does, how every stage works internally, and the
invariants that will silently break things if you violate them.

For *how to add a site*, see [`PROJECT.md`](../PROJECT.md) — that is the
site-authoring handbook. This document is the architecture/wiring reference.

---

## 1. What this project does

A config-driven feed generator. It scrapes streaming, torrent, blog and
news sites and turns each into a valid RSS 2.0 feed in `feeds/`, then enriches
those feeds with TMDb posters, release years, IMDb/trailer/EpGuides links and full
article bodies, post-processes the HTML, and publishes everything (feeds +
`index.html` + `feeds.opml`) to GitHub Pages.

The entire site list lives in **`config/sites.yaml`**. No site is hardcoded in
Python. Adding a feed means adding a YAML entry. Published at
`https://ibaciu6.github.io/rss-generator/`.

### Site distribution (useful for reasoning about the pipeline)

Every count in this document that describes the site list is deliberately not
written down: the distribution changes with every site added or removed, and a
stale number is worse than none. Ask the config instead:

```bash
python3 - <<'PY'
import yaml
from collections import Counter
sites = yaml.safe_load(open("config/sites.yaml"))["sites"]
on = [s for s in sites.values() if s.get("enabled", True)]
print(f"{len(sites)} configured, {len(on)} enabled")
for key in ("method", "category", "kind", "language"):
    print(key, dict(Counter(s.get(key) for s in on)))
PY
```

Most sites are `method: rss` — native feeds that skip HTML scraping and XPath
entirely. The "interesting" scraping complexity applies to the rest.

---

## 2. Commands

```bash
# Interactive control menu (reader controls + pipeline steps)
./start.sh

# Pipeline steps individually
./start.sh generate | enrich | fix | index | all
./start.sh logs                      # tail the troubleshooting log
PYTHONPATH=. python3 scripts/generate_feeds.py

# Single site. `scripts/generate_feeds.py` forwards argv to the same parser, so
# both of these are equivalent (and neither needs PYTHONPATH).
python3 -m core.cli generate --site showrss
python3 scripts/generate_feeds.py --site showrss.xml   # both name forms work

# ONE feed through the WHOLE flow: get -> enrich -> process. Use this when
# iterating on a single site; it is the same order CI runs.
./start.sh one gabriel-ursan
./start.sh one ghacks thehackernews        # several at once
python3 scripts/refresh_feed.py gabriel-ursan --skip get   # re-enrich only

# Local reader (Inoreader-style UI)
./scripts/start_reader.sh            # menu
./scripts/start_reader.sh start|stop|restart|status|logs|open|regen

# The page GitHub Pages serves (reader.html + feeds/manifest.json)
PYTHONPATH=. python3 scripts/generate_reader.py

# Password gate on the two published pages (index.html, reader.html)
PYTHONPATH=. python3 scripts/pages_gate.py --check          # password vs. verifier
PYTHONPATH=. python3 scripts/pages_gate.py --set-password   # rotate (reads .pages_pass.txt)

# Static site preview
./scripts/serve.sh [port]            # default 8080; reader is a different server

# Tests / lint
PYTHONPATH=. python3 -m pytest tests/ -q
python3 -m ruff check .
```

`start.sh` sources the gitignored `.env` with `set -a`, so `TMDB_API_KEY` reaches
every pipeline step. An already-exported variable wins over the file.

---

## 3. Repository map

```
config/sites.yaml          SOURCE OF TRUTH — every site definition
config/pages-gate.json     PUBLIC password verifier for the two HTML pages (§9.2)
core/
  config.py                SiteConfig / Config dataclasses, load_config, validation
  engine.py                GenerationEngine — orchestration, fetch ladder, filtering
  feed.py                  RSS writing (feedgen), poster sizing
  profiles.py              module-profile registry — category/kind/folder axes, resolved once
  tmdb.py                  TMDb client: lookup/search, 3-tier cache, rate limit
  logging_utils.py         structlog JSON configuration
  cli.py                   argparse entry: `generate`, `onboard-site`
  onboarding.py            Interactive site discovery (869 lines, separate concern)
scraper/
  fetcher.py               Fetcher — http -> cloudscraper -> playwright chain
  parser.py                Parser — XPath 2.0, RSS/Atom, WordPress JSON, dates
scripts/
  generate_feeds.py        wrapper: fixes sys.path, forwards argv -> core.cli
  enrich_feeds.py          ORCHESTRATOR: resolved profile -> enrichment mode dispatch
  enrichers/
    streaming_enricher.py  TMDb posters/years, IMDb/trailer links, EpGuides
    player_servers.py      embed server registry + build_player_link()
    article_enricher.py    full article body extraction
    ad_remover.py          ad/boilerplate removal, content extraction
  fix_feeds.py             post-processing: years, poster style, link fixes
  refresh_feed.py          stages 1-3 for named feeds only, + body-length report
  generate_index.py        index.html + feeds.opml
  local_reader.py          local reader: stdlib HTTP server + embedded HTML/JS/CSS
  generate_reader.py       the same page as a static build for GitHub Pages
  pages_gate.py            password gate injected into both published pages
  start_reader.sh          reader control menu
  pull_published_feeds.py  download the CI-published feeds for local review
  audit_feeds.py, onboard_site.py, refresh_*.py — maintenance tools
start.sh                   main control menu + session logging
data/
  allshows.txt             EpGuides title->slug mirror (13.7k lines, 7-day TTL)
  epguides_recent.xml      EpGuides recent-adds mirror (6h TTL; shows missing from allshows.txt)
  tmdb_cache.json          TMDb result cache (30d hit / 5d miss TTL)
feeds/                     generated XML (gitignored locally; CI commits it)
index.html, feeds.opml     derived artifacts (gitignored; feeds.opml is CI-committed)
tests/                     pytest suite, mirrors core/ and scraper/
```

`feeds/`, `index.html`, `feeds.opml`, `.env`, `logs/` are all **gitignored**, so a
local run cannot stage a feed the workflow has not already published. `.pages_pass.txt`
(the gate password, §9.2) is gitignored for the opposite reason: it is a secret that
belongs to one machine. The feeds
are produced **only** by the `update.yml` workflow: it regenerates `feeds/` in
place, commits `feeds/*.xml` plus `feeds.opml` back to `main`, and deploys
`index.html`/`reader.html`/`feeds/` to Pages. `raw.githubusercontent.com/…/main/feeds/…`
(which the OPML, index and reader point at) therefore serves the freshest copy,
off the Pages CDN. Never commit a feed by hand — the hourly run is the only
writer.

---

## 4. The pipeline

```
config/sites.yaml
      │
      ▼
[1] generate_feeds.py ──► feeds/*.xml        (scrape + parse + write RSS)
      │
      ▼
[2] enrich_feeds.py ───► feeds/*.xml        (posters, years, links, article bodies)
      │
      ▼
[3] fix_feeds.py ──────► feeds/*.xml        (year format, poster style, link fixes)
      │
      ▼
[4] generate_index.py ─► index.html, feeds.opml
      │
      ▼
[5] generate_reader.py ► reader.html, feeds/manifest.json
```

`start.sh all` and `scripts/start_reader.sh regen` run exactly this order, which
mirrors `.github/workflows/update.yml`. Stage 5 must follow stage 1: it describes
the feeds that stage 1 produced (§9.1).

**Each stage reads and rewrites the same XML files in place.** Stage 2 and 3 are
both idempotent by design (see §13).

**Stage 1 is not idempotent with respect to stage 2.** Generating rewrites the
feed from the site's own RSS, which throws away the previous run's article
bodies. Run a bare `./start.sh generate` and every blog feed silently reverts to
its bare RSS excerpt until stage 2 runs again. Anything that generates must
therefore also enrich — which is why `scripts/refresh_feed.py` exists:

| Command | Runs |
| --- | --- |
| `./start.sh one <site>…` | stages 1→2→3 for the named feeds only |
| `PYTHONPATH=. python3 scripts/enrich_feeds.py --site <site>` | stage 2 only |
| `PYTHONPATH=. python3 scripts/fix_feeds.py --site <site>` | stage 3 only |

All three accept a site `name` or a `feed_file` (with or without `.xml`),
resolved by `core.config.resolve_feed_files` — the same matching rule the
generator uses, so the input never differs between stages. An unknown name is a
**hard error**, not an empty run: a typo that silently swept every feed would be
indistinguishable from success.

`refresh_feed.py` finishes by printing the body-text length of every item it
touched. A blog/news item under ~800 characters is showing the site's own RSS
excerpt rather than the fetched article, so the number makes "the article is
truncated again" visible without opening the XML.

`index.html` / `feeds.opml` are deliberately **not** rebuilt by
`refresh_feed.py`: they are global derived artifacts covering every feed, and the
local reader reads `feeds/` directly. Use `./start.sh index` when the site list
itself changed.

A scheduled runner regenerates every feed in place over the copies already
committed to `main`: a feed whose source answered is overwritten, one whose
source failed transiently keeps its last published copy (readers see no gap),
and only a source the engine declares dead is removed. It then commits
`feeds/*.xml` and `feeds.opml` back to `main`, which is what
`raw.githubusercontent.com` (the URL baked into the OPML, index and reader)
serves without the Pages CDN in front. The commit is a single atomic update, so
there is no window where a feed is missing.

---

## 5. Stage 1 — Generation

### 5.1 Config model (`core/config.py`)

`SiteConfig` is a **frozen dataclass**; `Config` holds `sites: list[SiteConfig]`.

`load_config()` is strict:

- **Unknown keys raise** `ValueError`. A typo in `sites.yaml` fails loudly rather
  than being silently ignored.
- `feed_file` must be a bare `*.xml` filename (no directories) and must be unique
  across sites.
- `url` must start with `http://` or `https://`.
- `item_selector` / `title_selector` / `link_selector` must be non-empty **unless**
  `method: rss`.
- `category` and `kind` are **required** in `sites.yaml`: category must be a
  `core/profiles.py` profile key, `kind` ∈ {`movie`, `series`, `article`,
  `release`}; `folder` optionally overrides the profile's reader folder.
  `enhance_mode` ∈ {`None`, `streaming`,
  `article`, `none`}; `title_transform` ∈ {`None`, `title_case`}.
- `body` ∈ {`None`, `article`, `syndicated`, `excerpt`} says where an article
  feed's body comes from: fetch new/changed article pages, take the full text
  the source feed already syndicates (no fetch, ever), or keep the excerpt
  because article pages refuse this network. The legacy `excerpt_only: true`
  still loads as `body: excerpt`; setting both to different things is a config
  error. `SiteConfig.resolved_body` is the effective value.
- `language` must match `^[a-z]{2}(-[A-Z]{2})?$`.
- `method: httpx` is normalised to `http` on load.

`required_content_marker_groups` is parsed by `_parse_marker_groups()` into an
**OR-of-ANDs** structure: `[["a","b"], ["c"]]` means the page passes if it contains
(`a` AND `b`) **or** `c`. A flat `required_content_markers` list is treated as a
single AND group.

### 5.2 Orchestration (`core/engine.py`)

`GenerationEngine.run()`:

1. `_select_sites()` filters out `enabled: false` sites, then applies the optional
   `only_sites` filter (matches site `name` **or** `feed_file` stem, with or
   without `.xml`; returns unmatched requests for a warning log).
2. Raises `ValueError` if nothing is selected.
3. Creates one `Fetcher` for the whole run.
4. **Shuffles** the site list, then starts each in its own anyio task with
   `stagger_delay = idx * random.uniform(0.5, 1.5)` so requests don't burst.
5. Each site runs under an `anyio.Semaphore(MAX_CONCURRENT_SITES)` (= 6) and an
   `anyio.move_on_after(SITE_TIMEOUT_SECONDS)` (= 240 s) cancel scope.
6. `finally:` closes the fetcher even on failure.

Shuffling matters: it spreads load so the same sites aren't always hit first.

### 5.3 The extraction ladder (`_extract_items`)

Order of attempts — each step only runs if the previous raised:

1. **`method: rss`** → fetch the URL, `parse_rss_items()`. Tries `site.url` then
   each `fallback_urls`.
2. **HTML scrape** (`_extract_html_items`) — for every method in
   `_candidate_fetch_methods(site)` (the site's method first, then the remaining
   of `http → cloudscraper → playwright`), and for `require_markers` ∈ {True, False}
   when the site declares marker groups.
3. **Native RSS fallback** (`_candidate_rss_urls`) — `<listing>/feed/` for the
   listing URL and each fallback, then `<root>/feed/`. Many WordPress themes
   publish a per-archive feed that is populated when the root one is empty.
4. **WordPress REST fallback** (`_candidate_wordpress_urls`) —
   `<root>/wp-json/wp/v2/posts?per_page=<max_items>&_embed=1`. `_embed=1` is what
   makes `wp:featuredmedia` available for the featured image.

All errors are accumulated and joined into one `RuntimeError` so a failure report
names every strategy that was tried.

`pages > 1` fetches `/page/2/` … `/page/N/` **after** the first page succeeds and
appends items, building a deeper pool *before* filtering. Pagination failures are
non-fatal.

### 5.4 Fetch strategy chain (`scraper/fetcher.py`)

`Fetcher.fetch(url, method, validator, ...)` walks a strategy chain. The chain
order depends on the requested method:

| Requested | Chain |
|---|---|
| `http` / `httpx` | http → cloudscraper → playwright |
| `cloudscraper` | cloudscraper → http → playwright |
| `playwright` | playwright → http → cloudscraper |

If Playwright isn't importable it is stripped from the chain.
`allow_playwright=False` strips it too (article enrichment caps browser
fetches per feed), and `referer=` sends a Referer header / navigation
referer. `FetchResult.strategy` names the strategy that answered.

**SSR listings (`fetch: ssr`, Phase 3).** Seven listings measured complete
on a plain GET on 2026-12-19 -- fsonline x2 (30 items each),
filmehd/serialeonline x2 (40 each), hydrahd (24), all with posters --
declare `fetch: ssr` + `method: http` in `sites.yaml`. The resolved
profile (`profile.fetch_profile`/`fetch_method`) makes http the
preference; cloudscraper and Playwright remain in the chain, so a site
that starts challenging plain HTTP still generates, just slower. It is
a preference, never a hard switch, and `fetch: ssr` alongside
`method: playwright` is a config error. Whether http actually wins in
CI is read off the publish run + `feed-stats.json`/health, not assumed.

**The `validator` callback is what drives escalation.** If a strategy returns 200
but the content fails validation (Cloudflare interstitial, missing listing
markers), the validator raises and the *next* strategy runs. This is the main
reason bots get past soft blocks.

- `_fetch_http` — `httpx.AsyncClient`, tenacity retry ×3, random 0.5–2 s pre-delay.
- `_fetch_cloudscraper` — synchronous, run via `anyio.to_thread`.
- `_fetch_playwright` — headless Chromium with `--disable-blink-features=AutomationControlled`,
  an init script that masks `navigator.webdriver`, random desktop viewport, locale
  `en-US`. It polls up to 4× while `_looks_like_browser_challenge(content)`.
  Honours `playwright_wait_selector` and `playwright_scroll_to`.

**User agents are desktop-only by design.** `_build_user_agents()` filters out any
UA containing `Android|iPhone|iPad|iPod|Mobile|Windows Phone|MQQBrowser|CriOS|FxiOS`.
Mobile UAs trigger device-based redirects (e.g. Cinemagia → `m.cinemagia.ro`) that
serve a different DOM and yield zero parseable items.

`anyio.CapacityLimiter(2)` caps concurrent Playwright sessions (two Chromiums ≈
600 MB; GitHub runners have 2 vCPU / 7 GB). It's passed with `cancellable=True`
so a site's 240 s timeout frees the slot immediately even though the worker thread
keeps running.

Proxy: `RSS_GENERATOR_PROXY_URL` env var, if set.

### 5.5 Response validation (`_validate_fetch_result`)

Checked on **every** fetch (including detail pages, with
`require_listing_markers=False`):

1. `blocked_final_hosts` / `allowed_final_hosts` — host allow/deny after redirects.
2. **Listing markers** (when required and configured) — at least one marker *group*
   must match in full.
3. **Blocked content markers** — a global list (`GENERIC_BLOCKED_CONTENT_MARKERS`:
   "just a moment...", "cf-challenge", "error code: 522", …) plus per-site
   `blocked_content_markers`. Checked *always*, even when markers are relaxed.

Marker relaxation only relaxes requirement (2), and logs
`site.listing_relaxed_markers` when it succeeds that way.

### 5.6 Parsing (`scraper/parser.py`)

- **XPath 2.0** via `elementpath`, falling back to lxml XPath 1.0. lxml's
  `HtmlElement` subtypes can't be traversed by elementpath, so HTML nodes are
  re-parsed as plain XML first.
- **Selector alternatives**: any selector may be `"a || b || c"`. The first
  candidate that returns nodes wins — a cheap way to encode site fallbacks.
- Titles accept `title_transform: title_case` for ALL-CAPS sites.
- `allow_empty_title: true` keeps items with no title (used by some listings).
- Dates: `datetime.fromisoformat` → a list of `strftime` formats → `dateutil` with
  `fuzzy=False` → `None`.
- `parse_rss_items` prefers `content:encoded` over `description`, falls back to
  `guid` for the link, and dispatches Atom (`<feed>`/`<entry>`) separately.
  Reddit's `submitted by … [link] [comments]` boilerplate is stripped.
- `parse_wordpress_posts` builds a description from the featured image
  (`_embedded["wp:featuredmedia"][0].source_url`) plus excerpt or content.
- **Specialised JSON parsers** (`json_parser:` in `sites.yaml`) bypass the
  generic TMDB JSON path. `ical` reads an iCal document fetched over http
  (TVmaze *My Shows*). `tvmaze_schedule` reads TVmaze `/schedule` or
  `/schedule/web` JSON — a root-level array with show data under `item.show` or
  `item._embedded.show` — and builds `"Show SxxExx"` titles. No configured site
  uses `tvmaze_schedule` right now; it is kept as an available parser for future
  TVmaze schedule feeds.

### 5.7 Per-item processing (`_process_site`)

Strictly ordered:

1. extract items
2. `_drop_future_items` — only when `exclude_future_items: true` (below)
3. `_deduplicate_items` — **within-run**, by link
4. truncate to `max_items`
5. `_enrich_items` — only if `detail_title_selector` or
   `detail_description_selector` is set; fetches each detail page with a random
   1–4 s delay between fetches
6. `_filter_items` — quality filters (below)
7. drop items missing title or link; error if nothing is left
8. `generate_rss(...)` — the feed contains all items from this run

`_filter_items` drops: titles containing "coming soon", titles **or links**
matching any `title_filter_patterns` regex, and items whose `category_selector`
values intersect `blocked_categories`. This runs *before* enrichment so junk never
reaches TMDb.

A site with `exclude_future_items: true` (currently only the TVmaze followed-shows
iCal) is filtered by `_drop_future_items()` immediately after extraction, before
dedup and `max_items`: an item whose date is after today in UTC is dropped rather
than published. It has to run before truncation because the iCal lists upcoming
episodes newest-first — otherwise tomorrow's airing takes one of the 50 slots and
an already-aired episode is pushed out. Undated items have no evidence of being
future and are kept.

### 5.8 Module profiles (`core/profiles.py`)

One registry decides what a feed runs. A `category` names exactly one
`CategoryProfile` (enrich mode, content modules, reader folder, index
section, poster pinning/width, play/torrent links, first-seen pubDate);
`SiteConfig.profile` resolves it **once** with per-site overrides
(`enhance_mode`, `content_modules`, `postprocess`, `player_servers`,
`folder`, `body`, `fetch`) winning over the category profile, capability
defaults (`body: syndicated`/`excerpt`, `kind`, the SSR fetch profile)
next, global defaults
last. The three axes are separate: `folder` (reader/index grouping,
defaults from the category), `kind` (`movie`/`series`/`article`/
`release`, required and validated), and `category` (display-only
profile selector). An unknown category is a **config error** at load,
never silent streaming — the old seven hardcoded category sets
disagreed (`series` unpinned/unsectioned, `cinema` branches with zero
sites, onboarding's `updates` silently streaming), and
`tests/test_profiles.py` pins every site's resolved profile against
the pre-registry snapshot. The record-only dedup store was deleted in
the same phase: its result was always discarded.

### 5.9 Feed writing (`core/feed.py`)

`generate_rss()` uses `feedgen`, then `_decorate_rss_file()` re-opens the XML with
`ElementTree` to upsert `<link>`, `<pubDate>`, `<ttl>` (60), `sy:updatePeriod`
(`hourly`), `sy:updateFrequency` (1), and a WebSub `<atom:link rel="hub">` pointing
at `pubsubhubbub.appspot.com`.

Item links are resolved against `site_url` via `urljoin`.

**Poster sizing is centralised here.** `_normalize_description_html()` rewrites
`image.tmdb.org/t/p/{wNNN|original}` to a size chosen by `_tmdb_size_for()`, sets
an explicit `width` attribute, and replaces the `style`. The width is the
profile's `poster_width` (300 for every current category), passed in
explicitly; `poster_style_for()` is the single style source, shared with
`scripts/fix_feeds.py`.

`RSS_FEED_PUBLIC_BASE` env var makes the `<link rel="self">` absolute in CI.

**A failure is retried once, then classified — not deleted blindly.** `run()`
makes a pass over every site, then a second pass over whatever failed, then
decides each survivor's fate:

1. `_run_pass()` returns `site name -> reason`; `_process_site()` returns the
   reason instead of acting on it, so a failure is not yet final.
2. If anything failed, `run()` sleeps `RETRY_PASS_DELAY_SECONDS` (45 s) and
   re-runs only those sites. The first pass runs up to `MAX_CONCURRENT_SITES`
   sites behind one proxy, so a site can lose a rate-limit race it would win
   alone.
3. A site that failed again is dropped with `_drop_failed_feed()`: the feed file
   is deleted (plus any `.atom.xml` sidecar) and a single `site.error` is logged.
   **Unless the failure reads as transient** — `_source_is_gone()` is false for a
   timeout, a 5xx, a bot wall, an unparseable answer — in which case the last
   published feed is kept and `engine.transient_failure … keeping_previous` is
   logged: a feed a few hours stale is worth far more than no feed, and deleting
   on one bad run is how healthy sources disappear (invariant 24). The exception
   to the exception is a kept feed that is itself past
   `STALE_FEED_MAX_AGE_DAYS`: there is nothing left worth preserving, so it is
   dropped as `site.feed_stale`.

**Stale feeds are removed too.** A source can answer perfectly and still be
worth deleting: if the newest item is older than `STALE_FEED_MAX_AGE_DAYS` (90),
the site has gone quiet and a feed of last month's news is worse than no feed.
`_staleness_days()` returns `None` when *no* item carries a `pubDate`, and that
case is deliberately **not** stale — the streaming listings write no
date at all, and their only date signal is a release year in the title
(`Star Wars: The Force Awakens (2015)` showing this week). Treating "no date" as
"infinitely old" would delete every one of them. A stale site is not
retried either: it will be just as quiet 45 s later.

Outcomes are `SiteResult`s with a `kind`, but which event a failure logs —
and whether it reaches the report — depends on the classification above:

| outcome | event | in `failed_feeds.txt` |
|---|---|---|
| source is gone, dropped | `site.error` | yes |
| transient, feed kept | `engine.transient_failure` (warning) | no |
| quiet, or kept feed too old, dropped | `site.feed_stale` | no — the source answered, it just has nothing new |

The `site.error` event's reason **must** stay in a field named `error`: the CI
step that builds `logs/failed_feeds.txt` reads `payload["error"]`. Renaming it
silently rewrites the whole report as `<site>: None` while the build stays
green. The two events that are deliberately absent from the report carry the
reason elsewhere — `site.feed_stale` uses `reason`, `engine.transient_failure`
uses `detail`.

There is no placeholder feed and no restore path. A transient failure keeps the
copy already committed to `feeds/`, but nothing is written to stand in for a
source that is gone, and no feed is ever restored from a previous artifact.
`generate_index.py` skips feeds with no file, so a removed site drops out of
`feeds.opml`, and is listed in no table on the index -- a removed feed is
   absent from the site, not shown as a dead row. The Feed Health dashboard
   still counts it under "Unavailable", so the information is kept without
   presenting it as something to subscribe to.
`logs/failed_feeds.txt` in CI is built from `site.error` events, so an
intermediate attempt logs `site.attempt_failed` (warning) and never pollutes the
report.

Only **one** retry pass: several sites are hard-down (orange.ro serves HTTP 500
on its venue pages, uflix.cc and uflix.to return 522), and retrying those costs a
full `SITE_TIMEOUT_SECONDS` each for nothing.

`FAILURE_TITLE_SUFFIX` is still recognised by `generate_index.py`, but only to
count such a feed as unhealthy. It is now filtered out of the tables along with
missing and invalid files, so a stale placeholder is neither shown as healthy nor
listed at all. Nothing generates one now.

---

### 5.10 Mirror failover (`backup_site`)

Two catalogs are published by two hosts each (feed-items audit
2026-12-19 #6): filmehd.cc ≡ serialeonline.live and fsonline.app ≡
seriale-online.net, movies and episodes. Each pair is **one feed**
(`filmehd-movies`, `filmehd-episodes`, `fsonline-movies`,
`fsonline-episodes`): the primary entry carries
`backup_site: <name>`, the backup entry stays in config
`enabled: false` (invariant 7 removes its old feed file via the
orphan sweep) and is fetched only when the primary degrades.
`load_config` enforces the pairing: backup exists, is disabled, has
no backup of its own, is claimed by one primary, and matches
kind/category.

Degraded means: extraction failed, zero usable items, below
`min_items`, newest dated item past the stale threshold, or **frozen**
— every item identity already in the published feed and its newest
item 7+ days old (`FAILOVER_FROZEN_DAYS`; streaming listings are
dateless, so frozen is otherwise invisible). A frozen primary's
backup is adopted only if it has newer items; a backup failure there
keeps the primary. Any other degradation serves the backup's items
under the primary's title/feed file/profile, with item links (and the
channel link) pointing at the backup. Both failing returns the
combined failure, so keep-last-good / source-gone classification and
the retry pass work unchanged; both stale drops the feed as stale.

Item GUIDs on mirror feeds are **identity GUIDs**
(`core/item_identity.py`): normalised title+year for movies (title
year first, slug year fallback), series+season/episode for episodes,
namespaced by the primary site name — never the source URL, so a
failover does not reappear unread in Inoreader. Renaming a primary
site or feed file reshuffles GUIDs/marks once (reader `FEED_ALIASES`
carries the file rename; the 2026-12-20 collapse reshuffled the four
catalogs once and subscriptions move via the OPML).

Generation stamps `<rssgen:source site role primary backup/>` on the
channel; `feed-stats.json` publishes `source_site`/`source_role`/
`failover` per feed (`"n/a"`/`false` elsewhere) and a summary-only
`failover` alert, which the health summary lists under "Mirror
failovers" without opening the issue — both sources failing is what
opens it, via `failed_feeds.txt`.

## 6. Stage 2 — Enrichment

`scripts/enrich_feeds.py` is the orchestrator. It loads `sites.yaml`, resolves
each site's profile once, then walks `sorted(FEEDS_DIR.glob("*.xml"))`
dispatching each feed to its profile's mode.

### 6.1 Mode routing

The mode is `site.profile.enrich_mode`: a per-site `enhance_mode` override
wins; otherwise the category profile (core/profiles.py) decides.

| Mode | Categories |
|---|---|
| `streaming` | `movies`, `episodes`, `series`, `torrents`, `releases` |
| `article` | `blogs`, `news`, `cyber`, `tech`, `education`, `economy`, `local` |
| `none` | (only via explicit `enhance_mode: none`) |

**An unknown category is a config error**, raised at load — it used to fall
back to `streaming`, which is how onboarding's default `updates` category
silently got TMDb enrichment. A new category needs a profile row first.

### 6.2 `TMDB_API_KEY` handling

If unset, `streaming` mode is skipped entirely (`changed=False`) and a warning is
printed — falling through would burn one failing API call per item. `article` mode
doesn't need TMDb and **still runs**.

A site that fetches TMDb itself (a `json_item_path` feed) must not put the key
in its `url`/`fallback_urls` at all -- that text is what gitleaks flags, and when
it sits on `site.url` it is what the OPML/index write as the Source link. Set
`api_key_env: TMDB_API_KEY` instead: the engine injects the key into the *fetch*
request only, so every config URL and every committed output stays keyless.
The structured log also masks `api_key=` values before the log leaves the runner.

Two optional keys widen the lookups. `TMDB_API_KEY2` is rotated to when the
primary returns HTTP 429 (`_get_api_keys()` / `_api_get()`), which matters most
for the one-time `/find`→`/title` upgrade pass over every feed — a burst that
trips the primary's rate limit. `OMDB_API_KEY` powers the OMDb fallback
(`_omdb_search()`), the first *keyed* layer of `_fallback_lookup()` when TMDb's
own `/search` has no record of a title. A 429 or a transport error is never
cached as a miss — only a 200-with-empty response is a definitive negative — so
a transient outage cannot freeze a film's `/find` link for the miss TTL.

### 6.3 Series-ness comes from `kind`, not `category`

```python
kind = feed_kinds.get(path.name)
process_streaming_feed(path, is_series_feed=None if kind is None else kind == "series")
```

- `kind: series` → always treat as TV.
- `kind: movie` → always treat as movie.
- undeclared (`None`) → let `process_feed` fall back to its per-item heuristic:
  an `SxxEyy` / `NxM` marker in the title, or a `/tv/`-or-`/series/` item URL
  (`TV_DETAIL_URL_RE`). The URL signal exists for a legacy feed with no
  `sites.yaml` entry whose episodes carry bare names (`bingebang`'s "Dark
  Matter"), where the marker alone would search it as a movie and never resolve.

This matters because **`showrss` is `category: torrents` but `kind: series`**. A
category-based check would have broken its EpGuides links.

### 6.4 Streaming mode (`enrichers/streaming_enricher.py`)

Per item, in order:

1. **EpGuides link** — resolved *before* the TMDb lookup so series TMDb has no
   poster for still get linked. For a TV item, `_epguides_series_title()` takes
   everything before the `SxxEyy` marker, then `_find_epguides_slug()` looks it up
   in the merged title→slug map (tolerating a leading "The"). The map is
   `allshows.txt` plus the recent-adds feed, because `allshows.txt` can be weeks
   behind a page EpGuides has already published; `allshows.txt` titles carrying a
   qualifier ("The Diplomat (US)") are *also* indexed under their bare form, and
   a bare key several versions share goes to the one on air, else the newest.
   Misses are recorded in `epguides_misses` for a second pass, and so is an item
   whose only link is the dead `epguides.com/search/?q=` one. `_attach_epguides_link()`
   is the *only* writer of an EpGuides anchor: a page guessed from the title
   (`epguides.com/The+Show/`) is never emitted, because real slugs are space-free
   CamelCase and the guess 404s. An unknown slug still gets a working link — the
   Google CSE search that `resolve_epguides_misses()` writes on the second pass.
2. **Already-enriched short-circuit** — if the description contains both
   `image.tmdb.org` and an IMDb link (the `/find?` search form *or* a direct
   `/title/tt…/`), skip the TMDb round-trip. Three exceptions keep it from
   skipping forever: an item still missing its ▶ Play link, an item whose only
   IMDb link is a `/find?` search link (upgraded in place to `/title/tt…/`), and
   an item whose ▶ Play link is spelled the old way (see step 7), and an item
   with no synopsis yet (step 8). Each is false
   on the run after the one that fixes it — except the first, for an item whose
   id never resolves: nothing can fix it, so it stays in the set and is re-asked
   every run. That costs a cached lookup per candidate title, because a TMDb
   *miss* is itself cached (`core.tmdb.MISS_TTL_SECONDS`) and only reaches the
   network again once it expires, and it writes nothing, so the published feed
   never moves (`tests/test_player_page_link.py::TestUnresolvableItem`). The
   trade is deliberate: the alternative is a feed whose Play links stop at
   whatever the first run happened to resolve. The third exception used to be a
   guard on the per-server `CineSrc`/`VidSrc` labels, which no writer produces
   any more and which therefore kept every torrent item cycling through TMDb
   hourly, forever.
3. **TMDb resolution** — `_lookup_link()` tries a TMDb id parsed from the item link
   (`/movie/…/123`, `/tv/…/456`), then an IMDb id (`tt\d{7,8}`) via
   `/find`. A lookup that comes back *empty* — a 404, or a site that encodes its
   own ids in `/movie/5…` URLs (hydrahd) — is a miss, not an answer, and falls
   through to the title search. Failing both, it searches the title candidates
   in order (parse-torrent-title first, then the hand-written cleaner).
4. **Title validation** — `_title_matches()` rejects the result if the TMDb title
   doesn't plausibly match the feed title (prevents wrong-id posters). It
   squishes punctuation *and* whitespace so a slug title ("the-fix") validates
   against the spaced one ("The Fix"), and it folds the two spellings a feed and
   TMDb use for the same word — "&"/"and" ("Minions & Monsters" vs
   "Minions.And.Monsters") and digit/word ("The Fantastic 4" vs
   ".Fantastic.Four.") — so a real release never fails on a spelling difference.
5. **IMDb id fill** — a search hit carries no `imdb_id`, so the details lookup
   fills it (`/movie/{id}` puts it in the payload; a series needs
   `/tv/{id}/external_ids`). When TMDb's own record has none — old entries ship
   an empty string, brand-new ones nothing — `_fallback_lookup()` resolves it
   through IMDb's suggestion endpoint, then OMDb (`?t=`/`?s=`, then the `?i=`
   by-id form for a canonical title re-search and a last-resort OMDb poster),
   then Google (`_google_tmdb_id()`), and the id is accepted only if the
   resolved title still matches the item. A wrong id is worse than none.
6. **Year append** — `f"{title} ({year})"` if the title has no year yet. The
   check reads the title *after* the canonical replacement in step 5, so a
   source that already shipped `Josephine (2026)` keeps its year when TMDb's
   bare name is written over it. The final title is compared with the original
   before `changed` is set, so this round trip does not rewrite the feed again
   on the next run (CinemaCity had bare titles before this was fixed).
7. **Poster + links** — replaces the first `<img>` in both `<description>` and
   `<content:encoded>`, then inserts the generated links right after it in the
   order ▶ **Play**, **Trailer**, **IMDb**. The TMDb link is not part of that
   block: it is placed directly below the **last** IMDb anchor in the
   description — the generated one or a site's own — and a Trailer anchor
   written below IMDb is moved above it, so every feed reads
   `▶ Play, Trailer, IMDb, TMDb, EpGuides` whatever order the site ships its
   links in (`_canonical_link_order()`, run at the top of the item loop, ahead
   of the already-enriched skip and of any lookup).
   When an `imdb_id` is known the IMDb link is the direct
   `https://www.imdb.com/title/tt…/`; otherwise the `/find?` search form. Any
   existing `/find?` href is rewritten in place to the title form (the one-time
   upgrade). Creates a `<description>` when absent (native RSS/Atom feeds like
   Reddit). When a resolved `imdb_id`'s TMDb record carries no poster at all,
   OMDb's `?i=` record fills the poster (`_omdb_by_id`), re-checked against the
   item title so a renamed film ("The Fix" → "Hotel Tehran") never inherits the
   other title's poster. Feeds carry **one** player anchor: the ▶ **Play** link
   from `build_player_page_link()`, guarded by its own `▶ Play</b>` presence
   check and written on both the poster-links path and the torrent
   `player_links` path, so the second never duplicates the first. Its href into
   the site's own `player/` page is built in stable order
   `tmdb, imdb, type, season, episode, epguides, title`. Season and episode come
   from `season_episode()` on the item's *raw* title (the marker survives on
   `title_el.text` after the episode re-attach, never on the clean series name),
   `epguides` is the resolved slug, and the year is **folded into `title`** as
   `Best Medicine (2026)` rather than sent as a `year=` parameter the player would
   ignore. The player page renders the embed servers itself (its registry is
   generated from `scripts/enrichers/player_servers.py` by
   `scripts/generate_player.py`), so per-server anchors are no longer written
   into items; an explicit per-feed `player_servers` list rides in the href as
   `servers=a,b,c` and the page offers exactly those, while `[]` disables Play;
   `build_player_link()` and its `CineSrc</b>` / `VidSrc</b>` guards remain for
   the `scripts/e2e_player_servers.py` health check. They are deliberately *not*
   an exception at step 2 any more: while they were, an already-enriched torrent
   item failed the guard on every run — the labels go unwritten now — and so
   cycled through TMDb hourly forever. An href still carrying `year=`, or
   missing season/episode for a marked episode, is rewritten in place by
   `_upgrade_player_anchor()`, which feeds the existing link's decoded values
   back through the writer's own `build_player_page_url()` — another converging
   one-time upgrade. Both paths share that one builder, so they cannot disagree,
   and because the builder re-quotes everything, decoding a published href
   cannot turn a percent-encoded `<` or `"` back into live markup in a
   description.
8. **Synopsis** — TMDb's `overview` is published as
   `<p class="feed-synopsis">…</p>` between the poster and the link block. For
   an episode item this is the *series* overview: the enricher already resolves
   the series, so no per-episode API call is spent. The overview is escaped
   before it is interpolated into generated HTML. The `synopsis` content module
   is on by default for every streaming feed (movies, episodes, series,
   torrents, releases) and a site can opt out with `content_modules:` in
   `config/sites.yaml`. Two guards keep it a no-op on re-runs: the generated
   paragraph's class, and existing body prose — a source like CinemaCity that
   already ships its plot is not given a second copy.

Title cleanup is led by `parse-torrent-title` (PTN), the MIT-licensed release-name
parser. Its rule engine reads the whole name in one pass and, unlike a blanket
year strip, keeps a year the title itself carries — so "Blade Runner 2049 2021
1080p", "2001: A Space Odyssey 1968" and scene-source tags like "NOW WEB-DL" all
resolve correctly. The hand-written `_clean_search_title()` /
`_series_search_title()` passes remain as a fallback for the site-specific
shapes (pontv headings, uindex's "(year)" form) and for the rare name PTN
reduces to a bare year. `_search_title_candidates()` orders the two so the
queries reach TMDb most-likely-first.

Its failure mode is silent, so two rules govern it. **Every noise token must be
bounded on both sides.** The alternation group opens with `\b`; a missing closing
`\b` makes every alternative match as a *prefix* of a longer word, so `blu` ate
"Blue", `web` ate "Webb", `dd` ate "Daddy" and `it` ate "It" — each one feeding
TMDb a wrong query and attaching the wrong film's poster. For the same reason a
token that doubles as a title word (`it`, `internal`, `complete`, `english`) is
not in the list; a release sense of those is stripped by the digit-gated pass
below instead, since a release name carries a year/resolution and a plain title
does not. **Anything only strippable in a release context is decided from the raw
title**, while its digits are still present, not after the noise pass has removed
them. Trailing residue stops at a lowercase `h`/`x`: a capital `X` is the last
word of "American History X", and a trailing digit is a sequel number ("Awarapan 2").

**A title that is a year is not noise.** "1917.2019.1080p.BluRay.x264" has its
only non-noise token removed by the bare-year pass, and an empty query matches
nothing — losing the poster for a film TMDb does have. `_clean_search_title()`
retries with the year kept and, when every surviving token is then a year, takes
the first: scene naming puts the title before the release year, so the query is
"1917", not the pair "1917 2019". The retry is a last resort and only runs when
the first pass came back empty.

`_series_search_title()` handles TV: a scene name hangs the episode title *and*
the quality flags off the SxxEyy/NxM marker ("Saturday Night Live S52E01 Jalen
Brunson 1080p WEB h264-GRACE"), so stripping noise across the whole string leaves
a residue TMDb does not index. Cut at the marker first, then strip the series name.

`is_request_post()` skips TMDb for the conversational half of a release
subreddit ("has anyone seen this?", "The odyssey bluray or webrip date?"). It
requires a request verb *and* a sentence mark or opener, and scene-form
punctuation vetoes the result — a request can mention a resolution ("1080p
would be fine!"), so release structure cannot be the test. The timing questions
("date", "when …") are the sole one-word verbs and still need the mark/opener,
so a title that merely contains "date" is kept. Erring toward keeping the item
is deliberate: a missed poster costs one image, and the lookup it skips was
about to fail anyway.

`resolve_epguides_misses()` is the **second pass**: re-downloads `allshows.txt`
once, then retries every unresolved item. If the series still isn't in the list it
attaches an EpGuides **site-search** link (a Google CSE URL) so every TV item ends
up linked. An item arriving with the dead `epguides.com/search/?q=` link is
*replaced* rather than skipped -- by its real page when the series resolves (in
the first pass if it is already in the map, here after the refresh), by the
working CSE link when it does not. That is what repairs the feeds published while
the dead fallback was in use. Items are re-keyed by `guid`/`link` because the
tree was re-parsed. The link it attaches goes in directly below IMDb, which is
where the TMDb anchor already sits on an enriched item, so the pass re-runs
`_normalize_item_link_order()` before writing the file — see §13 invariant 1.

### 6.5 TMDb client (`core/tmdb.py`)

`MovieInfo` carries `poster_url`, `year`, `title`, `release_date`, `tmdb_id`,
`media_type`, `imdb_id` and `overview` (TMDb's plot summary, used by the
`synopsis` module). `CACHE_SCHEMA` is bumped whenever a field is added, so an
old on-disk entry without it is fetched again once instead of freezing a feed
without the new data.

Three cache tiers:
1. `id_cache` / `search_cache` — in-memory, per process.
2. `data/tmdb_cache.json` — write-through, flushed via `atexit` + atomic
   `os.replace`. **Hits live 30 days, misses only 5 days** so titles added to TMDb
   later get another chance.
3. `TMDB_CACHE_DISABLE=1` bypasses all of it (used by tests).

Search cache keys fold the title to `[a-z0-9]` only. `_rate_limit()` enforces
`MIN_GAP_SECONDS = 0.25` (TMDb allows 4 req/s). Every failure returns an empty
`MovieInfo()` rather than raising.

`_pick_search_result()` skips results with no `poster_path` and takes the first
one that has artwork, falling back to `results[0]`. TMDb routinely ranks a thin
partial match above a fuller one, so taking the head of the list discarded the
poster for titles that had in fact matched.

### 6.6 Article mode (`enrichers/article_enricher.py`)

Per item: fetch the page → `extract_main_content()` → `remove_ads_and_boilerplate()`
→ `truncate_content()` → `remove_placeholder_svgs()` → optionally prepend the
featured image → replace (or prepend to) the description, mirroring into
`<content:encoded>`.

There is deliberately **no "Read more at source" trailer**. The full body is
already inline, so the link is misleading, and every RSS reader already links
the item title to `<link>`. It used to be appended to every article feed.

There is also **no source link in the reader panel** (`openPanel()` in
`local_reader.py`): the panel is for reading, not for navigating away, so the
article body is the end of the line.

The featured image is prepended to the body, but **only if the body does not
already show the same photo**. WordPress derives thumbnails as `-{w}x{h}` before
the extension, so a featured image is often a smaller copy of a photo the
article contains — without the check, hoinaru rendered its lead photo twice.
`body_contains_image()` compares URLs with the size suffix stripped.

`ArticleEnrichConfig.aggressive_mode` **defaults to `True`**, so the aggressive
selector set applies to every article feed. See the invariant below.

Descriptions are capped at `MAX_DESCRIPTION_LENGTH = 50_000`.

An extraction whose visible text is under `MIN_BODY_TEXT = 200` is treated as a
fetch failure: the item keeps the feed's own description and counts as `skipped`.
See invariant 14, "An extraction with no visible text must not be written" —
named rather than numbered because the list has two entries numbered 14.

**Only new/changed articles are fetched (body cache, 2026-12-19).** Generation
carries the previous published enriched body forward by GUID/link when the
source item's fingerprint (title + date + excerpt text) is unchanged and the
body is within a 7-day TTL, stamping the item `rssgen:body state="reused"` so
enrichment skips the fetch (it flips the stamp back to `cached`). A changed or
expired body is carried as `state="refresh"`: enrichment refetches, and a failed
refresh keeps the carried body rather than downgrading to the excerpt, with the
retry a day out. No usable cached body is `state="fetch"`, published as-is when
the fetch fails so the next run retries instead of mistaking the excerpt for a
cached article. The stamp lives in the item because the committed feed file is
the only state that survives between CI runs. A standalone enrich run sees
`cached`, not `reused`, and refetches — that is how a selector fix is applied on
demand. Before this, every article item was refetched every hour (~449 fetches
per run); now it is new/changed/expired items only.

**`body: syndicated` feeds fetch nothing.** Fourteen source feeds already carry
full text (measured 2026-12-19; `core/feed_quality.detect_syndicated` is the
mechanical rule — median `content:encoded` ≥1500 visible chars and ≥3× the
description — and onboarding prints it as a suggestion, never auto-applies it).
Their bodies still go through removals + sanitiser in enrichment. Unlike
`body: excerpt`, syndicated is not bypassed by `RSS_GENERATOR_PROXY_URL`: there
is nothing to gain from the fetch at any address. The source byline
(`dc:creator`/`author`) is parsed and published for every feed now, and
generation carries the previous byline forward when the source is silent, so
switching a feed to syndicated does not regress its authors.

**Article fetches use generate's chain (Phase 3).** Enrichment shares one
`ArticleFetcher` for the run -- `scraper.fetcher.Fetcher` with browser
headers, pacing/jitter, tenacity retry, one session, a Referer from the
site's own origin, and cloudscraper -> Playwright fallback capped at 3
browser fetches per feed (`ArticleEnrichConfig.playwright_budget`).
Before this it was a bare httpx client, and razvanbb/hoinaru/computerblog
fetched 200 in CI while enriching 0 items: the page a `python-httpx`
client gets from a datacenter address is not the article. A challenge
200 is rejected by the chain validator so the next strategy runs; if
every strategy is challenged the item keeps its excerpt. Nothing solves
a CAPTCHA or crosses a paywall. Body-cache stamps are respected exactly
as before -- only new/changed/expired items fetch at all.

**`body_source: wp-rest` reads the publisher's WordPress API first.**
razvanbb, hoinaru, computerblog and schneier declare it: the slug lookup
(`/wp-json/wp/v2/posts?slug=...&_embed=wp:featuredmedia`) returns
`content.rendered` -- the post without theme chrome, comments or
related blocks -- with the featured image embedded. The returned
`link` must match the item (www-insensitive) and protected/empty
content is refused; any failure falls back to the article page +
`detail_article_selector`, and removals/sanitiser/cap apply identically.
computerblog also gained `detail_article_selector: .post-content` (it
had none, so the ladder took the whole page). gabriel-ursan's selector
was already correct -- its short median is the post minus a 704-char
promo -- and its lazy YouTube placeholder (`data-incorporare`) now
unwraps to the real iframe, which the sanitiser sandboxes.

**Per-feed quality stats** land in the committed `feeds/feed-stats.json`
(items, body median, image/author %, newest age, published
`window_hours`, fetch attempts/success/reused/syndicated-skipped, plus
provenance: `fetch_playwright`, WP REST attempts/success/miss-reasons,
TMDb calls/cache-hits/429/errors and per-feed `tmdb_miss`), written by
the enrich step with regression alerts vs the previous run embedded.
Counters a feed's enrich mode does not produce publish as the explicit
string `"n/a"`, never `null`; entries for feed files that no longer
exist are pruned (no zombies). Each run also appends one compact line
to the tracked `feeds/feed-stats-history.jsonl` (90-day retention) so
trends survive the one-run baseline. The files are tracked, so the
publish workflow's existing `git add -u feeds` commits each rewrite
with no workflow change. The health summary renders the alerts;
body-collapse, author/image drops and `stale-critical` (newest item
>30d) open the health issue, plain staleness and `omission-risk`
(at cap, <24h window) stay summary-only. Stale thresholds are per mode:
7d streaming, 14d article, 30d critical for both. The summary step
also sends the dead-man's-switch heartbeat when `RSS_HEARTBEAT_URL` is
set (see `docs/operations.md`).

### 6.7 Ad removal (`enrichers/ad_remover.py`)

- `DEFAULT_AD_SELECTORS` (96 entries) — always applied.
- `AGGRESSIVE_AD_SELECTORS` — applied only when `aggressive=True`; sidebars, share
  bars, related-post blocks, comment forms, cookie banners, a11y helpers.
- `remove_ads_and_boilerplate(html, extra_selectors, aggressive)` composes
  `(_get_stronger_ad_selectors() if aggressive else DEFAULT_AD_SELECTORS) + extra_selectors`.
  Every selector is tried inside a `try/except` so one bad CSS selector can't abort
  the run.

`extract_main_content()` tries 16 CSS selectors in order (`article`,
`.entry-content`, `[itemprop='articleBody']`, …), strips `DEFAULT_AD_SELECTORS`
from the winner, and truncates at footer boundaries. Falls back to cleaning the
whole page.

`extract_featured_image()` prefers `og:image`, then `twitter:image`, then
`img.featured`, then the first ≥100px image inside the article.

**Per-site removals live in `config/sites.yaml`, not in the global sets.** A site's
`ad_selectors` arrives as `extra_selectors`. This is the only correct place for a
theme-specific block: the global sets are shared by every article feed, so a
selector that is an ad on one site may be content on another.

> #### Case: gabriel-ursan wraps its promos inside `<article>`
>
> That theme's `<article>` element contains four promotional `<aside>` siblings of
> the real body — `promo-articol` (a Kraken/XTB referral ad labelled
> *Publicitate*), `abonare-articol` (newsletter), `card-autor` (author bio) and
> `promo` (`id="promo-curs"`). `extract_main_content()` matches `article`, so all
> four ride along and land in the feed.
>
> The fix is four **class** selectors in that site's `ad_selectors`:
> `aside.promo-articol`, `aside.abonare-articol`, `aside.card-autor`, `aside.promo`.
> They are class-scoped rather than a bare `aside` on purpose: a bare tag selector
> would delete article content the moment the theme changes, and that is the same
> failure mode as the aggressive-set invariant below. Note that declaring
> `ad_selectors` in `sites.yaml` **replaces** the 8-entry fallback in
> `core/config.py`, so the site list has to keep those too — pinned by
> `test_site_selectors_keep_the_config_defaults`.
>
> `tests/test_ad_remover.py::TestGabrielUrsanPromos` reproduces the theme shape and
> asserts the promos go and the body stays.

> #### Case: hoinaru needs a detail selector, not more ad selectors
>
> hoinaru.ro is a WordPress/WPBakery theme whose page is dominated by a `<style>`
> block. `extract_main_content()` matches none of its default selectors, so it
> falls back to cleaning the **whole page** — and the result lands just over
> `MAX_DESCRIPTION_LENGTH`. The `len(cleaned) <= MAX_DESCRIPTION_LENGTH` check then
> rejected every item, so the feed shipped 10/10 excerpts.
>
> The fix is `detail_article_selector: div.w-post-elm.post_content`, plus
> `div.crp_related` in `ad_selectors` for the related-posts block that sits inside
> the content div. `tests/test_ad_remover.py::TestHoinaruExtraction` reproduces the
> theme shape.

> #### Case: manafu's `.content` wrapper repeats the title
>
> manafu.ro's `.content` element wraps an `<h2>` title, a byline/date/comment
> list, share buttons and a tags footer around the real body. Extraction
> matched `.content`, so the reader showed the headline twice and every article
> carried "Articole similare", "Comenează" and "Tags:". The fix is
> `detail_article_selector: .entry`, plus `div.crp_related` for the related-posts
> block inside it. `tests/test_ad_remover.py::TestManafuExtraction` reproduces
> the theme shape.

> #### Case: a wrapper class the ladder matches *outranks* the article
>
> Three more themes, one failure each, all fixed with `detail_article_selector`
> and reproduced in `tests/test_ad_remover.py`:
>
> | site | what the ladder picked | why it won |
> |---|---|---|
> | `the-register-security` | `<body class="… article …">` — the whole page | `.article` matches **three** elements on the page (`<body>`, `section#mainArticleSection`, `section#main`); `<body>` wins on **yield** because the whole page holds more text than the 3 KB body text. All 30 items shipped the masthead, two search boxes, four "TOP STORIES" rails and the site footer: 1.29 MB of chrome, cut to 160 KB by the fix. |
> | `b365` | `div.article` — a **related-post card** | The Twenty Twenty-One based theme names the card `.article`, and on a page where the prose is `div.single__content` the card was the only candidate. Every item published a 335-character teaser about a *different* story; the real articles run 2,000–7,000 characters. |
> | `thehackernews` | `div.post-body` | Blogger wraps the post *and* its byline in it. The byline's author and date markers are icon-font glyphs at U+E802/U+E804, which are missing-glyph boxes outside the site — the visible symptom was "Ravie LakshmananOct 02, 2026Cyber Espionage / Malware". The prose is `#articlebody`. |
>
> The Register's `div.bodytext` still holds a "READ MORE" rail, two `REG AD`
> slots, and a floated related-story card (`<article class="column">`), so that
> site also lists `div.articlesByTag`, `div.google-ad`, and `article.column`
> in `ad_selectors` — keeping the 8-entry `core/config.py` fallback alongside
> them.
>
> The common thread: the ladder ranks candidates on how much prose they *yield*,
> so a wrapper always beats its contents. A selector the site supplies is the
> only way to say which element is meant. **If that selector stops matching
> (a site redesign), the ladder does not fall back — it cleans the whole page
> non-aggressively, and the original defect returns.** This applies to every site
> with a `detail_article_selector`.

> #### Invariant: `truncate_content()` must enforce its cap
>
> It used to trim only the single text node that crossed `max_chars` and then
> return, leaving the rest of the document in place. A page dominated by one huge
> text node — a `<style>` block — therefore sailed straight past the cap, which is
> what made hoinaru's extraction exceed `MAX_DESCRIPTION_LENGTH` and skip. It now
> drops every text node after the cutoff. `TestTruncateContent` pins it, including
> the single-huge-node case.

> #### Invariant: the aggressive set must never contain a content container
>
> `remove_ads_and_boilerplate()` runs on the **already-extracted** article body, not
> the full page. A selector like `.wrapper`, `.container` or `.article-body` in the
> aggressive set therefore deletes exactly the text `extract_main_content()` just
> selected. This is not theoretical — a container nested inside the extracted body
> (common on WordPress themes) loses its whole paragraph.
>
> `tests/test_ad_remover.py` pins this: `test_aggressive_set_contains_no_content_containers`
> and `test_aggressive_preserves_nested_containers` both fail if a container
> selector is reintroduced. Keep that list narrow for the same reason
> `aggressive_mode` defaults to `True`.

---

## 7. Stage 3 — Post-processing (`scripts/fix_feeds.py`)

Deterministic cleanups, keyed by feed name where the fix is site-specific
(`FIXES` dict):

- `fix_next_image_url` — unwraps Next.js `/_next/image?url=…`.
- `fix_poster_style` — forces every `<img>` to the canonical poster style using
  `poster_width_for_category()`, and downscales the src. Imports the constants from
  `core.feed`.
- `strip_label_fields` — per-feed removal of leftover `<strong>Label:</strong>`
  fields (a safety net for feeds generated before the selectors were fixed).
- `fix_title_year` / `add_year_from_url` — normalise a trailing `2026` into
  `(2026)`, and pull a year out of the URL when the title has none.
  **Movie/series/release kinds only**: on an article feed the trailing
  year is headline prose, and wrapping it mangled 233/501 article
  titles (2026-12-19 audit Batch Q). The same batch put body-junk
  cleanup (leading bare hero-image URL, duplicate/tracking/tiny/logo
  images, image-URL encoding, space-before-punctuation) into
  `core.feed.sanitise_article_html`, sentence-boundary cuts into
  `summary_from_html`, and a section-plus-three category cap into
  generation (free tags are dropped in the parser; this stage prunes
  kept-last-good items).
- `fix_search_links` — appends ` (year)` to trailer/IMDb search links, and is
  itself idempotent (skips when the year is already present, bare or
  percent-encoded).
- `strip_configured_chrome` — re-applies each site's `removals` (§6.6) to
  descriptions **already in the feed**. This is the only stage that runs when a
  site is unreachable: generation restores the published feed and enrichment
  skips every item, so a description written by older code would otherwise ship
  its chrome forever. The description is already HTML, so no network is needed.
  A failing module is caught and ignored rather than breaking the build. See
  invariant 18.
- `fix_magnet_download_link` — an item whose own `<link>` is a magnet URI (a
  torrent feed fetched with `magnets=true`, e.g. showRSS's personal feed) gets a
  **Magnet** anchor directly under the poster. Without it the item title is the
  only anchor and looks like any other article link, while the magnet — the one
  string the reader's torrent client needs — is never shown. Idempotent: a
  description that already carries a magnet href is left alone, so a feed that
  writes its own magnet link never gets a second button.

**The description stages run to a fixed point, not once.** `fix_description_html`,
`fix_search_links` and `strip_configured_chrome` are each idempotent alone but
*not* in sequence: the chrome pass removes markup, which changes what the poster
and link passes see on the next turn. A single pass therefore left many feeds
moving again on the following run. `process_feed` re-runs the sequence up to
`MAX_PASSES` (4) and stops as soon as it settles, so one `fix_feeds` run is final
and the stage is idempotent run-over-run. The cap is there so a stage that never
settles cannot hang the build.

### 7.1 Cosmetic filters (`config/cosmetic-filters.txt`)

The one place where removal selectors live in **data** rather than in a Python
module, borrowed from uBlock Origin's filter-list approach: a site redesign is a
one-line edit to a text file instead of a code change and a release. The
`cosmetic-filters` module loads it, and `config/sites.yaml` lists that module for
every article-mode site — in the config rather than in `enrich_feeds.py`, so
`fix_feeds` picks it up for free and invariant 18 keeps holding.

Format: `[||host^] <css selector> [{up=N} {noimg}]`, `@@selector` to protect,
`#` comments.

- **`up=N`** escalates to the Nth block ancestor before removing. uBlock's
  `:upward`, and it is essential here: the match is usually the `<a>` and the
  thing worth removing is the list around it. Escalation **never** reaches
  `article`, `main`, `body` or `html` — those are the content container, and a
  `<button aria-label="Share on …">` sitting directly inside `<article>` has
  `<article>` as its nearest block ancestor, so `{up=1}` deleted a whole item.
- **`noimg`** refuses a match that carries any image. Tag clouds, related-post
  lists, author credits and footers are text blocks; one wrapped a real
  theregister.com photo, and a single image sits far below the ratio budget.
- **Domain anchoring uses uBlock's `||host^` token**, not a bare `example.com`
  prefix: `div.bar a` parses as the domain `div.bar` applied to the selector
  `a`, because a class name and a hostname are both dotted words.
- `:-soup-contains("…")` is Soup Sieve's text match, standing in for uBlock's
  `:has-text()`. Soup Sieve implements Selectors Level 4, so `:has()` gives the
  container relationships too; 93.6% of uBlock's own cosmetic rules are plain
  CSS that Soup Sieve evaluates unchanged.

`shortcodes` is the one module that edits text rather than removing elements,
because the thing to remove is a tag the page never rendered.
`[su_note note_color=… radius=…]Notele mele[/su_note]` reaches the reader as
literal text. The discriminator is the **closing** tag, not the shape: an
earlier pattern matching any `[name key="value"]` also caught `[role="img"]` and
`[active=true]` in snoop and `[data-rmiz-content="found"]` 84 times in rapid7 --
CSS and template fragments with nothing to do with shortcodes.

**Content guards are the part uBlock cannot have.** A browser tab that loses a
div is a cosmetic glitch you scroll past. Here a rule that eats the article
publishes an empty feed item and nothing reports it — `sponsor-block` was measured
wanting 19,750 of a 20,079-char securelist article (98%). So every rule runs
under a budget and is rolled back if it exceeds it, and the report records what
was refused. Budgets come from the original document and stay fixed for the run,
so a sequence of rules cannot each take 25% and collectively eat the article.

Run `PYTHONPATH=. python3 scripts/eval_cosmetic_filters.py` to see every rule
against every published feed: elements removed, characters, the **exact source of
every image taken**, the rules the guards refused, and which rules never fire.
That is the only way to tell a correct removal from a lucky one — counting alone
misattributes whenever two images share a `src`, and a rule's effect depends on
what earlier rules already removed.

---

### 7.2 Image sizing is not one rule for every feed

`fix_poster_style` clamps every `<img>` to a fixed width so movie cards render
uniformly, and that clamp used to apply to article illustrations too: a 300px
photo stranded in a 534px panel left 234px of dead space beside it, on every
illustration in securelist. The width is now only forced on the five poster
poster feeds (profile `poster_feed`: movies, episodes, torrents, releases;
the series feed is deliberately unpinned, preserving its published output);
an article feed keeps
the width the site chose and relies on the reader's `max-width: 100%`. The src
downscale, lazy loading, border radius and `max-height` still apply to both, and
an unknown feed name keeps the old pinned behaviour rather than guessing.

The reader clamps the *wrapper* too, which is a separate bug with the same
symptom. WordPress puts a full-width image in `<div class="wp-caption"
style="width: 1642px">`, sized for the page the site laid out on; the panel is
~534px, so the block overflowed it. Measured on securelist, the image rendered
671px past the panel's left edge and 437px past its right. `max-width: 100%` on
the `<img>` cannot fix that -- it resolves against the 1642px wrapper, and a
300px image sits comfortably inside it. The width has to be clamped on the
wrapper (`.panel-desc [style*="width"] { max-width: 100% }`).

## 8. Stage 4 — Index & OPML (`scripts/generate_index.py`)

Builds `index.html` (grouped by category, with a dashboard of counts) and
`feeds.opml` for import into a reader. The hero carries two actions: **Open the
reader** (→ `reader.html`, §9.1) and **Download OPML**.

`index.html` is one of the two public HTML pages, so `generate_index()` injects
the password gate before it writes the file (§9.2) — and only there: `feeds.opml`
is what a reader imports, and it must stay unauthenticated. `inject()` raises if
the page has no `</head>`, so a refactor that breaks the injection fails the run
instead of publishing an open page.

**Both exclude `enabled: false` sites**, and the dashboard renders the enabled
total with the disabled count in parentheses. `_get_feed_info()` reads each
feed's metadata (title, item count, latest date) from the generated XML.

Because it's a derived artifact, **regenerate it whenever `config/sites.yaml`
changes** — the project convention is to commit `index.html`/`feeds.opml`
alongside site changes even though they are gitignored locally.

---

## 9. Local reader (`scripts/local_reader.py`)

A single-file app: a stdlib `http.server` handler serving one embedded HTML page
plus a `/api` JSON endpoint that returns parsed feeds.

- `parse_feed(path, *, with_items=True)` — items, tags, plain text, date.
  `with_items=False` returns `items: []` plus an `item_count`, for callers that only
  need the count.
- **Removal modules** (`scripts/enrichers/removal_modules.py`) — reusable chrome
  removers referenced by name in a site's `removals:` list. Each module removes
  one category of chrome and is shared across every feed that lists it:

  | module | removes |
  |---|---|
  | `comments` | comment section + form, "Comenează" links |
  | `akismet-notice` | `p.akismet_comment_form_privacy_notice` |
  | `sponsor-block` | text-matched partner/sponsor blocks |
  | `emoji-images` | `img[src*="fbcdn.net"]` (Facebook emoji) |
  | `related-posts` | "Articole similare" / `div.crp_related` |
  | `social-share` | share buttons |
  | `head-meta` | `<meta>` and `<noscript>` in the body |
  | `blank-embeds` | `<iframe>`/`<embed>`/`<object>` naming no document |
  | `the-tags` | WordPress tags footer |

  Modules run after `remove_ads_and_boilerplate()` and before the description is
  built. A site composes them in `config/sites.yaml`:

  ```yaml
  removals:
    - comments
    - akismet-notice
    - sponsor-block
  ```

  Unknown module names raise at config load. `ad_selectors` still works and is
  applied before modules.

- **Player servers** (`scripts/enrichers/player_servers.py`) — the embed-server
  catalogue the player page renders, and the default server list for
  torrent/release feeds. Each server is a name, a label (shown in the rendered
  link), URL templates for movies and TV, the ID type it accepts (TMDB or
  IMDB→TMDB), and a guard tag for idempotent re-runs.

  Torrent/release feeds get the *default* list automatically. Set `player_servers`
  in `config/sites.yaml` to override per-feed:

  ```yaml
  # All confirmed-working servers (2026-10-23)
  player_servers: [cinesrc, vidsrc, vidsrc_buzz, vidlink, vembed, vidfast]

  # Only the most reliable pair
  player_servers: [cinesrc, vidsrc]

  # Disable player links entirely for this feed
  player_servers: []
  ```

  When absent (`player_servers:` not in YAML) the enricher uses the profile
  default: the torrent server set when the profile's `torrent_links` is on
  (torrents/releases), and none otherwise. This module is the single source
  of truth: `scripts/generate_player.py` regenerates the player page's copy
  between GENERATED markers and a test fails on drift. An explicit list is
  carried in the Play URL as `servers=...`; `[]` disables Play even when an
  explicit `content_modules` list names it.

  Server catalogue (all confirmed working, 2026-10-23; popup sweep 2026-11-11):

  | id | label | ID | Notes | Series-level URL |
  |---|---|---|---|---|
  | `cinesrc` | CineSrc | TMDB | ads; S/E as `?s=&e=` query params | yes |
  | `vidsrc` | VidSrc | IMDB | ads; S/E as path segments; most stable | yes |
  | `vidsrc_buzz` | VidSrc.buzz | TMDB | ads, multi-sub; path segments | no |
  | `vidlink` | VidLink | TMDB | ads; 1080p; best for newer releases; the player row's last button | no |
  | `vembed` | VEmbed | TMDB | ads; query-param S/E | no |
  | `vidfast` | VidFast | TMDB | ads; path S/E | no |
  | `2embed` | 2Embed | TMDB | ads; path S/E | yes |
  | `medmedia03` | MedMedia03 | TMDB | popup-free; movie and TV embeds come off different hosts | yes |
  | `flicky` | Flicky | TMDB | popup-free; path segments; 301s to player.vidzee.wtf | no |
  | `cdnm` | cdnm.ink | IMDB | popup-free; movies only | no |
  | `vidapi` | VidAPI | IMDB | ads; path S/E | yes |
  | `embedo` | Embedo | TMDB | path S/E | yes |
  | `yapgrid` | YapGrid | TMDB | ads; path S/E | no |
  | `nxsha` | Nxsha | TMDB | path S/E | no |

  "ID" is the slot the embed path reads: a `TMDB` server is given the TMDb id,
  an `IMDB` server the IMDb one. `vidsrc` is declared `imdb_or_tmdb` because
  `_to_imdb_id()` will hand it `tt<TMDb id>` and let the site try to map that,
  but nothing resolves such a number today, so the player page treats it like
  `vidapi` — see `needs_imdb` below.

  "Series-level URL" is whether a TV item with no `SxxEyy` marker still gets a
  link. Only `cinesrc`, `vidsrc`, `2embed`, `medmedia03` and `vidapi` have
  one; `cdnm` (movies only) and `flicky` (episode route only, its series
  URL 404s) are excluded. The rest return `None` for such items and the enricher skips them,
  so a season-pack torrent from a `vidlink`-only feed simply carries no player
  link rather than a broken one.

  `vidfast` is embedded without its `?autoPlay=true` (2026-12-12). The player
  page assigns the first embed's `src` on load, so the frame has no user
  activation; the browser then refuses an unmuted autoplay and VidFast falls
  back to a muted start. Left to its own play button, that click is the gesture
  that starts the video with sound.

  Each server's guard tag is its `<b>` label (e.g. `"VidLink</b>"`), so a re-run
  on an already-enriched feed adds only whatever is missing and never duplicates.

  Unknown server names raise `ValueError` at config load.

  **The player page** (`player/index.html`) is what the ▶ Play link opens. Feeds
  no longer publish per-server anchors: the page's catalogue is generated from
  the Python registry, it builds every embed URL in the browser and renders one
  button per server (the feed's explicit `servers=` list when present, else
  `PLAYER_DEFAULT_SERVERS`). The iframe must NOT be sandboxed — several
  servers detect it and refuse playback ("please disable sandbox",
  2026-12-19). A load that never finishes
  surfaces a fallback after 15s, and the chosen server is remembered. The `play` module is on by default for every streaming
  section the index publishes — `movies`, `episodes`, `series`, `torrents` and
  the `releases` alias — and off for article feeds. The Python per-server
  builders stay alive for `scripts/e2e_player_servers.py`, the health check
  that re-confirms them.
  The page reads `tmdb`, `imdb`, `type`, `season`, `episode`, `epguides` and
  `title` from its query string, shows the title (with its folded year) as the
  page H1 with type, `S{season}E{episode}` and the id as the meta line under
  it, and falls back to the series-level URL for a TV item with no episode
  marker. The video is the hero (16:9 stage, now-playing server pill); a
  control deck under it carries 44px server chips (active = check +
  `aria-pressed`, never colour-only), **Try next server** (one tap cycles the
  playable row through the same activation as a chip click, wrapping, and
  starting the row when a metadata page is framed; disabled with nothing to
  cycle) and **Open in new window**, which tracks the current embed on every
  load. The page is also driven by a Fire TV remote (Silk, D-pad): focus is
  a 4px outline plus halo on `:focus` as well as `:focus-visible`, targets
  are 44px+, nothing is hover-only, and DOM order is deck, stage, lookup
  (flex paints the stage first) so a D-pad walk reaches the deck controls
  before entering the embed iframe, with the lookup summary after it. Every button shares one `src` and one active state — the media
  servers in the deck's first row, and the metadata in its second, grouped by
  what a frame can hold: the iframe entries first (EpGuides for a series),
  the new-tab ones after (TMDB, TMDb Trailer, IMDb, Trailer). EpGuides
  frames like any embed (`epguides.com/{slug}/`); the TMDB link resolves to
  `/tv/{tmdb}/season/{s}/episode/{e}` for an episode. The new-tab entries are
  links marked ↗, because they cannot be framed: youtube.com sends
  `X-Frame-Options: SAMEORIGIN`, and IMDb's AWS WAF challenge cannot complete
  inside a third-party iframe (measured 2026-10-28 from a real browser capture:
  `202` → `challenge.js` → `verify` → `202`, ending on "Max challenge attempts
  exceeded" — top-level, the same request passes). Framing is not something this
  page can negotiate, so a blank player would be the only symptom; the ↗ is the
  contract. An external *button* also keeps *Open in new tab* over the player, in
  case a frameable site stops answering. A series whose slug the feed never
  resolved gets the EpGuides **site search** as a ↗ link — it lives on google.com,
  which refuses the frame too — and never the guessed
  `epguides.com/<Title+With+Spaces>` href, which is not a page. A button whose URL
  the query string cannot supply is not rendered. Values from the query string are
  allowlisted (`tt`+digits, digits, a slug of letters, digits, `_` and `-` — the
  resolver emits `DoctorWho_2005`, so an underscore-free allowlist would demote
  every revival to the search link) and percent-encoded before they reach an
  iframe `src`.
  The media row keeps its previous order, except that `vidfast` leads and
  `medmedia03` takes the slot `vidfast` vacated: `cdnm.ink` follows `vidfast`,
  popup-free like `medmedia03` (a real-browser sweep on 2026-11-11 found those
  two the only servers whose embeds open no popups); every other embed in the
  row carries ads and keeps its previous order behind them. `vidsrc` and
  `vidapi` —
  the two whose path takes `{imdb}` — sit after the TMDb-playable servers and
  are marked `needs_imdb`, which drops them from the row entirely when the
  query string carries no IMDb id. `buildUrl` would otherwise fill their slot
  with `tt<TMDb id>`, a TMDb number wearing an IMDb prefix, and a button that
  opens another title is worse than no button. VidLink — hidden from the row
  between 2026-11-08 and 2026-11-11 — is back in it as the final button, after
  the IMDb-slot pair, so it is the last thing tried. The Python catalogue keeps
  `vidsrc` as `imdb_or_tmdb` because that prefix is what `_to_imdb_id()` has
  always emitted for a TMDb-only item; the page does not offer the guess.
  Below the deck the page carries a **manual lookup** form, collapsed behind
  "Load another title" while something plays and auto-opened when there is
  nothing to play (browse mode, or no server can serve the ids) — TMDb id, IMDb id, a
  Movie/TV select, and Season/episode inputs that stay hidden until TV is
  chosen. It is the query string made editable: `initManual()` prefills it from
  the current parameters, and submit writes the fields back to
  `window.location.search` rather than touching the iframe, so the result is a
  shareable URL and the page still has one source of truth. Load replays the ids
  and the episode but deliberately drops `title` and `epguides` — both belong to
  whatever the ids name, and carrying a stale title onto new ids plays one show
  under another's name (and points the trailer search at the wrong film). It runs
  before the missing-parameters early return, so a bare `player/` is usable on
  its own; with neither id filled it refuses and says why, because that submit
  would only reload the page into its own error state. The values it accepts are
  the same ones `getParams()` will read back — `digits`, `imdbId`, and season and
  episode only as a pair — checked in the submit handler, not only by the inputs'
  `pattern` attributes: a control that is not rendered (season and episode after
  flipping the type back to Movie, with their old values still in them) is one the
  browser does not validate, so the `pattern` is a courtesy and the handler is the
  guarantee.
  The form's last row carries a **Get the TMDb id** button followed by the
  **TMDb page** box, so the control comes before the field it reads. The TV
  **‹ Previous episode** / **Next episode ›** stepper lives in the deck's
  second row with the current `S·E` marker between the buttons, and becomes
  a fixed bottom bar on phones — the same nav element, so there is one
  stepper with one state. The theme picker and the **Setup** toggle
  (userscript manager and Open-in-player links, opening as a dropdown) sit
  in the top bar beside the title. The player cannot frame TMDb pages anymore:
  `themoviedb.org` blocks
  cross-site iframe navigations (returns a `403` "Request blocked" page when the
  request is made as a cross-site iframe; normal requests return `200`). Because
  of that, TMDB/TMDb Trailer are exposed as new-tab links (`↗`) rather than
  iframe buttons, browse mode (no ids) does not auto-load TMDb into the iframe,
  and the player cannot read/follow a TMDb page from inside a frame.

  The supported lookup path is manual: paste a TMDb movie/TV URL into the box (or
  copy it and leave the box empty so `grab()` reads the clipboard), then press
  **Get the TMDb id**. `parseTmdbPageUrl()` accepts only
  `https://(www.)themoviedb.org/movie/<id>` / `/tv/<id>` URLs with an optional
  `/season/<n>[/episode/<m>]`, rejects other hosts/shapes, and the hand-off is a
  normal navigation to a URL the existing `getParams()` parser already reads.
  `grab()` clears the lookup fields before reading, so a refusal never leaves a
  mixed old/new state. A TMDb URL with no movie/TV id is refused explicitly; a
  non-TMDb/empty value gives a clear hint.

  For one-click opening from a real TMDb page, `player/tmdb-open-in-player.user.js`
  is a Tampermonkey/Violentmonkey userscript (`@match` on TMDb, no `@grant`,
  no frame messaging). It detects TMDb movie/TV/episode pages, injects an
  "Open in RSS Player" button, and opens the GitHub Pages player in a new tab with
  `tmdb`/`type` (and `season`/`episode` when present) prefilled. It also re-syncs
  on TMDb SPA navigation (`pushState`/`replaceState`/`popstate`/`turbo:load`).
  The manual row links to Tampermonkey and the raw userscript URL. Because the
  userscript runs on normal TMDb pages (not in an iframe), it is unaffected by
  TMDb's iframe block.

  Once the address is handed off the page names the tab from the slug in it
  (`rememberTitleFromPage()` → `titleFromSlug()`): `fight-club` becomes
  `Fight Club - Player - RSS Generator` before the reload, and the reloaded page
  keeps that name from the provisional `player_tmdb_title_slugs` cache even when
  it has no TMDb key to ask the API with.

  The tab names what is playing: `Title - Player - RSS Generator`, or the generic
  `Player - RSS Generator` on a bare load. A `title` parameter names it outright;
  otherwise a `tmdb` id is resolved through the TMDb API and cached for 30 days
  under `movie/<id>` or `tv/<id>` — the same number is a different title under the
  two types — and the tab falls back to `Movie (id)` / `TV (id)` when no name is
  available. `resolveAndSetTitle()` runs on load and on `popstate`. The API key is
  the one value this repository does not commit: `player/index.html` holds
  `__PLAYER_TMDB_API_KEY__`, `.github/workflows/update.yml` substitutes the secret
  into the published copy, and an unsubstituted copy skips the request. The grab
  flow therefore cannot depend on the API: a TMDb page's own address carries the
  title as a slug (`/movie/550-fight-club` → *Fight Club*), and
  `rememberTitleFromPage()` unfolds it into a second cache
  (`player_tmdb_slug_titles`) and sets the tab *before* the reload, which reuses
  the name. An API name wins over the slug when both exist — the slug is only the
  English page address, the API name is localized.

  Three implementation constraints the scan forced:

  - **`NavigableString` has no `.parent`**, so `find_parent` raises on text
    matches. `_block_parent` walks `.parents` instead.
  - **Collect-then-remove.** Decomposing a host detaches sibling matches that
    `find_all` already returned; removing while iterating raises or skips.
  - **Romanian Unicode.** Sites use cedilla forms (U+015F `ş`) while regexes
    often use comma-below (U+2199 `ș`) — identical-looking, different code
    points. Match both.

  Module catalogue (built by scanning the published article feeds):

  | module | removes |
  |---|---|
  | `comments` | comment section + form, "Comenează" links |
  | `akismet-notice` | `p.akismet_comment_form_privacy_notice` |
  | `sponsor-block` | text-matched partner/sponsor blocks |
  | `emoji-images` | `img[src*="fbcdn.net"]` |
  | `related-posts` | "Articole similare" / `div.crp_related` |
  | `social-share` | share buttons |
  | `head-meta` | `<meta>`/`<script>`/`<style>`, plus `<noscript>` — see below |
  | `the-tags` | WordPress tags footer |
  | `post-navigation` | `nav.post-navigation` (prev/next) |
  | `promo-footer` | daily-offer / partner banner |
  | `author-box` | author bio + "Articole: N" footer |
  | `theme-icons` | any `<img>` under `/wp-content/themes/` |
  | `blank-embeds` | `<iframe>`/`<embed>`/`<object>` naming no document |
  | `dedupe-images` | same photo twice inside the body |
  | `page-shell` | doctype + `<html>`/`<head>`/`<link>` from the fallback |
  | `gnews-banner` | "Add us as a source in Google News" CTA |
  | `svg-sprites` | inline `<svg>` referencing theme sprite paths |
  | `subscribe-forms` | newsletter signups, search boxes, any `<form>` |
  | `boilerplate` | syndication footers + head junk, whole-block anchored (WP appeared-first, Medium, Posted/Comments, follow-me, Etichete, CITEȘTE ȘI, related list, From: TF, Galerie foto label, Data publicării/caption head lines); wired to every article feed |
  | `article-head` | caption + title heading + author/section/date cluster (pressone, schneier) |
  | `byline-head` | author/date/category/Rating header lines (digital-citizen) |
  | `course-promo` / `product-promo` / `podcast-promo` / `newsletter-tail` | per-feed promo cards (hackingpassion / malwarebytes / recorder / buletin) |
  | `text-paragraphs` | structureless plain-text wall -> paragraphs, trailing ® dropped (the-register; layout repair only, every word ships) |

  Two rules learned the hard way, both about *where* something is removed:

  - **The featured image is prepended after the modules run**, so a module
    cannot catch a theme asset or emoji that `extract_featured_image` picked as
    `og:image`. `ad_remover._NOT_FEATURED_IMG_RE` filters those too — otherwise
    schneier's `rss.png` came back on every article.
  - **`page-shell` must unwrap `<html>`/`<body>`, never decompose them.**
    Decomposing `<body>` deleted the whole article and every item looked empty.
    Only `head`/`link`/`title`/`base`/`noscript` are dropped outright.
  - **`<noscript>` must be unwrapped, not dropped, when it holds elements.**
    It plays two roles: a text-only one is a bot interstitial ("Enable
    JavaScript and cookies to continue") and should be dropped, but a
    lazy-loading theme wraps the article's *only* photo in
    `<noscript><img src=...></noscript>` (darknet-the-darkside), and deleting
    that takes the image with it. `head-meta` therefore decomposes
    `meta`/`script`/`style` outright and only decomposes a `<noscript>` that
    has no element children.
  - **`blank-embeds` removes placeholders, never the video.** It deletes an
    `<iframe>`/`<embed>`/`<object>` only when it names no document — no `src` at
    all, or `about:blank`/`about:srcdoc`/`javascript:`/`data:text/html`/`#`. An
    `srcdoc` document counts as content and is kept. Every shape it was written
    against is redundant, which is what makes it safe: computerblog's
    WP Rocket placeholder sits one element above the real frame, and
    digital-citizen's attribute-less frame above the real one. Recorder's and
    snoop's **Complianz** consent placeholders are the exception — no real frame
    follows them, but they paint their poster from a stylesheet a reader never
    loads, so they draw nothing either. See
    `tests/test_removal_modules.py::TestBlankEmbeds`.
- `build_toc()` — the feed tree, grouped by the resolved folder (per-site
  `folder:` override, else the category profile's folder) with
  `FOLDER_FALLBACK = "Other"` for unconfigured feeds. Each entry carries a `token`
  (`feed_token()`) so the client can detect a regenerated feed.
- `FOLDER_FALLBACK` catches feeds with no config entry / unknown category.
- **The TOC path is deliberately cheap.** It runs on every page load and every
  refresh, so it must not pay for per-item work it never uses: `build_toc()` calls
  `parse_feed(..., with_items=False)` and `_load_site_names()` is cached on the
  config's mtime/size. Parsing every item's HTML (a single body runs to hundreds
  of KB) plus re-reading `sites.yaml` per feed cost **6.5s** per load; the cheap
  path is ~0.8s. Do not "simplify" this back into a full `parse_feed()` loop.
- `parse_feed()` binds `item_count = 0` **before** its `try`. A feed that fails to
  parse falls through to the `return`, and an `item_count` first assigned inside
  the `try` is an unbound local there — `UnboundLocalError` instead of an empty
  feed. One malformed file in `feeds/` used to take down the whole sidebar.
- Client state in `localStorage`: read/unread sets, and the two column widths.
- **Read state is reset per feed, automatically — but only where a build stamp
  exists.** `feed_token()` is `f"{mtime_ns:x}-{size:x}"` of the feed file;
  `api?list` publishes it per feed, and `syncReadState()` clears the read marks of
  every feed whose token changed since the last look. The first run of this logic
  seeds the tokens *without* wiping existing marks, so upgrading does not silently
  clear everyone's state. A manual **Reset read** button sits left of **Refresh feeds**.
  `syncReadState()` does two separable jobs, and conflating them is a trap:
  - **Prune** (always): keys for feeds that no longer exist, and — only for a feed
    that actually supplied a `guids` list — keys for items that aged out of it. A
    feed *without* a list must keep everything; reading "no list" as "no items"
    wipes the marks of any feed the backend could not enumerate.
  - **Reset** (stamped feeds only): a feed whose `token` moved was regenerated, so
    its marks refer to items that no longer exist. Any feed with a missing or empty
    token degrades the whole sync to "keep" — see invariant 27.
  - An **empty** feed list is a no-op, not "everything is gone". Pruning on it would
    delete the entire library irreversibly, and a deploy that produced an empty
    manifest is exactly how that happens.
- **Every sidebar number comes from `unreadFor(fmeta)`, never from the TOC entry's
  own `unread_count`.** That field is the feed's *item* count: the local API
  computes it from parsed items, but the deployed manifest is built by a build
  server that has never seen this reader. Summing it directly leaves the sidebar
  claiming every article is unread, forever. An unloaded feed is counted
  against the manifest's `guids` (a guid not in `READ` is unread); a loaded one
  from its items.
- `selectFeed()` calls `renderTree()`, not `.classList` juggling. A feed's real
  unread count only exists once it has been parsed, and `renderTree` draws the
  active feed from `STATE.current` itself. Toggling `.active` by hand left the
  sidebar on pre-parse counts, so a feed you had read in still showed itself
  fully unread after a reload.
- **Three-pane layout**: sidebar (feed list) │ news list │ preview panel, with
  two drag gutters.
- CSS custom properties `--sidebar-w` / `--panel-w` / `--head-h` drive layout.
  `--head-h: 48px` is shared by `.brand` and `.toolbar` so the header rows align.
- Gutter geometry: **the two columns are anchored on opposite edges, so the drag
  sign differs per gutter.** `#sidebar-gutter` sits on the sidebar's *right* edge
  and the sidebar is left-pinned, so dragging right widens it (`dir: +1`).
  `#panel-gutter` sits on the panel's *left* edge and `#panel` is `flex: 0 0`, so
  its right edge is pinned and dragging right *narrows* it (`dir: -1`). The math
  is `startPx + cfg.dir * (clientX - startX)`; a single shared sign makes one
  handle slide away from the cursor. The keyboard arrows scale by `cfg.dir` too,
  so they move the *handle* rather than the raw width.
- Drag measures the **rendered** width on start (self-healing against stored-value
  drift) and stored values are re-clamped against the current window on load.
- `selectFeed()` / `markRead()` address rows by `data-file` with `CSS.escape`, not
  by interpolated CSS selectors. `markRead()` has no badge-patching code: it calls
  `renderTree()`, which rebuilds the whole sidebar from `unreadFor()`.

### 9.1 The deployed reader (`scripts/generate_reader.py`)

The page above is the whole UI. `generate_reader.py` writes it to `reader.html`
and writes `feeds/manifest.json`, which together are what GitHub Pages serves at
`https://ibaciu6.github.io/rss-generator/reader.html`. `index.html` links to it
from a button in the hero.

**One page, two backends.** There is no second copy of the UI. The data layer sits
between two sentinels in `HTML_PAGE`:

```
/* ADAPTER:BEGIN */   ... the ADAPTER object ...   /* ADAPTER:END */
```

`swap_adapter()` replaces exactly that span; everything outside it is untouched,
and a test asserts the two pages are byte-identical outside the sentinels. The
local `ADAPTER` calls `api?list` / `api?feed=<file>&meta=1` (metadata only;
`body()` fetches the full feed once); the static one fetches
`feeds/manifest.json` for the tree, `feeds/reader/<feed>.json` metadata for
lists (~1.1 MB total vs ~14 MB of XML), and `feeds/<file>.xml` only when an
article body is opened, parsing it with the browser's `DOMParser`. Layouts
(List/Expanded/Column/Card/Magazine, keys 1-5), density, sorting and grouping
are one global sticky preference in `localStorage`; unread expires after
30 days; read/starred state exports/imports as JSON. Feed data is same-origin,
so there is no CORS handling; the only other `fetch()` in the page is the
optional Gist sync (§9.3), which talks to `api.github.com` and is off unless
the user connects it.

Constraints that are not obvious from the code:

- **The sentinels must be *closed* comments.** An unterminated `/* ADAPTER:BEGIN`
  is closed by the first `*/` *inside* the adapter it marks, which comments out
  the entire data layer. That is valid JavaScript: it parses, and fails at runtime
  with a misleading `ADAPTER is not defined`.
- **Feeds are loaded one at a time.** The whole set runs to well over ten
  megabytes; the manifest is a small fraction of that. Fetching everything up
  front would be unusable, so the manifest carries only what the sidebar needs.
- **The static adapter must reproduce `parse_feed()` exactly**, or the two readers
  disagree: `content:encoded` wins over `description`, `guid` falls back to `link`
  then `title`, and `plainText`/`boldLabels` mirror `plain_text`/`extract_tags`.
  `tests/test_generate_reader.py` runs the browser code under node against real
  feed XML and diffs it against the Python parser.
- **Dates render in the feed's own offset, not the browser's.** `stamp()` adds the
  parsed offset back before formatting with `getUTC*`, because Python's
  `_feed_date` does the same and the two readers are meant to agree. Using local
  time would show 09:30 for an item stamped 07:30 +0000 to anyone east of
  Greenwich.
- **The manifest deliberately carries no `token`.** The local token is
  `mtime_ns-size`, and CI rewrites every feed every hour, so every token would
  move hourly and read state would be wiped continuously — a published reader
  would be unusable. Without a stamp, `syncReadState()` keeps the marks and prunes
  by `guids` instead, which is the correct semantic anyway: a read mark belongs to
  an item, and survives as long as that item does.
- `reader.html`, `feeds/manifest.json` and `feeds/reader/` are **gitignored build artifacts**,
  like `index.html`/`feeds.opml`. They are rebuilt by CI; a committed copy would
  only go stale between deploys.
- **The published page is gated and the local one is not.** `build_page()` injects
  the password gate (§9.2); `HTML_PAGE` — what `local_reader.py` serves on
  localhost — carries no gate, because localhost is not public and its owner
  would have to unlock their own dev server on every restart. `build_page()` is
  also what the node syntax check in `tests/test_generate_reader.py` parses, so
  the gate's script is covered by the same "the whole page must parse" test as
  the UI it hides.

`scripts/start_reader.sh` is the control script (`start|stop|restart|status|logs|open|regen`).
It gates colour output on `[ -t 1 ]` and `NO_COLOR` so captured output is clean.

---

### 9.3 Optional sync and PWA (Phase 4)

**Sync is off by default and has no backend of ours.** In Options the user
may paste a GitHub token with **only Gist read/write** access; the reader
creates/uses a private gist holding `reader-state.json` (read/starred keys
with add/remove timestamps, settings, theme). The token lives only in that
browser's `localStorage` (`localreader.sync`), is sent only as an
`Authorization` header to `api.github.com`, and is never written into the
snapshot, a URL, or a log; Disconnect wipes it from the device (the gist
itself stays until deleted on GitHub) and aborts any in-flight sync so
the wiped token cannot be written back. Merge is per-key
last-event-wins (tombstones; same-millisecond ties resolve to the
remove on every device; future timestamps from a fast clock are
clamped to now), so marking unread on one device un-marks it on
another; settings are last-write-wins by timestamp. Pushes are
debounced after any state change; a pull-merge runs on load and on
demand. Before pushing, the gist is ETag-revalidated and re-merged if
another device wrote meanwhile; split-brain gists (two devices
connecting at once) are all merged and rewritten, converging on the
oldest; a truncated gist file is fetched via its raw URL (host-checked,
no Authorization header). Export/import JSON remains the no-token
fallback and shares the same merge code
(`cleanSyncState`/`mergeSyncStates` in the page, node-tested).

**Starred items are durable saves.** Starring captures a snapshot
(feed/guid/title/link/date/snippet/thumb) stored in
`localreader.starredSnapshots` and synced/exported with the state;
STARRED keys are never pruned against current feed contents, so an
item that ages out (or whose feed is renamed/removed) renders in
Starred as a "saved copy" instead of being deleted and tombstoned.
Only an explicit unstar removes it. Feed-file renames migrate
read/starred/event/snapshot keys via `FEED_ALIASES` in the page (add
an entry there on every rename). Multi-tab: saves apply only the
tab's intended diff onto stored state, and a `storage` listener adopts
other tabs' writes, so a stale tab cannot tombstone fresh marks.

**PWA.** `scripts/reader_pwa.py` generates the web app manifest and
Catppuccin icons (pure-Python PNGs, no external assets) into
`feeds/reader-pwa/` — published with `feeds/`, no workflow change — and the
service worker text. The worker must sit at the site root as `sw.js`
(a worker only controls pages at/below its own path, and `reader.html` is
at the root), so `generate_reader.py` writes it next to `reader.html` and
the publish workflow copies it into the Pages artifact. The worker caches
the shell (reader page, manifest, icons) and, stale-while-revalidate, the
feed manifest, per-feed metadata JSON and feed XML, so last-synced articles
read offline. It never caches non-GET or `api.github.com` traffic. Gate
interaction: the cached page bytes are the same public bytes (gate script
included) and the unlock flag is in `sessionStorage`, never cached, so an
offline launch still asks for the password — caching does not bypass the
gate. Updates wait for the Options "Update available" button
(`SKIP_WAITING` message) instead of swapping mid-session; the data cache
keeps its name across versions so offline articles survive an update.

---

### 9.2 The password gate (`scripts/pages_gate.py`)

`index.html` and `reader.html` are the only HTML the site publishes, and they are
the two pages a stranger can walk up to. `feeds/*.xml` and `feeds.opml` are
deliberately **not** gated: they are what an RSS reader fetches, and a reader has
nowhere to type a password.

**It is a speed bump, and the module says so.** GitHub Pages serves static bytes
and cannot ask for a password, so the check is client-side: a visitor gets a
prompt instead of the page, and the page's own markup stays public to anyone who
reads the response or opens a console. It keeps casual visitors out of the UI. It
is not access control — that needs a host that authenticates the *request*
(Cloudflare Access in front of Pages, or the site not being public).

**The repository carries a verifier, never the password.**

| file | holds | committed |
|---|---|---|
| `.pages_pass.txt` | the password itself | no — gitignored, local only |
| `config/pages-gate.json` | random salt, iteration count, PBKDF2-HMAC-SHA256 verifier | yes |

A salted, deliberately slow verifier is safe to publish: it ships *inside* the
gated page anyway, so anyone can read it. What it must not do is reveal the
password or accept a wrong one. That is why the derivation is PBKDF2 at 600 000
iterations (OWASP's floor) and not `sha256(password)` — a bare hash of a weak
password is a table lookup.

```bash
python scripts/pages_gate.py --check          # password file vs. committed verifier
python scripts/pages_gate.py --set-password   # new salt + verifier, then rebuild
```

Both read the password from a file, never from argv, so it cannot land in the
shell history. `--check` is skipped in CI (there is no password there).

**No CI secret, deliberately.** A secret is readable only at build time, and
whatever the browser compares against is public by definition. Baking the
verifier in from `secrets.PAGES_GATE_*` would hide a value that the deployed page
publishes anyway, while adding a way for the gate to vanish: `update.yml`
regenerates both pages **every hour**, so a missing or renamed secret would ship
ungated pages silently. The committed verifier keeps the build hermetic.

**The generators inject it; nothing else may.** `generate_index()` and
`generate_reader.build_page()` both call `inject()`, which splices the block in
before `</head>` and raises `PagesGateError` if there is no `</head>`. A gate
applied by hand to the built file would survive exactly until the next hourly run.
`load_params()` raises on a missing or malformed `config/pages-gate.json` for the
same reason: publishing an ungated page is not an acceptable fallback.

**Why `</head>`, and why `visibility: hidden`.** The block must run while the head
parses so the lock class lands on `<html>` before any body content exists — that
is what stops the page painting for a moment before it is hidden, which for a gate
whose whole job is hiding content is the difference between working and not. The
lock hides `body > *:not(#rssgate)` with `visibility: hidden`, not
`display: none`, because the reader *measures* layout at load: `initGutter()` →
`clamp()` reads `clientWidth` to restore the pane widths a user saved, and a
`display: none` subtree measures zero. The overlay itself (a `#rssgate` div with
its own inline styles, so it cannot inherit either page's CSS) is built on
`DOMContentLoaded`, which is also where the reader's own script runs.

**Hostile inputs.** `load_params()` accepts hex and a bounded integer only, and
`head_block()` raises if a template placeholder survived, so nothing a malformed
params file contains can reach the page as JavaScript. The password is never in
the page; the session flag written on unlock is the public verifier, not the
password.

**Rotating.** `--set-password` writes a fresh salt and verifier, then the two
generators must run so the new verifier reaches both pages. Anyone holding an
unlock from the old verifier is asked again, because the session flag no longer
matches. `--check` is the cheap way to confirm the two halves agree before
pushing — a mismatch locks the owner out of their own site, and nothing else in
the pipeline would notice.

---

## 10. Ops scripts

**`start.sh`** — main menu. Sources `.env`, offers pipeline steps and reader
controls, and writes a session log to `logs/start.log` (gitignored): timestamped
header with host/git/interpreter, whether `TMDB_API_KEY` is set (**length only,
never the value**), each step with its exit code, and command output. Rotates to
`start.log.1` past 1 MiB. ANSI colour is stripped from the log but kept on the
console.

**`scripts/serve.sh`** — `python3 -m http.server` over the repo root for previewing
`index.html`. This is *not* the reader; use `start_reader.sh` for that.

**`scripts/pull_published_feeds.py`** — downloads the deployed Pages feeds into
`feeds/` and deletes local feeds that are no longer published. Feeds are built in
CI, so this is the only way to review *what readers actually get*: a local run
can hit a different page variant, or a datacenter-blocked site, and will not
match the deployment. Explicitly **not** used by CI — it is the review-side
counterpart of a generation run, and feeds it downloads are never carried into
a build (invariant 20).

**`scripts/audit_feeds.py`** — health report across all generated feeds.

---

## 11. CI/CD

| Workflow | Trigger | Does |
|---|---|---|
| `update.yml` | push to `main`, hourly at `:19` UTC, manual | Full pipeline → GitHub Pages |
| `tests.yml` | push to `main`, PR, manual | pytest merge gate (Chromium installed before tests, no retries) |
| `lint.yml` | push/PR | `ruff check .` |
| `secret-scan.yml` | push/PR | Gitleaks |
| `auto-merge.yml` | Dependabot PRs | auto-approve + merge, patch/minor only, after pytest/ruff/gitleaks pass; majors wait for a human |
| `cleanup-old-artifacts.yml` | schedule/manual | prune old Actions artifacts |

`update.yml` internals worth knowing:

- `RSS_FEED_PUBLIC_BASE` is workflow-level env. Pipeline secrets
  (`TMDB_API_KEY`, optional `TMDB_API_KEY2` rate-limit failover,
  `OMDB_API_KEY` IMDb/OMDb fallback, `TVMAZE_TOKEN`) belong in the
  generate/enrich step env only -- never workflow-wide, where pip
  install, tests and every action step would inherit them.
  `RSS_GENERATOR_PROXY_URL` is likewise step-scoped (generate + enrich),
  and `PLAYER_TMDB_API_KEY` (dedicated quota-monitored key for the
  public player page; falls back to `TMDB_API_KEY`) only in the
  Pages-artifact step.
- Caches the Playwright browser and `data/tmdb_cache.json` across runs.
- **Runs the test suite before generating**, with Chromium installed first so
  browser tests cannot skip silently on a cold cache. The step retries itself
  once (2 attempts, 15s apart) because a Playwright suite can fail once on a
  flaky browser launch; `tests.yml` is the no-retry merge gate.
- `concurrency: {group: pages, cancel-in-progress: false}` — a run is never
  cancelled mid-publish; queued runs coalesce.
- **Feed validity gate:** after generate/enrich/fix, `audit_feeds.py --offline`
  audits validity/structure and `scripts/ci_feed_summary.py quarantine`
  restores the last published copy of any feed that is not well-formed XML
  (or removes it when no valid copy exists), so invalid XML cannot publish.
  Every run writes a feed-health table to the step summary, and failures
  open/update one deduped `Feed health: failures need attention` issue,
  closed on the first clean run.
- The generate step is `continue-on-error: true`; enrich and fix are gated on
  `steps.generate_feeds.outcome == 'success'`. **A generation crash therefore
  skips enrichment** and still deploys the last good feed files. The fix step
  is also `continue-on-error`: it exits 1 when a feed is still invalid after
  repair, and that one feed must not block publishing the rest -- quarantine
  restores/removes it and the fix outcome opens the health issue.
- 0-byte feeds are deleted; `site.error` lines are extracted from the JSON log into
  `logs/failed_feeds.txt` and uploaded as an artifact.
- The Pages deploy retries itself the same bounded way: up to 3
  `actions/deploy-pages` attempts, each `continue-on-error` and self-capped at
  the action's own 10-minute timeout (a deploy can time out against the Pages
  API with the artifact intact, while the immediate re-run deploys), the next
  attempt gated on the previous one's failure, and a final step that fails the
  job only when all three failed — so the loop cannot run forever and the
  WebSub ping below still runs only after a deploy that succeeded.
- Index/OPML/feeds/reader are staged into `.site/` and deployed; then the WebSub
  hub is pinged for every enabled feed so readers refetch immediately.
  `generate_reader.py` runs **after** the feeds and **before** the artifact step,
  and writes `feeds/manifest.json` *into* `feeds/` so `cp -R feeds` already ships
  it. If `reader.html` is somehow absent the step warns rather than failing —
  `index.html`'s hero button would 404, which is a visible-but-minor regression,
  not a reason to block a feed deploy.

---

## 12. Tests

The suite is fully offline (no live site or TMDb dependency) and mirrors the
source layout; list the current files with `ls tests/test_*.py` rather than
trusting a hand-maintained table here (it drifted).

**The reader's own JavaScript is tested, not just grepped.**
`test_generate_reader.py` lifts `syncReadState` and `unreadFor` out of the page
and runs them under `node`, and runs the static adapter against real feed XML with
a small DOM shim, then diffs its output against the Python parser. Those two
functions are the ones that can be wrong *silently* — a bad read-state decision or
a wrong count raises nothing and just looks plausible — and a source-grep test
cannot tell you the answer is right. Node-dependent tests skip when `node` is
absent; CI's `ubuntu-latest` has it. `test_pages_gate_browser.py` drives the
gated page in a real browser (skipped when Playwright's Chromium is absent),
serving it over `http://127.0.0.1` (a secure context, like Pages): it asserts
the page is locked on arrival, the wrong password is refused, the correct password
unlocks it, the unlock survives a reload but not a new session, and that the
feeds/OPML remain public.

That still does not prove the page works in every browser. The things only a
browser can show -- a page that paints, a prompt that responds, an unlock that
survives a reload -- are covered by `tests/test_pages_gate_browser.py`, which
drives Chromium with Playwright over a local static server (a secure context,
like Pages). The reader's read-state logic remains under `node` in
`tests/test_generate_reader.py`, because that logic is pure.
`tests/test_player_page.py` does the same for the player page, over `file://`
with every network request aborted: which metadata entries become iframe
buttons and which stay ↗ links, the URL assigned to `player.src`, the shared
active state, and the manual lookup form's prefill, type toggle, submit and
refusal. Whether a site renders in a third-party frame is not something this
repo can negotiate, so the grouping is asserted as built DOM — the negative
case being that a hostile `epguides=` builds no button and a `pattern`-rejected
id builds no navigation.

```bash
PYTHONPATH=. python3 -m pytest tests/ -q
```

Enrichment tests stub the network. When changing enrichment behaviour, assert on
**idempotency** (running twice must not grow counts) — that is the property CI
depends on, since `update.yml` runs hourly and would silently accumulate
duplicate links otherwise.

---

## 13. Invariants and gotchas

These are the things that will silently corrupt output if you get them wrong.

1. **Enrichment must stay idempotent.** Guards: skip when the description
   already has an IMDb link (the `/find?` search form *or* a direct
   `/title/tt…/`), skip poster replacement when the `<img>` is already
   `image.tmdb.org`, skip when `EpGuides</b>` is present. Four "keep going"
   exceptions are one-time upgrades that converge: adding a missing ▶ Play link,
   rewriting a `/find?` href to `/title/tt…/` once the IMDb id is known,
   replacing a dead `epguides.com/search/?q=` EpGuides link (removed by the
   rewrite, so the `EpGuides</b>` guard then holds), and rewriting a ▶ Play href
   that still carries `year=` or is missing `season=`/`episode=`/`epguides=`.
   (The first and the last are the same guard on two paths: the round trip is
   taken when the link is absent, and re-taken when its spelling is stale.)
   A link block an older run published in a different order is repaired
   separately and costs no lookup: `_canonical_link_order()` runs at the top of
   the item loop, ahead of the skip and of `_lookup_link()`, so an item whose
   lookup misses or title-mismatches — both of which `continue` before any
   write — still converges in one pass. It puts the Trailer anchor directly
   above the IMDb anchor and the TMDb anchor directly below it (adjacency, not
   "anywhere below": `_attach_epguides_link()` writes to the same offset, so a
   later-resolved EpGuides link would otherwise push TMDb off the block), and
   each move collapses a duplicate to one, because a leftover on the wrong side
   would re-trigger the repair every run. Only labelled anchors are targets — a
   TMDb or Trailer link inside an article's prose is content, and the repair
   deletes what it does not keep. The repair is `_normalize_item_link_order()`
   at the element level, and `resolve_epguides_misses()` calls it after it
   attaches its own link: it runs after the main pass has already repaired the
   item, so without that call it rewrites `IMDb, EpGuides, TMDb` and undoes the
   repair on every deploy.
   Except the "absent" one for an item no lookup can resolve: it never converges,
   and is bounded instead — a cached TMDb miss (5 days) and zero writes, so the
   published bytes stay put. Because a guard freezes whatever it first saw,
   every fix to a written link needs one of these upgrades or the
   already-published items never repair themselves. Hourly CI means a broken
   guard accumulates duplicates fast.
2. **EpGuides fallback links are Google CSE URLs**, not `epguides.com` links
   (`www.google.com/cse?cx=…&q=…`). Grepping for `epguides.com` gives a false
   negative on "is this linked?". `epguides.com/search/?q=` is never one of
   them: that page ignores its `q`, so the link opens an empty search box.
   Neither is a `+`-joined guess (`epguides.com/The+Show/`) — real slugs are
   space-free CamelCase, so the guess 404s. `_attach_epguides_link()` is the
   only writer, and `fix_feeds.dedupe_epguides_links()` drops any such guess
   from a published feed (it also collapses repeats to the first canonical
   anchor), which is what removes the link the enricher used to fabricate.
3. **`allshows.txt` keys are space-stripped.** `_normalize_epguides_title()` keeps
   only `[a-z0-9]`, so the key for *The Gentlemen* is `thegentlemen`. A title
   ending in a qualifier is additionally keyed by its bare form
   (`thediplomatus` *and* `thediplomat`), which is what feeds actually ask for;
   exact keys are indexed first and can never be displaced by a bare one.
4. **Series-ness is `kind`, not `category`.** `showrss` is `category: torrents`,
   `kind: series`.
5. **Category/kind/folder are separate axes, resolved once in
   `core/profiles.py`.** Category must be a profile key and `kind` one of
   movie/series/article/release — both required in `sites.yaml`, unknown
   values fail the load. Never re-derive behaviour from the category string
   in a stage; read `site.profile`. `tests/test_profiles.py` pins all 57
   resolved profiles; a deliberate change updates that snapshot in the
   same commit. Source author/image/categories are preserved unless a
   module explicitly replaces them, and the in-vs-out gate in
   `feed-stats.json` (`author-loss`/`img-loss`) alerts when enrichment
   damages what the source supplied.
6. **The aggressive ad set must not contain content containers** — see §6.7. The
   same reasoning applies to a site's `ad_selectors` in `sites.yaml`: use class or
   id selectors, never a bare tag. Two tests enforce it
   (`test_aggressive_set_contains_no_content_containers`,
   `test_site_selectors_are_compound_not_bare_tags`).
7. **`enabled: false` removes a site everywhere**: generation, enrichment,
   fix, reader manifest/meta, index, OPML, and the WebSub ping. Enrich/fix
   reject `--site <disabled>` and skip its stale file in a full sweep; the
   publish orphan sweep then removes the feed file from `main`. First user:
   reddit-scenereleases (2026-12-19) -- `.rss` 404, robots.txt disallows
   all, and the only legitimate route (official OAuth API) needs an app
   registration the pipeline does not have. Do not scrape around robots.
   That feed returned the same day as `predb-releases` via PreDB.net's
   documented API (`json_parser: predb`): url + fallback_urls are section
   queries ALL fetched and merged (not fallback semantics), metadata only,
   info-page links, honest UA, no browser escalation; the feed file kept
   its old name for reader continuity, GUIDs are new.
8. **`patch.object` on `enrich_feeds.FEEDS_DIR` does not affect a
   `runpy.run_module` execution** — the module is re-imported fresh. To sandbox the
   orchestrator in a test, copy feeds to a tmp dir and patch there, or patch the
   module the entry point actually imports.
9. **`MAX_DESCRIPTION_LENGTH` is 50 000 chars** and is enforced in two places
   (`article_enricher` and `ad_remover.truncate_content`). Descriptions of
   1.7k–35k chars are normal.
10. **Poster size constants live in `core/feed.py` only.** `fix_feeds.py` imports
    them; editing one and not the other causes the two stages to fight.
11. **`kind`/`enhance_mode`/`title_transform` are validated in `__post_init__`** —
    a bad value fails at config load, not at enrichment time.
12. **Unknown YAML keys raise.** That is intentional; don't "fix" it by ignoring
    them.
13. **Generated output is committed only by CI.** `feeds/`, `index.html`,
    `feeds.opml`, `.env`, `logs/` are gitignored, so a local `git add .` cannot
    stage them. The `update.yml` workflow regenerates `feeds/` in place, then
    force-adds `feeds/*.xml` + `feeds.opml` and pushes them to `main`; that is
    the only path by which a feed reaches the repo.
14. **An extraction with no visible text must not be written.**
    `extract_main_content()` falls back to "clean the whole page" when its selector
    matches nothing, so an empty page yields a non-empty `<html>` shell that a
    truthiness check accepts. That used to overwrite a perfectly good RSS excerpt
    with an empty document. `MIN_BODY_TEXT = 200` guards it; a skipped item keeps
    the feed's own description and counts as `skipped`.
15. **`detail_article_selector` is for sites whose content wrapper repeats the
    title.** gabriel-ursan needs `.articol-continut` (its `<article>` wraps a
    `<header>` repeating the H1, share navs, a byline, prev/next links and the
    comment section); manafu needs `.entry` (its `.content` wrapper holds an `<h2>`
    title, byline, share buttons and a tags footer). In both cases the reader
    showed the headline twice and carried the theme chrome. Keep the class-scoped
    `nav`/`section`/`div` selectors as the fallback path; never use a bare tag.
16. **`truncate_content()` must drop everything after the cap, not just trim the one
    node that crosses it.** It used to `break` after editing a single text node, so
    a page dominated by one huge text node (a `<style>` block) stayed unbounded and
    the `MAX_DESCRIPTION_LENGTH` check rejected the item. This is what left hoinaru
    shipping 10/10 excerpts.
17. **A bot-challenge page must not be written, and `MIN_BODY_TEXT` cannot catch
    one.** A Cloudflare interstitial is a 200-OK response carrying a spinner,
    `@keyframes` and several sentences, so it clears the 200-char emptiness check
    and overwrites a good RSS excerpt with "One moment, please...".
    `article_enricher.looks_like_challenge()` refuses it and the item keeps what the
    feed already had (hoinaru 10/10, razvanbb 5/5 were fully broken this way).

    Match only high-confidence boilerplate. The obvious keywords are traps:
    security feeds publish articles *about* CAPTCHAs and Cloudflare, and malware
    families have stages called "loader". A bare `captcha`/`loader` test flags 11
    perfectly good articles (schneier, securityaffairs, thehackernews,
    malwarebytes, torrentfreak, recorder, ...). The current phrase set was
    verified against every published feed: 15 items flagged, 0 false positives.
18. **`fix_feeds.py` re-applies each site's `removals` to descriptions already in
    the feed** (`strip_configured_chrome`). It needs no network, because the
    description is already HTML, and it is the safety net for any item that
    reached the feed without passing through enrichment's module pass. Scoped to
    sites that list `removals:` — which now means every article-mode site, since
    `cosmetic-filters` is listed by every one of them.
19. **A stage that rewrites HTML must be a no-op on HTML it has already
    rewritten.** `fix_feeds` re-runs on every deploy, so a pass that shifts one
    byte changes every published feed on every deploy. Two did, and both were
    invisible without measuring:
    - `fix_poster_style` did `tag[:-2] + f" {poster_style} />"`, which strips
      `/>` but leaves the space in front of it, and `poster_style` already
      begins with a space — so **every `<img>` gained a byte per run**, on every
      feed, indefinitely.
    - `apply_modules` returned `soup.decode_contents()` even when no module
      removed anything, and re-serialising through `html.parser` re-escapes: a
      description already carrying a dozen `&amp;` layers gained another one per
      run. It now returns the input untouched when nothing fired, which is the
      common case (most items have nothing to remove).
    Both are pinned by tests. The general form: **if a stage has nothing to do,
    return its input byte for byte** — a BeautifulSoup round-trip is never free.
20. **The description stages compose; they are not individually idempotent.**
    Removing chrome changes what the poster and link passes see next, so
    `process_feed` runs the sequence to a fixed point (§7). Without that, many
    feeds moved again on the second run and "idempotent" was only true after
    two passes.
21. **A clean local run is not evidence.** The published output is the only
    evidence. Local renders are often a different page variant, and
    datacenter-blocked sites behave differently from residential IPs, so
    defects show up only in CI. Every fix in this area was confirmed against
    the deployed feed. There are no archive fallbacks left to paper over a
    datacenter block: ddosecrets was the last one, and the Wayback mirror it
    used resolved to a 2021 snapshot that looked like a healthy feed.
24. **A feed is deleted only when the source says it is gone.** The
    delete-on-failure rule removed six healthy cinema feeds in a single run --
    all six reported "Site timed out after 240s" in the same pass -- plus four
    established blogs whose "Failed to parse RSS XML" was a bot challenge served
    to the datacenter address, three of which serve valid RSS from a residential
    IP. All seven were back an hour later. `_source_is_gone()` now splits
    transient from persistent: a timeout, a refused or reset connection, a DNS
    failure, an unparseable response, a rate limit, a 5xx, or a bot wall keeps
    the last good feed; only a 404, a 410, or an explicit "removed" deletes.
    The test is deliberately one-sided -- an unrecognised failure is treated as
    transient, because being wrong that way leaves a stale feed for one run,
    while being wrong the other way deletes a healthy source. (A literal
    "N consecutive failures" counter is not an option here: CI checks out a
    fresh tree every run, so there is no cross-run state to count in.)

    That one-sidedness has a matching hole, and it needs closing in the same
    breath: a source that is dead *and* answers with a 5xx or a timeout would
    otherwise be kept forever, because the staleness check only runs on a
    successful generation. The published file is the only clock available —
    `_published_age_days()` reads the newest `pubDate` out of the feed already
    on disk, and a feed whose newest item is past the 90-day threshold is
    dropped as `site.feed_stale` even on a transient failure. A feed that is
    merely hours old survives a timeout, which is the case that matters. "No
    dates" still reads as unknown, never as infinite, for the reason in 26.
25. **A feed whose source is gone is deleted, never carried over.**
    There are no restore paths: `scripts/restore_published_feeds.py` is gone, and
    after the retry pass `_drop_failed_feed()` unlinks the feed file. No
    placeholder feed is written either. A source that is gone is gone — a 404, a
    410, an explicit "removed" — and the copy on disk cannot become live again.

    A preserved feed is actively misleading. It keeps serving items from a site
    that has since gone down, changed, or started answering with a bot challenge,
    and the reader cannot tell the difference — that is exactly how hoinaru and
    razvanbb shipped 15 Cloudflare interstitials that looked like healthy feeds.
    That is also why the transient carve-out in 24 is bounded rather than
    open-ended: a site that keeps its feed on a transient failure is dropped once
    the feed it is keeping is itself past the 90-day threshold, so the source can
    neither be deleted on one bad run nor preserved forever.

    The retry pass is what keeps this from being destructive: a transient blip
    must not cost a feed, and the first pass deliberately runs several sites
    concurrently behind one proxy, so some failures are races rather than outages.
    Retry **once**, then classify — delete the source that is gone, keep the last
    good feed for one that only looked transient (invariant 24). Do not re-add a
    placeholder: a stale "(unavailable)" file is indistinguishable from a live
    one to a reader, and `generate_index.py` already handles a missing file
    correctly.

    A second removal rule covers feeds that generate fine but are dead: newest
    item older than 90 days. It is gated on the feed actually carrying dates,
    because the streaming feeds carry none and a naive check would
    delete all of them (invariant 21).
14. **The two reader gutters have opposite drag signs** (§9): sidebar `dir: +1`,
    panel `dir: -1`. Do not "simplify" them to one sign — that made the panel
    handle run ~300 px away from the cursor.
28. **A duplicated key in `sites.yaml` is a behaviour change, not a typo.**
    `yaml.safe_load` keeps the last of two identical keys and reports nothing.
    Six entries carried a second `removals:` block stranded at the end, which
    silently overrode the first — so `dedupe-images`, `head-meta`,
    `theme-icons` and `subscribe-forms` were not running for six sites, with
    nothing in the logs. `load_config` now refuses a mapping with a repeated key
    and names the file and line. When editing `sites.yaml`, never append a
    second block for a key that already exists; add to the first.

29. **Rank an extraction candidate by what it yields, not by its size.**
    `extract_main_content` used `soup.select(selector)[0]`, which is only right
    when a page has one candidate. hackread has 13 `<article>` tags (sidebar
    cards of ~290 chars) and a `.entry-content` with the actual 3,833-char
    article; the card won and every item stayed a 68-char excerpt. The same
    trap exists in the other direction, twice: ranking on the raw subtree
    picked apador-ch's theme wrapper on the strength of a "Citeste si"
    block, and ranking on the *truncated* subtree made the identical choice —
    because the ad selectors then deleted the article out of it, leaving 464
    chars of related posts where 8,795 of article had been. A candidate is
    scored on the result of the whole pipeline (ad selectors applied, footer
    cut, visible prose counted), against a `copy.copy` so probing does not
    consume the winner. Verify changes here with
    `scripts/compare_extraction.py`, which reports the per-item direction
    across every article feed rather than an aggregate.

30. **A bot-challenge detector must match markup, not just prose.**
    `looks_like_challenge` was built from Cloudflare and JS-gate phrasing and
    missed The Register's interstitial — a `<title>Are we human?</title>` beside
    a `<div class="wicketkeeper">` — so 25 of its 30 items were published as
    1.2 KB of robot check. The distinctive words of a challenge page are
    already in the phrase list; what identifies a *new* one is usually its
    structure. Match on that. Sweep the published feeds for descriptions that
    are nearly all markup and almost no prose whenever a feed's character count
    moves in the wrong direction: the challenge markup genuinely *was* the
    description, at a plausible size, so no count in the pipeline reports it.

31. **Do not add a headless-browser re-fetch to article enrichment.** Tried,
    measured, removed. nakedsecurity (`www.sophos.com`) serves 711 KB of shell
    and no server-rendered body, so its items came out as 45-151 characters of
    navigation menu — above `MIN_BODY_TEXT`, so the guard blessed it. The
    obvious fix is to re-fetch through Playwright when the response has no
    article container in it. It does not work here: the Akamai CDN in front of
    `www.sophos.com` answers a browser's HTTP/2 preface with
    `ERR_HTTP2_PROTOCOL_ERROR`, and forcing HTTP/1.1 turns that into a 45-second
    navigation timeout. The item stays a stub.

    Worse, the "does this page have an article container" test has no
    false-positive-free form available here. Ten of the thirty-nine article
    feeds trip it — including `amar-de-zi`, `buletin-de-bucuresti` and `b365`,
    which already extract 150k-194k characters correctly. Firing a browser at
    those costs minutes per run to replace good extractions with DOM-rendered
    ones, and a browser launch per item is exactly the kind of cost that turns
    a 20-minute run into an hour.

    The extraction fix (invariant 29) is what actually fixed the reported "not
    full articles" items: thehackernews 11,791 -> 193,411 characters, hackread
    1,301 -> 59,031. nakedsecurity is upstream-blocked; leave its excerpt in
    place, which is what `MIN_BODY_TEXT` is for.

32. **A size cap is a bound, never a gate on publishing.** `MAX_DESCRIPTION_LENGTH`
    was checked as a *condition* of writing the body, so a body that finished 21
    bytes over was discarded whole: `buletin-de-bucuresti` measured 50,021 bytes
    carrying 48,493 characters of article, and all ten of its items shipped as
    their site excerpt with a bare `skipped` in the log. Three separate mistakes
    stacked, and all three had to be fixed before the item survived —
    - the transforms that run *after* the cap (`remove_ads_and_boilerplate`, the
      removal modules) both add and remove bytes, so the cap has to be applied
      again at the end;
    - `truncate_content` bounds visible *text* while the gate compared *string
      length*, and markup is the difference — a text-bounded body came back at
      50,005 bytes. `_cap_output` bounds the output, cutting at the last `<`;
    - the cap was applied to `cleaned_html`, but what the reader loads is the
      assembled description, and the featured image is prepended after. Capping
      the body and then declaring the item in-bounds measures the wrong string.

    Whenever a cap exists, ask what it is protecting and make the code obey it
    by *changing* the value, not by refusing to use it.

33. **A swallowed `TypeError` presents as a network fault.** `_fetch_article_page`
    did `await httpx.get(...)`; `httpx.get` is synchronous, so awaiting its
    Response raised `TypeError`, and the surrounding `except Exception` turned
    that into "fetch failed". Every call without a shared client returned None
    and reported an error that never happened. The enrich loop always passes a
    client, so CI never showed it — it surfaced only from a harness calling the
    function directly. A bare `except Exception` around a network call hides
    programming errors as well as network ones; when a fetch "fails" with no
    exception detail, check the exception type before believing it.

34. **Read the per-feed numbers, not the aggregate.** `ON-EXCERPT=162` is one
    number describing nine unrelated causes. Sorted per feed it separated them
    at a glance: a feed with no `(fetch)`/`(wall)` marker was failing
    *after* a successful fetch, which is a different bug entirely and the one
    worth having found. The same column now names the blocked feeds and whether
    a proxy is configured, because 108 items once vanished into per-feed
    counters with nothing to say the CI address was the problem.

35. **A rule that needs previous state is inert if nothing supplies it.**
    Two protections here depended on a feed file already existing:
    "a transient failure keeps the last good feed" and `_published_age_days()`,
    the valve that drops a source which is dead *and* answers 5xx. When
    `feeds/*.xml` was gitignored *and* uncommitted, every CI run started from an
    empty directory, so both were correct locally and inert in production —
    there was nothing to keep and the age always read `None`. Five healthy feeds
    were deleted in one run for `Failed to parse RSS XML` and
    `ERR_CONNECTION_REFUSED`, the two canonical transient errors the rule exists
    to survive.

    Seeding `feeds/` from the deployed copy was the first fix. It has since been
    replaced by the commit-back model: the feeds are committed to `main`, so a
    checkout now carries the previous run's copies and the rule has state to
    read. `update.yml` regenerates in place (no wipe), so the transient
    carry-forward and the stale-age valve are live in CI: a source that fails
    transiently keeps its last published copy, and one that stays stale past the
    age valve is dropped. The engine behaviour is also pinned by
    `TestSeededFeedsSurviveTransientFailures`, which seeds the directory
    directly.

    When adding a rule that consults previous state, check that the state
    actually arrives at the point the rule runs — not only on a machine that has
    run twice.

36. **What an item that needs a proxy actually is.** Measured
    from the run log once page-fetch failures started naming themselves, rather
    than inferred:

    | feed | items | what the server does |
    |---|---|---|
    | `ghacks` | 30 | `HTTP 403` |
    | `doublepulsar` | 10 | `HTTP 403` |
    | `hackread` | 10 | `HTTP 403` — pages *and* `wp-json`/`rest_route` |
    | `amar-de-zi` (`petreanu.ro`) | 19 | accepts the connection, then disconnects without a response |
    | `ministerul-educatiei` (`edu.ro`) | 10 | connect timeout |
    | `rapid7` | 1 | `HTTP 404`, transient and self-resolving |

    Three routes were tried and measured, and none of them works:

    - **A free proxy.** 400 public proxies tested. 22 reached hackread (5.5%);
      **0 of 10** reached ghacks, doublepulsar or naked-security; 1 of 10
      reached amar-de-zi and edu.ro. Stability disqualified it anyway — 3 of 6
      working proxies failed intermittently on *identical* repeated requests,
      which in an hourly job flaps the feed set rather than fixing it. Routing a
      production pipeline through a stranger's machine for a 5.5% hit rate is not
      a trade worth making.
    - **The site's own WordPress API.** `hackread.com/wp-json/wp/v2/posts`
      answers a residential address with 15,538 characters of the article, and
      GitHub's runner with `HTTP 403`. The block is on the address, not the route,
      so the API is refused exactly as the page is. Shipped, measured, reverted.
    - **Connection-level workarounds.** A fresh client per request,
      `Connection: close`, and one retry all change nothing — the server
      accepts the TCP connection and then drops it, which is a block wearing a
      protocol error.

    `RSS_GENERATOR_PROXY_URL` is the only remaining lever, and it is not set.
    Do not re-attempt the other three without new evidence.

    Update (2026-12-17): hackread, amar-de-zi and ministerul-educatiei now
    enrich normally; `start-up` joined the blocked list (20/20 article
    fetches 403). Sites measured as fully blocked carry `excerpt_only: true`
    in `config/sites.yaml` (currently `doublepulsar`, `ghacks`, `start-up`):
    article enrichment skips the fetch entirely, keeps the site excerpt, and
    reports the items as `excerpt-only by config` instead of ON-EXCERPT fetch
    failures — same published output, no 60 doomed requests or warning flood
    per run. The flag is bypassed when `RSS_GENERATOR_PROXY_URL` is set,
    since the fetch then leaves from the proxy's address; remove the flag if
    a site stops refusing the CI address.

    Update (2026-12-19): the flag split by reason into `body:` (§6.6).
    `doublepulsar` and `ghacks` are `body: syndicated` — their source feeds
    already carry full text, so the fetch is skipped because it is
    unnecessary, not because it is refused, and a proxy does not re-enable
    it. `start-up` alone is `body: excerpt` (the legacy `excerpt_only: true`
    spelling still loads as that), bypassed by a proxy as before.

37. **An item carries one description, never two.** `process_feed` visits
    `description` and `content:encoded` in one loop, and its "item has neither"
    fallback named a `<description>`. On the second iteration the second tag was
    still missing, so the fallback fired again and created a *second*
    `<description>` rather than the `<content:encoded>` being visited. The
    generator emits **no** description for r/SceneReleases items (0 of 25), so
    every one of them took that path and 21 ended up with two.

    The damage was invisible in the feed and obvious in a reader. `fix_feeds`
    reaches only the first with `item.find()`, so it downscales and styles that
    one and leaves the duplicate with a raw `w500` poster. Aggregators disagree
    about which description to render, so the same item showed a 300px poster in
    one and a 500px one in another — reported as "inconsistent poster sizes",
    and it was the only feed in the set with mixed poster widths.

    Fixed at the source (resolve the elements *first*, and fall back only when
    the item has neither) **and** in `fix_feeds`, which now collapses duplicate
    descriptions, keeping the fullest. The second half is not redundant: an item
    whose description already carries the site's own pair plus one the enricher
    writes still has two, and the cleanup runs within the same pass regardless of
    what a previous run published. After: every poster image across the poster
    feeds carried one width, and none was missing a `width` attribute.

    The general form: **`find()` reaching one element is not the same as there
    being one element.** A loop over alternative field names needs a fallback
    that fires once, not once per missing name.

26. **A stale feed must be judged only when it carries dates.**
    The streaming listings write no `pubDate`
    at all; their only date signal is a release year in the title, which says
    nothing about when the listing was updated. `_staleness_days()` returns
    `None` for them and they are never removed, because "no date" is missing
    evidence, not evidence of age.

    Check the source before treating a feed as dead. A feed that has gone quiet
    because its selector broke looks identical to one whose site is gone, and
    deleting it hides a regression. Blogspot's feed-level `<updated>` is also a
    trap: it moves whenever the feed is edited, so read the *entry* dates, not
    the first `<updated>` in the document.

    **Reachable is not the same as useful, but do not over-read it.** A source
    can be up, healthy and simply quiet for two months: vedem-just is a solo
    legal-news blog whose last article was 2026-07-26, and doublepulsar's was
    2026-07-30. Both were deleted at the original 30-day threshold and the
    index showed them as "Not available" for sites that were plainly alive. The
    threshold is now 90 days precisely because a small blog that posts when it
    has news is not broken. Three months of silence on a source we can still
    fetch and parse is the real signal.
15. **Most `scripts/*.py` need `PYTHONPATH=.`** (or `python -m scripts.<name>`).
    Running `python scripts/foo.py` puts `scripts/` on `sys.path` instead of the
    repo root, so `from core.… import` dies with `ModuleNotFoundError: No module
    named 'core'`. `scripts/generate_feeds.py` is the exception — it fixes
    `sys.path` itself — and the Dockerfile `CMD` uses the module form.
27. **A read mark belongs to an item, not to a build** (§9.1). Two consequences
    that are easy to get backwards:
    - **A backend that cannot stamp a build must not fake one.** The local token
      is `mtime_ns-size`; on Pages every feed is rewritten hourly, so reusing it
      would clear every read mark the reader has, hourly. An absent `token` means
      "keep", and `guids` make pruning exact instead.
    - **Sidebar counts are per reader.** A TOC `unread_count` is a *build-time*
      number computed by something that has never seen you. Rendering it as your
      unread count is not a rounding error — it is a constant lie (the sidebar
      showing the same "N unread" with everything read), and it survives every
      fix applied to the read set. Count against `guids`, or count from the
      loaded items.

    The same "wrong number, no crash" failure mode is why these two need tests
    that read values, not tests that grep the source.

38. **A client-side gate is a speed bump; it is not access control.** GitHub Pages
    serves static bytes, so there is no way to ask for a password at the request
    level. The gate in `scripts/pages_gate.py` hides `index.html` and `reader.html`
    with a client-side check, but the page bytes are public: anyone who reads the
    response can defeat the prompt. What must stay public on purpose: `feeds/*.xml`
    and `feeds.opml` (an RSS reader cannot answer a password prompt). The repository
    carries a PBKDF2-HMAC-SHA256 verifier (salt + 600 000 iterations) in
    `config/pages-gate.json`; the password itself lives only in the gitignored
    `.pages_pass.txt`. The generators inject the gate (never by hand), because the
    pages are rebuilt by CI every hour and a hand edit would vanish. The local
    reader is not gated (localhost, not public), and the verifier is public by
    definition since it ships inside the gated pages; the salt+slow derivation are
    what make that publishable. See §9.2 for the full rationale.


39. **Description is the summary, content:encoded is the body.** Every
    stage that writes an item ends with `core.feed.finalise_item()`: the
    full HTML lives only in `content:encoded`, `description` is a plain
    summary derived from it, and the poster is mirrored as
    `media:thumbnail`/`media:content` (never `<enclosure>` -- podcast
    clients would download it). Guards that ask "does this item already
    carry X" must read the body (`_item_body()`), not `description`: the
    summary carries none of the marker classes, so a guard reading it
    fires again every run and the item never settles. Transforms write
    the body element only, for the same reason. `pubDate` on
    streaming/torrent feeds is first-seen (persisted through the
    previously published feed file in `generate_rss` plus the
    first-seen tombstone store `feeds/first-seen.json`,
    `core/first_seen.py`: hashed guid/link -> stamp, 30-day retention,
    tracked like `feed-stats.json` so `git add -u feeds` publishes it;
    an item that fell out of the feed and returns keeps its original
    `pubDate` instead of reappearing unread); the air/release
    date is `dc:date` plus the body line, and must never be rebuilt
    from `pubDate`.

40. **The body-cache stamp is state, and its states are not interchangeable.**
    `cached` (fetched, fingerprint + fetch time recorded), `reused`
    (generation carried it forward unchanged; enrichment must not fetch),
    `refresh` (carried as fallback; enrichment fetches and keeps the carried
    body on failure), `fetch` (no usable body; retry next run). Collapsing
    `fetch` into `cached` freezes an excerpt stub for the 7-day TTL;
    collapsing `reused` into `cached` makes every hourly run refetch
    everything, which is the defect the cache exists to remove. The
    carry-forward reads `content:encoded`, never `description` (39), and a
    pre-stamp body is only inferred enriched when it is plainly longer than
    the excerpt it replaced — a stub stays fetchable. Syndicated/excerpt
    feeds carry no stamp and always publish the fresh source body.

41. **`body: syndicated` is not `body: excerpt` with a nicer name.** Syndicated
    means the publisher already sent the full text: no fetch at any address,
    proxy included, and the body still passes removals + sanitiser. Excerpt
    means the fetch is refused from this network: a proxy re-enables it.
    Detection (`core/feed_quality.detect_syndicated`) is a suggestion for a
    human to put in config, never an auto-applied switch — a feed that
    truncates its `content:encoded` next month must fail visibly in the
    quality stats, not silently change mode.

42. **`feeds/feed-stats.json` publishes because it is tracked.** The enrich
    step rewrites it, the publish step's existing `git add -u feeds` stages
    the modification, and `cp -R feeds` ships it to Pages. Delete the
    committed file and the stats silently stop publishing (an untracked
    file in `feeds/` is not added) while everything stays green. Alerts are
    computed at write time against the previous entry and embedded, because
    the health summary runs after the previous copy is overwritten; stats
    older than three hours are ignored there so a skipped enrich cannot
    reopen the health issue with last run's regressions.

43. **Mirror feeds publish once, from the primary, until it degrades**
    (§5.10). Never enable a `backup_site` entry to "check it still
    works" — that republishes the duplicate feed the pairing removed
    and its old file returns to the OPML. To probe a backup, generate
    the primary with the primary host unreachable, or read
    `source_site` in `feed-stats.json` after a failover. Identity
    GUIDs are load-bearing: deriving them from the link again would
    make every failover reappear unread.

---

## 14. Adding or changing a site

1. Edit `config/sites.yaml` (see `PROJECT.md` for selector discovery techniques).
2. `PYTHONPATH=. python3 -m core.cli generate --site <name>` to test one feed.
3. `PYTHONPATH=. python3 scripts/enrich_feeds.py` to check enrichment.
4. `PYTHONPATH=. python3 scripts/fix_feeds.py` and `generate_index.py`.
5. `PYTHONPATH=. python3 -m pytest tests/ -q` and `python3 -m ruff check .`.

If you introduce a **new category**, add a profile row to `core/profiles.py` first (gotcha 5); onboarding prompts only for known categories and derives `kind` from the profile.
If you add a site whose feed duplicates another, verify the overlap against real
generated output before setting `enabled: false` — check which feed is the
*superset* and keep that one.
