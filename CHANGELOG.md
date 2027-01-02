# [2027-01-02] - Player Setup on the EpGuides line

- **Setup now ends the metadata row**, on the same line as EpGuides
  and the title links, with a peach fill slightly different from the
  quiet links beside it; its panel still opens upward. In the player
  app it stays hidden, as before.
- **IMDb and Trailer stay new-tab links.** Re-tested for framing:
  IMDb's bot challenge cannot complete inside a frame and the
  Trailer button is a YouTube search page, which YouTube refuses to
  frame (`x-frame-options: SAMEORIGIN`); only a specific video's
  `/embed/` address frames, and the player has no video id to build
  one from.

# [2027-01-02] - Player episode buttons coloured, Setup to footer

- **Previous/Next episode buttons now stand out.** Previous is
  Catppuccin blue and Next green, both bold with dark text, in the
  top bar; a disabled step at a season start/end drops the colour.
- **Setup moved out of the top bar** to a quiet button in the page
  footer (it is used once: theme picker and userscript links); its
  panel opens upward from there. Episode stepping is now the
  top bar's only action.

# [2027-01-01] - Feed-quality fixture calendar fix

- **Feed-quality test items are now dated relative to now.** The
  shared fixture hardcoded 2026-12-18; on 2027-01-01 that crossed
  the 14-day stale threshold, so the stats test saw a `stale` alert
  where it asserted none and the publish workflow's test step
  failed twice before generation ran (run 53112989407). Same
  calendar-bomb class as the first-seen fix below. No production
  code changed.

# [2027-01-01] - Publish test calendar fix

- **First-seen pubDate test no longer hardcodes the release year.**
  The fixture used a fixed 2027-10-31 release date and asserted
  "2027" was absent from the first-seen pubDate; on 2027-01-01 the
  first-seen stamp itself fell in 2027, so the publish workflow's
  test step failed twice and generation never ran (run
  53064067580). The release date is now relative (now + 400 days),
  like the other age-dependent fixtures. No production code changed.

# [2026-12-31] - Reader updated-feeds toggle

- **Sidebar shows only updated feeds by default.** An All/Updated
  toggle at the top of the reader sidebar (Inoreader-style) switches
  between every feed and only feeds with unread; Updated is the
  default, the choice is sticky, and the Options checkbox stays in
  sync. The open feed/folder never vanishes from the tree.
- **Bottom Options button removed** — Options lives on the sidebar
  rail gear (and the mobile bottom nav). Clicking outside the
  Options window now closes it.

# [2026-12-31] - start-up full-text retry

- **start-up flipped from `body: excerpt` to `body: article`.** Its
  article pages 403'd the CI address on 2026-12-17, so the feed
  published only the site excerpt (all 20 items excerpt-only). This
  retests CI egress on the next publish: if the bot wall has lifted,
  items enrich to full text and `kept_excerpt` in `feed-stats.json`
  falls to 0; if it has not, enrichment keeps the cleaned excerpt
  (no worse output) and the remaining options are a proxy
  (`RSS_GENERATOR_PROXY_URL`), an allowlist request, or flipping
  back. GUIDs unchanged.

# [2026-12-30] - Password gate re-enabled

- **Password gate back on index and reader.** Restored the client-side
  gate removed 2026-12-20 (PR #125): `scripts/pages_gate.py` injects
  the lock screen into the generated `index.html` and published
  `reader.html` (same verifier in `config/pages-gate.json`, so the
  previous password works again). Feeds, OPML and manifest stay
  public, as before; the gate is client-side only.

# [2026-12-29] - PreDB Episodes cap widened

- **PreDB Episodes cap 90 → 200.** After the exact-section fix the
  feed flowed again but sat at cap 90/90 with only a 12.9h window
  (~7 episodes/hour burst inflow), so a ~16h publish gap plus
  reader polling lag could push items out before they were seen.
  The five section queries return ~303 distinct episodes, so the
  fetch window does not bind and cap 200 keeps ~28h even at burst
  rate. Movies stay at 90 (below cap). Expect a one-time backfill
  of ~110 older episodes as unread on first publish.

# [2026-12-29] - Player episode nav and false error overlay

- **Previous/Next episode moved to the top bar**, on the same line as
  Setup (short labels on phones; no more fixed bottom bar covering
  the deck).
- **False "did not load" overlay fixed.** An embed can be playing
  while its document is still loading past the 15s timeout (VidFast
  after Next episode), and the timeout error — plus the
  "?tmdb=ID" parameter hint — stayed over the video. The load
  handler is now attached before `src` is set and retracts the
  error whenever the frame load fires; the hint only shows for
  parameter errors, not load timeouts.

# [2026-12-28] - PreDB exact TV sections

- **PreDB episodes unfreeze: exact section names.** Live probing
  2026-12-28 showed section matching is exact: `section=TV-WEB-HD`
  (added earlier today) returns 0 rows, `TV-HD` is stale since
  2026-10-13 and `TV-X264` is a trickle. Both PreDB feeds now query
  `TV-WEB-HD-X264`, `TV-WEB-HD-X265` and `TV-HD-X264` (all fresh
  same-day) alongside `TV-X264`; a test pins the exact names and
  forbids the empty prefix query. Expect a one-time backfill of
  fresh episodes displacing the 2026-12-24 dump.

# [2026-12-28] - Frozen-feed failsafe

- **A silently frozen streaming feed now fails the run.** PreDB
  episodes froze on 2026-12-24 while generation kept succeeding;
  the only signal was a summary-only omission-risk line. A streaming
  feed at/near cap inside a <24h window whose newest item is >2 days
  old now escalates to a `frozen` alert: it opens the health issue
  and `ci_feed_summary.py fail-if-frozen` exits 1 for a separate
  workflow failsafe job (patch handed over; the GitHub App cannot
  push workflow files), turning the run red after publish without
  blocking feeds or Pages. Quiet blogs/uncapped listings unaffected.

# [2026-12-28] - PreDB episodes unfrozen

- **Added the missing PreDB TV-WEB-HD section to both PreDB feeds.**
  Episodes froze on 2026-12-24 because current scene TV pres land
  in TV-WEB-HD-X264/X265, which neither TV-X264 nor TV-HD matched.
  Both sites now also query `section=TV-WEB-HD`; GUIDs unchanged,
  expect a one-time backfill displacing the Dec 24 dump.

# [2026-12-26] - Hardcoded test-date audit

- **Audited remaining hardcoded fixture dates after the publish
  date bomb.** The merge-listing engine test still used fixed
  Dec 2026 dates and would have crossed the 90-day stale-feed
  threshold in Mar 2027; it now uses relative dates. Other fixed
  dates are parser/format fixtures or explicitly injected `now`
  values, not compared against the wall clock. The separate
  Tests run 51927932194 on the #151 merge commit failed while
  the publish workflow's tests passed on the same SHA and the
  full suite passes locally, consistent with a flaky browser
  test rather than a date bomb. No production code changed.

# [2026-12-26] - Publish test-step date bomb defused

- **The hourly publish stopped on 2026-12-26 because two engine
  tests failed, not because feed fetching broke.** Their WordPress
  fallback fixtures hardcoded `date_gmt` 2026-09-26; once that date
  crossed the engine's 90-day stale-feed threshold, the engine
  correctly dropped the fixture feed as stale and the tests found
  no output file. The fixtures now date their item one day before
  the run, so the fallback path is exercised at any calendar date.
  No production code changed.

# [2026-12-24] - FilmeHD Movies omission window widened

- **FilmeHD Movies no longer risks dropping items between
  publishes.** Cap 24 on one listing page spanned 15.8h on
  2026-12-24, shorter than observed publish gaps plus reader
  polling lag. `filmehd-movies` and its backup
  `serialeonline-movies` now fetch 3 pages with cap 72 (the
  fsonline shape), roughly tripling the window; GUIDs unchanged.
  Pagination is first exercised by the CI publish. Retain-previous
  now also covers paged mirror feeds: if pagination yields no
  distinct items in production, the window accumulates from the
  primary's previous publish instead of resetting to page 1,
  deduped by identity GUID since the same item's link differs by
  host.

# [2026-12-24] - PNG action buttons shrunk for Inoreader

- **Play/Trailer/secondary buttons no longer render huge in
  Inoreader's Android app.** It ignores the `width`/`height`
  attributes and rendered the 2x PNGs at intrinsic size, full-width
  (verified on device 2026-12-24). The assets are now exactly 1x
  display size (Play 180x64, Trailer 170x52, Magnet 130x39, IMDb
  112x40, TMDb 120x40, EpGuides 154x40) and the markup also carries
  inline `style="width:…px;height:…px"` as a second guard; exact
  `alt` labels unchanged. Existing items restyle in place on the
  next publish; GUIDs unchanged.

# [2026-12-24] - Feed items wrap and autosize on phone screens

- **Scene-release titles no longer force horizontal scrolling in
  Inoreader.** A dotted release name is one long token with no legal
  line-break point, so the title ran off the right edge and the whole
  item panned sideways. Long dotted tokens now carry an invisible
  zero-width space after each dot (title and poster alt; GUIDs
  unchanged, idempotent), existing items convert on the next publish.
  Posters are responsive: `width:min(260px,100%);max-width:100%`
  (was a fixed 300px with no max-width), so they cap at 260px and can
  never overflow a narrower reader; article featured images get
  `max-width:min(300px,100%)`. Generated meta/air-date paragraphs
  carry `overflow-wrap:anywhere`.

# [2026-12-24] - Scene Releases split into PreDB Movies / PreDB Episodes

- **Movies and episodes no longer compete for one cap.** The combined
  `predb-releases` feed (44 movies / 46 episodes in its 90 slots on
  2026-12-24, so a season dump pushed movies out) is replaced by
  `predb-movies.xml` ("PreDB Movies", kind movie) and
  `predb-episodes.xml` ("PreDB Episodes", kind series), cap 90 each,
  same Torrents folder; OPML goes 53 → 54 feeds. Both fetch all PreDB
  sections and filter by kind before dedupe/cap (TV = TV-* section or
  Sxx(Eyy) marker, so x265 TV packs and date-based specials land
  correctly), and the declared kind forces the right TMDb index.
  GUIDs unchanged; the old file is removed by the publish orphan
  sweep, web-reader marks migrate to the movies side, and the reader
  subscription moves via OPML (items arrive unread once).

# [2026-12-24] - Repeated boilerplate stripped across six feeds

- **Donation cards, related-article cards and product/book/affiliate
  promos no longer repeat in every item.** pressone's donation
  blockquote (10/10 items) and classless related-article cards,
  snoop's donation aside (7/10, `donation-cta` now wired there),
  hackingpassion's Hacking Book promo (5/10, Sources list kept),
  malwarebytes' Scam Guard / Personal Data Remover / SCAN NOW tails,
  and digital-citizen's "Vezi prețul: Cumpără" affiliate block
  (13/20, new `affiliate-price` module) are removed by whole-block
  anchored patterns; gabriel-ursan editions also lose the repeated
  "Nu e sfat de investiții" disclaimer (93 copies) and the
  "Ne vedem mâine…" sign-off. Verified against the published feeds:
  every marker count goes to zero, idempotent, GUIDs unchanged;
  existing items clean in place on the next publish.

# [2026-12-24] - Gabriel Ursan closing boilerplate stripped

- **The "Cafeaua cu știri" newsletter pitch and AI disclaimer no
  longer close every edition** (31/31 editions carried them), and
  the regular articles' YouTube-subscribe line plus "Textul de mai
  sus este scris cu ajutorul AI" tail go too (7/7 articles). The
  `boilerplate` removal module matches the exact closing blocks --
  both disclaimer endings, before and after the 2026-12-01 wording
  change -- whole-block anchored and tail-guarded, so an edition
  discussing newsletters in prose keeps that prose. Existing items
  clean in place on the next publish; GUIDs unchanged.

# [2026-12-24] - YouTube embeds are thumbnail links

- **YouTube Error 153 in Inoreader fixed at the source.** The
  sanitiser's forced iframe sandbox (no `allow-same-origin`, by
  design) gives the frame an opaque origin, so YouTube receives no
  usable Referer and refuses to play. YouTube embed iframes -- and
  gabriel-ursan's `data-incorporare` lazy placeholders -- now publish
  as a thumbnail linking to the watch page, which works in
  Inoreader, the web reader and the native app. Existing items
  convert in place on the next publish; GUIDs unchanged. Other
  embeds keep the sandbox.

# [2026-12-23] - HydraHD window accumulates across publishes

- **hydrahd-movies was still one listing page** (24 items, ~16.6h)
  after two publishes exercising the `?page=N` fallback: neither
  pagination shape yields distinct items for that site in
  production, while fsonline paginates to its 72 cap. A paged feed
  below cap now retains previous-publish items that have fallen
  off page 1 (fresh items win duplicates by link/GUID; retained
  items keep enriched body, GUID and pubDate), so the window
  accumulates across publishes up to the cap instead of resetting
  to one page every run. Retention runs only after the fresh
  listing passes min-items/staleness checks and never at cap, so
  working pagination is untouched and a stub/dead source is not
  masked. GUIDs unchanged; the retained window proves itself as
  the item count climbs past 24 on subsequent publishes.

# [2026-12-23] - PNG action buttons

- **Play/Trailer and the secondary Magnet/IMDb/TMDb/EpGuides buttons are
  hosted PNGs now.** Inoreader strips inline CSS backgrounds, and the
  table-cell `bgcolor` fallback rendered coloured but jagged/overlapping
  in its mobile app. Each button is an image with the exact label as
  `alt` text, so claiming and native-reader extraction keep working.
  The PNGs ride as base64 text in `scripts/button_assets.py` (never
  committed as binary) and `generate_reader` writes them under
  `feeds/buttons/` at publish time, the `feeds/reader-pwa/` pattern, so
  they deploy with `feeds/` and no workflow change. Existing items
  convert in place on the next publish; GUIDs unchanged.

# [2026-12-23] - HydraHD pagination actually widens the window

- **hydrahd-movies was still publishing one listing page** (24 items,
  ~16.6h window) in every run after the 2026-12-22 widening to
  cap 72 / 3 pages: the WordPress `/page/N/` shape yields no distinct
  items on that site, the duplicates were deduped downstream, and
  nothing logged the loss -- while fsonline, a real WordPress
  listing, paginates to 72 items as intended. Extra-page fetching
  now tries `/page/N/` then `?page=N`, accepts only a page carrying
  links not already seen, prefers the winning shape for the next
  page, and logs `site.pages_degraded` naming every URL tried when
  no shape yields a distinct item. The omission-risk alert also
  fires below cap when a `pages > 1` feed publishes a short window,
  so this degradation class is visible in feed-stats instead of
  only in the item count. GUIDs unchanged; older items re-enter
  once on the first publish where pagination lands.

# [2026-12-23] - Player theme selection moved under Setup

- **The player's theme picker now lives inside the Setup panel**
  instead of the top bar, decluttering the header; the "Theme" label
  is visible there. The stored choice (`rss-player-theme`) and the
  pre-paint application are unchanged. Note the Android/Fire TV app
  hides the Setup box, so theme selection is no longer reachable
  in-app until that injection is narrowed.

# [2026-12-23] - One single poster per feed item

- **Streaming items no longer ship three images** (poster +
  backdrop/episode-still banner + an "Attachments" duplicate of the
  poster): 723 of 1,208 published items showed exactly three. The
  enricher stops inserting backdrop/still banners, `finalise_item`
  strips banners older publishes still carry (classed, or classless
  TMDb image with a backdrop/still alt -- the sanitiser ate the
  class), and `media:content` is dropped whenever the body already
  shows an image. `media:thumbnail` stays for card/list views, and
  body-imageless items keep `media:content` as their sole image.
  Blog article images are untouched; existing items clean up in
  place on the next publish, GUIDs unchanged.

# [2026-12-23] - Coloured action buttons in Inoreader

- **Play/Trailer and the secondary Magnet/IMDb/TMDb/EpGuides buttons
  now render coloured in Inoreader**, which strips/overrides inline CSS
  backgrounds on anchors. Each button is an email-style table cell whose
  presentational `bgcolor` attribute carries the Catppuccin pastel, with
  the inline styles kept for readers that honour them; anchor labels are
  unchanged, so existing items convert in place on the next publish and
  GUIDs do not move. The sanitiser allowlists hex-only `bgcolor` on
  table cells and the generated `feed-links` class on the button table.
# [2026-12-23] - Stale "No summary was provided" line removed

- **Items with a synopsis no longer also say "No summary was provided
  by the source."** The empty-body fallback fired at generate time,
  before enrichment added synopsis/meta/Play, and was never retracted
  (452 of 1,208 published items carried it, 438 of them wrongly).
  `finalise_item` now strips the fallback -- classed or classless, as
  older publishes shipped it -- whenever the item carries real
  content, and only a still-truly-empty body keeps the line. The
  `feed-fallback` class is allowlisted in the sanitiser so the marker
  survives publishing. Existing items clean up in place on the next
  publish; GUIDs unchanged.

# [2026-12-23] - Gabriel Ursan "Cafeaua cu știri" editions merged into the feed

- **gabriel-ursan.xml now includes the daily "Cafeaua cu știri"
  editions.** The blog's native feed excludes that category (9 regular
  articles, zero editions; no category feed exists) and roughly two
  of three recent articles never reached the feed. New
  `merge_listing_urls` config fetches the category archive (4 pages,
  ~20 editions) every run and merges it into the native feed,
  deduped by link so existing GUIDs are unchanged; a dead archive
  fails the site (keep-last-good) instead of silently dropping the
  category. Cap raised 20 -> 40 so editions cannot push regular
  articles out. One-time backfill of recent editions on next publish.

# [2026-12-22] - Wider fsonline/hydrahd windows so items cannot be omitted

- **fsonline-episodes, fsonline-movies and hydrahd-movies now fetch
  3 listing pages with cap 72** (was cap 24 on one page, spanning
  ~0-20h). Publish gaps run up to ~16h plus reader polling lag, so
  items could fall off the listing before ever being published.
  `/page/N/` pagination verified distinct on both sites 2026-12-22;
  the seriale-online backups match so a failover feed keeps the same
  window. Existing items keep their GUIDs; older items re-enter the
  feed once on the next publish.

# [2026-12-22] - Recommended-article blocks out of blog feeds

- **"Citește și..." recommended-article cards no longer ship in blog
  items** (revoblog's labelled aside with thumbnail link, APADOR-CH's
  heading plus embedded post). The `related-posts` module now drops
  aria-labelled related/recommended containers and is wired to every
  blog/local feed; `boilerplate` recognises the heading on any block
  tag (with `...`/unaccented variants) when the block under it is a
  link list, a link-dominant card, or a WordPress post embed. A prose
  section under the same heading is kept. Existing items are cleaned
  in place on the next publish.

# [2026-12-22] - Secondary link buttons under Play/Trailer

- **Magnet, IMDb, TMDb and EpGuides are now smaller buttons in a row
  directly under the large Play/Trailer buttons**, instead of small links
  after the body, so every action link sits together under the poster.
  Magnet joins the content-module registry (claimed from wherever the
  fix stage or the source left it); the fix stage writes it with the
  same button style. Existing items are restyled in place on the next
  publish; the composer pass stays idempotent.

# [2026-12-22] - Kept excerpts are cleaned when article fetch fails

- **A failed article fetch no longer publishes the raw excerpt.**
  hoinaru's 2026-11-27 item shipped only its excerpt plus WordPress's
  "The post … appeared first on hoinaru.ro" footer because boilerplate
  removal ran only on fetched/reused/syndicated bodies. The existing
  body now passes the site's removals before fetching, so a kept
  excerpt is cleaned either way; WP REST retrieval for hoinaru itself
  was verified live (full body, `wp_rest_success` in feed stats).

# [2026-12-22] - Play/Trailer buttons under the poster

- **▶ Play and Trailer are now large buttons directly under the poster**
  in streaming feed items (green Play, mauve Trailer, 18px, padded tap
  targets), instead of small links in the row after the body. IMDb, TMDb
  and EpGuides stay secondary in the small link row after the body.
  Existing items are restyled in place on the next publish; the composer
  pass is idempotent.

# [2026-12-20] - Remove pages password gate

- **The index page and reader are now public with no password.** Removed
  the client-side password gate (`scripts/pages_gate.py`, the PBKDF2
  verifier in `config/pages-gate.json`, and its tests); the generators no
  longer inject a lock screen. Feeds and `feeds.opml` were already public.
  The optional per-device Gist sync token in reader Options is unchanged
  (it never gated reading).

# [2026-12-20] - Reader UI revamp

- **The reader gets the approved mockup's app-shell polish**
  (presentation only): gradient rail logo, pill Unread/All segment and
  toolbar chips, rounded article cards with an accent-bordered selected
  state, pill unread counts, kicker/byline reading pane with larger
  title and roomier line-height, thin themed scrollbars. All colours
  come from the theme variables, so the five themes (Catppuccin
  default) keep working; every control, state key, keyboard shortcut,
  layout/density mode, sync and PWA behaviour is unchanged.

# [2026-12-20] - Player TMDb lookup clipboard handling

- **"Get the TMDb id" no longer pastes clipboard garbage into the box.**
  Clicking it with an empty field read the clipboard (a shell command,
  in the reported case), filled the field with it, cleared the loaded
  ids and errored. Now a non-TMDb clipboard/field value gets a friendly
  prompt with an example URL, focus moves to the field, loaded ids stay
  put, the placeholder shows an example, bare `themoviedb.org/movie/…`
  URLs (no scheme) are accepted, and typing clears the error.

# [2026-12-20] - De-flake player browser tests

- Main Tests run 50588118074 failed once on the Fire TV mode merge SHA
  that passed on its PR and in the publish run; the failing test name
  is only in the run log. Local reproduction (browser suites x3, full
  suite x4 including 3 concurrent, player page x6 concurrent) did not
  reproduce it. Hardened the timing-sensitive spots instead of adding
  a retry (tests.yml forbids one by design): the player test helper
  now waits for `init()` to finish (status line written) rather than
  for the first row it builds, fixed 250ms sleeps became
  animation-frame settles, and the frame-navigation helper's dispatch
  budget grew from 2s to 10s for loaded CI runners.

# [2026-12-20] - Player Fire TV mode

- **The player detects Fire TV** (AFT model code, "Fire TV" or Silk in
  the user agent, covering both the Silk browser and the rss-player-app
  WebView) and **leads with CineSrc**: VidFast renders black on the Stick
  (audio/controls, no image) while CineSrc plays. The rest of the server
  row keeps its order, and the Stick remembers its own server choice
  (`rss-player-server-firetv`) so a desktop/phone preference cannot drag
  it back to VidFast. No embed exposes a quality parameter and a
  cross-origin frame's quality cannot be set from the page, so the
  status line says quality is chosen inside the embed and suggests the
  lowest setting there for smoother playback. Other devices unchanged
  (VidFast still leads).
# [2026-12-20] - Player redesign

- **The player page is rebuilt around the video** (Ionut-approved mockup,
  functionality identical): title H1 + type/episode/id meta in the top
  bar with the theme picker (Catppuccin Mocha default, same
  `rss-player-theme` storage and five themes) and Setup; a 16:9 stage
  with a now-playing server pill; a control deck under it with 44px
  server chips (active = check + `aria-pressed`, never colour-only),
  **Open in new window** still tracking the current embed, and the
  metadata links (EpGuides/TMDB/TMDb Trailer/IMDb/Trailer) as a quiet
  second row. The server registry stays single-source
  (`scripts/enrichers/player_servers.py`, generated into the page) and
  the iframe still carries **no `sandbox`** -- servers refuse sandboxed
  playback; the regression test now also asserts no `sandbox=`
  anywhere on the page.
- **Try next server**: one tap cycles the playable server row from the
  current embed (wrapping; from the EpGuides frame it starts the row),
  through the same activation as a chip click, so the pressed chip,
  remembered server, status line and open-in-new-window link follow.
  Disabled when there is nothing to cycle (single-server row, browse
  mode).
- **Episode navigation is promoted** into the deck with the current
  `S·E` marker between Previous/Next, and becomes a fixed bottom bar
  on phones (the same nav element, so one stepper state).
- **Fire TV / D-pad ready** (Silk browser): a 4px focus outline plus
  halo on `:focus` as well as `:focus-visible`, 44px+ targets, nothing
  hover-only, and DOM/tab order deck -> stage -> lookup (flex paints
  stage first), so servers, try-next, open-in-new-window and episode
  nav are reached before focus enters the embed iframe, with the
  lookup summary as a landing spot after it.
- **Manual lookup collapses** behind "Load another title" while
  something plays, and opens itself in browse mode / when no server
  can serve the ids, where loading a title is the page's only job.
  Fields, prefill, validation and the Get-the-TMDb-id flow are
  unchanged.
# [2026-12-20] - Mirror-feed failover

- **Duplicate catalogs collapsed to one feed each** (audit #6):
  filmehd ≡ serialeonline and fsonline ≡ seriale-online (movies +
  episodes) are now `filmehd-movies`, `filmehd-episodes`,
  `fsonline-movies`, `fsonline-episodes` — 53 enabled feeds. The
  primary is the only active source; the mirror stays in config as a
  disabled `backup_site`, fetched automatically when the primary
  fails, returns nothing usable, drops below `min_items`, goes stale,
  or is frozen (no new items in 7+ days and the backup has newer).
  Both failing keeps the last good feed.
- **Identity GUIDs** on those feeds (normalised title+year /
  series+season-episode, never the source URL), so a failover does
  not reappear unread in Inoreader. One-time cost: the four catalogs
  reshuffle once and subscriptions move via the updated OPML; the
  reader migrates marks from all eight old feed files
  (`FEED_ALIASES`), and the orphan sweep removes the old files.
- **Failovers are visible**: generation stamps the serving source on
  the channel, `feed-stats.json` publishes
  `source_site`/`source_role`/`failover`, and the health summary
  lists mirror failovers (summary-only; both sources failing still
  opens the health issue).

# [2026-12-20] - uIndex quality-variant dedupe

- **One row per title in uindex-movies/uindex-tv** (Ionut's call from
  the feed-items audit). The top listing carries 720p/1080p/2160p
  rows of the same film/episode, so 50 published items held ~25
  movies. New per-site `dedupe_variants` collapses variants before
  the cap, keeping best quality (resolution, then source; CAM/TS
  penalised below a clean lower resolution; seeders break ties).
  GUIDs are hashed from title identity (title+year /
  title+season-episode), so a later quality upgrade does not
  reappear unread -- one-time reshuffle of both feeds on adoption.
  Cap raised 50 -> 100 (the full listing; rows are 1-6 days old, so
  the omission window stays in days): live listing dedupes to ~57
  movies / ~70 episodes. Same dedupe enabled for showrss-personal
  (raw release-name titles; no duplicates in its current 44, but
  historically the same episode arrived in several qualities).
  Audited the other torrent/release/streaming feeds: PreDB already
  dedupes; streaming catalogs carry one row per title/episode, so
  no variant duplicates there.

# [2026-12-20] - Feed-items audit Batch M (medium)

- **The Register reads as paragraphs** (audit #3). Its syndicated body
  was the whole article as one plain-text block ending in a stray
  "®"; the new `text-paragraphs` removal module re-imposes paragraph
  breaks (sentences grouped, abbreviations/decimals respected, hero
  image kept on top, ® dropped). Layout repair only -- every word
  ships, in order (30/30 items verified word-identical). Structured
  bodies are untouched, which is also the idempotency guard.
- **og:image thumbnail fallback** (audit #8). Items whose body needs
  no fetch (syndicated/reused; excerpt hosts refuse this network) but which have no image and/or
  no byline now get one meta-only article-page fetch (og:image into
  `media:thumbnail`/`media:content`, body untouched; byline into
  `dc:creator`), budgeted per feed and never spending the Playwright
  budget; a site opts out with `meta_fallback: false`. Filled values
  persist: generation carries the previous thumbnail forward like the
  byline, so the fetch is once per item, not once per run.
  `finalise_item` also normalises media tags from a declared
  media/enclosure image when the body shows none.
- **Author extraction and placeholder drop** (audit #9).
  `extract_author` now also reads dc.creator/parsely-author meta,
  JSON-LD author lists/@graph, schema.org itemprop and theme byline
  classes, all vetted by `clean_author`; the parser accepts
  itunes:author/media:credit/embedded Atom author fallbacks.
  Placeholders ("Author", "admin", …) are dropped at parse and in
  the fix stage (kept-last-good feeds included), as is the site's
  own name as author ("The Hacker News" 30/30; a blog named for its
  author keeps its byline). Username-shaped bylines are humanised
  ("BrianKrebs" -> "Brian Krebs", "daniel.tomoni" -> "Daniel
  Tomoni"; brand names like "CyberNewswire" and bare handles like
  "hoinaru" are left alone).
- **Empty-body fallback** (audit #5). A syndicated/excerpt item whose
  fresh body is empty keeps the previous publication's body
  (keep-last-good) when one exists; otherwise `finalise_item`
  appends a "No summary was provided by the source. Read at the
  source." line to image-only/link-label-only/title-only items
  (rapid7, ridomovies, unmatched predb) instead of publishing a
  blank or title-only item. Idempotent via a class marker; GUIDs
  untouched.

# [2026-12-20] - Feed-items audit Batch B (boilerplate)

- **Syndication footers and head junk are stripped** (audit #4, 156
  items with a footer pattern). A generic `boilerplate` removal module
  is wired to every article feed: WordPress "The post … appeared first
  on X." plus its thank-you-reader sentence (ghacks/manafu/snoop, the
  Romanian "Articolul … a apărut pe …" on nwradu; a real sentence
  sharing the paragraph is kept and only the footer cut), Medium's
  "…was originally published in … on Medium" (doublepulsar),
  Schneier's "Posted on … • N Comments" tail, SecurityAffairs'
  "Follow me on Twitter" signature block, APADOR-CH's "Etichete:" tag
  list, buletin's "CITEȘTE ȘI" related links (link-dominant only, so
  prose starting "Citește și …" survives), b365's "Te-ar mai putea
  interesa și:" list, computerblog's trailing "Galerie foto" label
  (the photos stay), TorrentFreak's "From: TF, for the latest news…",
  and head junk: "Data publicării …" (ministerul), photo-caption
  first lines (buletin/pressone), and a caption duplicated verbatim
  as the first two blocks. Patterns are anchored to whole leaf blocks
  and position-guarded (head patterns among the first blocks, footers
  among the last), so prose quoting the same words mid-article is
  untouched, and a clean body passes byte for byte.
- **Per-feed trims** for the site-shaped remainder: `article-head`
  (pressone caption + `<h1>` title + author/section/date cluster,
  schneier title `<h2>`; a short intro sentence after the heading is
  kept), `byline-head` (digital-citizen author/date/category/Rating
  header), `course-promo` (hackingpassion pitch + join link + motto,
  "Sources:" kept), `product-promo` (malwarebytes CTA card, removed
  whole via a size-capped climb), `podcast-promo` (recorder podcast
  description), `newsletter-tail` (buletin newsletter card incl. its
  Substack embed). Measured on the published corpus: 216/501 article
  items cleaned, idempotent on every item. GUIDs untouched.

# [2026-12-19] - Feed-items audit Batch Q (quick wins)

- **Article titles no longer gain a `(year)` suffix.** The fix stage's
  title-year normalisation (wrap a trailing year, recover one from the
  URL) is gated to movie/series/release kinds; on article feeds the
  year at the end of a headline is prose ("…support until at least
  2035" shipped as "…2035 (2035)", 233/501 article items). GUIDs are
  links, so nothing reshuffles; already-published titles clean up on
  the next generation, which rebuilds them from the source.
- **Body junk is dropped in `sanitise_article_html`** (every stage
  already calls it before writing a body, so summaries derive from
  cleaned text): a leading bare hero-image URL leaking as text
  (edupedu 30/30, plus its Dreamstime promo tail via the new
  `dreamstime-promo` removal module, credit kept), duplicate images
  within a body (moviedb/watchtv backdrop twice), tracking pixels
  (Medium `/_/stat`), emoji-glyph images, tiny images (a 37x80 gallery
  thumbnail promotes its largest `srcset` rendition instead of being
  deleted; a logo beside a photo drops, a sole-image logo stays as
  the item thumbnail), unencoded image URLs (`„` -> `%E2%80%9E`), and
  space-before-punctuation in text nodes (`gHacks .` -> `gHacks.`;
  `<pre>`/`<code>` untouched, `.foo` class names and `.5` decimals
  keep their space). Clean HTML still passes byte for byte.
- **Descriptions cut at a sentence boundary.** `summary_from_html`
  keeps the 320-char cap but ends at the last sentence boundary in
  reach instead of mid-sentence with an ellipsis (724 -> 184
  ellipsis endings on the published corpus); the summary is built
  after body stripping in every stage.
- **Categories capped, free tags dropped.** WordPress `post_tag`
  terms (RSS `domain`, WP REST `taxonomy`, Atom `scheme`) are no
  longer parsed as categories; publication ships the feed's section
  plus at most 3 real categories (streaming genres likewise capped
  to 3), and the fix stage prunes a kept-last-good feed's old
  eleven-category items. Nothing downstream reads item categories
  back (reader/index group by config profile; `blocked_categories`
  filters the parsed item before publication).

# [2026-12-19] - Bare CSS leak fix

- **Leaked stylesheet text is dropped from article bodies.** Some
  upstream feeds (Malwarebytes' Kadence blocks) ship CSS rules as bare
  text with no `<style>` element around them, so they rendered as
  article text at the top of every item -- in Inoreader too, and in
  the plain-text description. `sanitise_article_html` now drops bare
  CSS-rule runs (adjacent selector/@media rules with known-property
  declarations) from text nodes; the trigger scan mirrors it, so clean
  HTML still passes byte for byte, and CSS quoted inside
  `<pre>`/`<code>` or mentioned in prose is kept.

# [2026-12-19] - Player sandbox regression fix

- **Removed the player iframe `sandbox` attribute** added in Phase D:
  multiple media servers detect sandboxing and refuse playback
  ("please disable sandbox"). Restored the pre-Phase-D iframe
  (allowfullscreen, playback permissions, referrer policy); registry
  changes stay. Regression test asserts no `sandbox` on the iframe.
- **"Open in new window" button** beside the server picker: always
  visible once an embed loads, href tracks the current server/title,
  `target="_blank" rel="noopener noreferrer"`.

# [2026-12-19] - Phase D features (full-review fixes)

Feed quality first (the reader is a fallback; Inoreader is primary):

- **Player registry single-source.** `scripts/enrichers/player_servers.py`
  is the truth (14 embed servers incl. embedo/yapgrid/nxsha, plus the
  imdb/tmdb/epguides metadata entries); `scripts/generate_player.py`
  regenerates the page copy between GENERATED markers and a test fails
  on drift. `needs_imdb` is unified (vidsrc/vidapi/cdnm): no more
  phantom `tt<tmdb>` links. An explicit per-feed `player_servers` list
  rides in the Play URL as `servers=a,b,c` and the page offers exactly
  those; `[]` disables Play even with explicit `content_modules`.
  A hung load surfaces a fallback after 15s, and the chosen server is
  remembered. (The sandboxed iframe shipped here was reverted the same
  day: servers refuse sandboxed playback.)
- **FeedBurner -> origin** for torrentfreak, printesa-urbana, hoinaru,
  nwradu, razvanbb (GUID == link, origin link shapes measured
  identical 2026-12-19, FeedBurner kept as fallback). manafu stays on
  FeedBurner: its origin refused the probe and its utm-carrying links
  would churn GUIDs.
- **Trimming:** `body_cap_chars` per site (edupedu 16000 — 30 items
  span ~2 days so the window stays; file ~475 KB -> ~414 KB measured
  on the published corpus; amar-de-zi 12 items + 12000 cap, its 20
  items spanned ~9 months).
- **start-up egress:** generation and enrichment now agree on the
  body mode (`core.config.effective_body_mode`): with
  `RSS_GENERATOR_PROXY_URL` set, excerpt flips to article in both
  stages, so body-cache stamps exist and only new items fetch through
  the proxy instead of all 30 every run. Excerpt mode now applies the
  site's `ad_selectors`/`removals` to the excerpt itself (they were
  dead config). Decision + setup steps: `docs/operations.md` §4; no
  secret was set.
- **Index/OPML honesty:** zero-item feeds are `Empty` and >45-day
  feeds `Stale`, not `Available`; OPML title is "RSS Generator Feeds",
  invalid/missing feeds are excluded from it, and the download fetches
  the adjacent `feeds.opml` that published with the page. OPML shape
  verified for Inoreader import (opml 2.0, folder outlines, type=rss,
  absolute xmlUrl/htmlUrl, no duplicates).
- **Reader (fallback, kept minimal):** hash routing
  (`#/feed/…`, `#/folder/…`, `#/section/…`, `#/search?q=…`, `mode` +
  open-article params) so reload/Back/deep links/SW-update recovery
  restore place and scroll; global multi-term search with saved
  searches and mutes; custom folders, feed rename/hide — all synced
  through the existing Gist snapshot (state v4, library
  last-write-wins) and applied as a view over the published manifest.
  Options dialog scrolls and fits small screens. Catppuccin/Unread
  defaults and global sticky view settings unchanged.
- `process_feed` setup split: server-list resolution/validation is
  `_effective_player_servers` (the 743-line body itself is left alone;
  a deeper split was not safe to bundle with behaviour changes).

# [2026-12-19] - Phase C supply-chain/perf (full-review fixes)

- **Hashed lockfiles + runtime/dev split.** Direct deps live in
  `requirements.in` / `requirements-dev.in` / `requirements-lint.in`
  (floor + next-major ceiling) and compile via
  `scripts/compile_requirements.sh` (uv, Python 3.11) to hashed
  `requirements-runtime.txt` (production/Docker), `requirements.txt`
  (runtime+dev, what CI installs -- the publish job runs the suite
  in the same env) and `requirements-lint.txt`. `pytest`/`ruff`/
  coverage no longer ship in the Docker image; unused `pydantic`
  dropped; ruff pinned exactly (0.17.8). The current workflows keep
  working unchanged (`pip install -r requirements.txt` now installs
  the pinned, hashed set); `--require-hashes`, SHA-pinned actions
  and the coverage upload join the pending workflow patch.
  Dependabot groups weekly minor/patch (pip + github-actions);
  a test asserts the three locks agree so a one-lock bump fails
  its PR instead of drifting.
- **Coverage baseline (report-only):** 77% total (core/scraper/
  scripts), 3 skipped (`.pages_pass.txt` local-only), measured
  2026-12-19. No fail-under gate yet; CI will upload
  `coverage.xml` and print skip reasons (`-rs`) once the workflow
  patch lands.
- **Reader perf:** metadata JSON drops unused `id`/`tags`
  (1.17 MB -> 837 KB across 57 feeds, measured on the live corpus);
  body/feed loads are promise-cached with a bounded 8-feed LRU in
  both adapters (expanded layout no longer fetches/parses the same
  feed XML per row, and bodies are not retained forever); expanded
  bodies fill lazily near the viewport; search input debounced
  (150 ms); folder collapse state persists across re-renders and
  reloads.
- **TMDb cache:** search keys fold diacritics and keep CJK (no more
  one shared entry for every CJK title); disk entries validated
  (malformed/future-stamped/wrong-type degrade, never crash or live
  forever), pruned on flush and capped at 5,000; cached `MovieInfo`
  handed out as copies; 401/403 keys are dead for the run, 429 keys
  cool down per `Retry-After` (capped); search prefers exact-title
  hits over first-with-poster.
- **Extraction/engine:** declared article selector matching only a
  shell falls back to the generic ladder (short real posts still
  trusted); `[class*='ad-']` substring matching replaced with
  token-boundary selectors (`read-more`/`download-*` survive);
  items filter before `max_items` truncation (and re-filter after
  detail enrichment); `_enrich_items` uses `dataclasses.replace`
  so future `ParsedItem` fields cannot be silently dropped.
- **Config validation:** bool fields must be bools
  (`enabled: "false"` is an error, not True), numeric fields must
  be ints, and inert combinations are refused at load
  (`blocked_categories` without `category_selector`,
  `api_key_param` without `api_key_env`, `json_*_field` without a
  JSON parser, `body_source` with `body: syndicated`,
  allowed+blocked host overlap, `min_items > max_items`, invalid
  title-filter regex, non-http fallback/source URLs).

# [2026-12-19] - Phase B durability (full-review fixes)

- **Starred articles survive aging out.** Starring captures a snapshot
  (feed/title/link/date/snippet/thumb) stored locally and synced via
  the Gist/export (state v3); STARRED keys are no longer pruned against
  current feed contents, so an aged-out save renders in Starred as a
  "saved copy" instead of being deleted and tombstoned to every
  device. Only an explicit unstar removes it. Pre-snapshot stars are
  backfilled when their feed loads; a star with no snapshot and no
  live item still lists (titled by its link) rather than vanishing.
- **Feed-alias migration:** `FEED_ALIASES` in the reader rewrites
  read/starred/event/snapshot keys on a feed-file rename
  (`reddit-scenereleases.xml` -> `predb-releases.xml` seeded), in local
  state and in synced/imported snapshots, preserving event timestamps.
- **First-seen tombstones:** `feeds/first-seen.json`
  (`core/first_seen.py`, hashed guid/link, 30-day prune, seeded from
  the published feeds) so an item that falls out of a feed and returns
  keeps its original `pubDate` instead of reappearing unread. PreDB:
  any section failing now keeps the last good feed whole instead of
  publishing a silently truncated one.
- **Multi-tab / sync races:** saves apply only the tab's intended diff
  (a stale tab cannot tombstone another tab's marks) and a `storage`
  listener adopts other tabs' writes; disconnect aborts an in-flight
  sync instead of resurrecting the wiped token; split-brain gists are
  merged and rewritten converging on the oldest; ETag revalidation
  re-merges before pushing over another device's write; truncated
  gist files are fetched via the raw URL (host-checked, token never
  sent there); future timestamps are clamped; merge ties resolve
  deterministically to the remove.
- **Stats:** `feed-stats-history.jsonl` appends one trend line per run
  (90-day retention); zombie entries for deleted feeds are pruned;
  staleness escalates past 30 days to the health issue
  (`stale-critical`), with per-mode thresholds (7d streaming / 14d
  article); counters a mode does not produce are explicit `"n/a"`, not
  `null`; new counters for TMDb (calls/cache-hits/429/errors/miss) and
  WP REST miss reasons, with REST success counted only after the
  publish gate. Each feed records `window_hours`; at-cap feeds with a
  <24h window raise a summary-only `omission-risk` alert.
- **Heartbeat:** `scripts/heartbeat.py` (healthchecks-style,
  env-gated `RSS_HEARTBEAT_URL`, never logs the URL) pinged from the
  health-summary step; setup + external-trigger instructions and the
  omission-window audit are in `docs/operations.md`. The workflow env
  pass-through joins the pending workflow patch for Ionut. Audit
  outcome: article feeds cover >24h (start-up cap 20 -> 30); streaming
  windows are bounded by source listing pages, so the external hourly
  trigger -- not bigger caps -- is the fix there.

# [2026-12-19] - Phase A correctness (full-review fixes)

- **Service worker:** navigation caching is reader-only (index/player
  visits no longer poison the offline shell), activation deletes only
  `reader-*` caches, and the data cache is bounded (160 entries,
  oldest-first trim).
- **Reader navigation:** folder clicks reset the virtual section
  (Starred/Today no longer filter folder aggregates), navigation
  generation tokens stop slow selections rendering over newer ones,
  `STATE.open` clears on navigation/refresh, and Refresh clears the
  adapter body cache. Keyboard: no shortcuts while typing (Ctrl+M
  included) or through modal dialogs; Space on a focused row opens it
  instead of also advancing. Article `class` attributes are stripped
  at render and at sanitise time (generated `feed-*` markers kept).
- **Body cache:** per-item TTL jitter (7d +/- 2d by GUID hash, no
  thundering herd), 1-day TTL for <1,000-char stub bodies, future
  `fetched` stamps clamped to now, and refresh-reason counters
  (`refresh_ttl/changed/short`) in `feed-stats.json` + health summary.
- **Fetch chain:** SSR listings declare `min_items: 10` and a
  below-minimum parse falls through to the next URL/fallback instead
  of publishing a stub; one Fetcher chain call per URL (no
  methods x markers multiplication); retries are status-aware
  (429/5xx/transport only, not 404/403).
- **SSRF/size:** shared literal-host guard (`core/url_safety.py`,
  reused by favicon fetch) on initial and final URLs across the
  Fetcher chain and article fetching, with a streamed 5 MB response
  cap.
- **PreDB stable GUID:** `predb:<dedupe-key hash>` instead of the
  representative release's link, so re-posts/quality upgrades no
  longer reappear unread. One-time reshuffle of that feed on adoption.
- **URLs:** relative href/src/srcset absolutised against the article
  URL at generation/enrichment; relative featured images resolve
  against the article (never `example.com`).
- **Local reader** binds `127.0.0.1` by default (`--host` to widen).
- **Docs/hygiene:** AGENTS.md now describes the branch+PR process,
  `.githooks/pre-push` exists (Reviewed-by + feeds checks),
  agent-guide CI/test tables de-drifted, Docker build context fixed.
  Workflow hardening (secrets to step env, docs paths-ignore, deploy
  timeout/no pip install, persist-credentials off on read-only jobs)
  ships as a separate patch for Ionut to apply, as the GitHub App
  cannot push workflow files; `git rm --cached index.html runs/`
  likewise needs a local commit (snapshot pushes cannot delete).

# [2026-12-19] - Scene Releases feed renamed, omission-proofed

- **Feed file renamed** `reddit-scenereleases.xml` ->
  `predb-releases.xml` (orphan sweep removes the old file; reader
  subscription updated manually).
- **Cap/limit raised after measuring omission risk:** ~73 curated
  items/day meant cap 25 covered only ~10h, while scheduled runs
  often gap 3-20h (hourly cron dropped/delayed by GitHub), so items
  could fall out before ever publishing. API `limit=100` per section
  + `max_items: 90` covers ~33h; the API window itself (100 X265
  rows ~= 35h) is now the bound.

# [2026-12-19] - Scene Releases returns via PreDB.net API

- **predb-releases replaces reddit-scenereleases:** the documented
  PreDB.net JSON API (no key, API use welcomed, 30 req/60s) is queried
  per section (`X265`, `TV-X264`, `TV-HD`; `tag=-foreign`, 3 calls per
  run, honest UA, no browser escalation) via the new
  `json_parser: predb` module. Nuked/INTERNAL/READNFO/CAM rows are
  dropped, sections merged and deduped by title+year/season keeping
  best quality, capped at 25 newest. Metadata only: items link the
  predb.net info page, never download links; TMDb enrichment
  unchanged. The feed file keeps its old name
  (`reddit-scenereleases.xml`) so reader subscriptions carry over;
  item GUIDs are new info-page links (one-time reshuffle). TV-HD alone
  was stale (newest 2026-10-13), hence TV-X264 alongside it. A section
  failing still publishes from the others; all failing keeps the
  previous feed.

# [2026-12-19] - Modules Phase 3: SSR listings, unified fetcher, WP REST bodies, reddit off

- **SSR fetch profile:** fsonline (x2), filmehd (x2), serialeonline
  (x2) and hydrahd were measured complete on a plain GET (30/30,
  40/40, 24 items with posters), so they declare `fetch: ssr` +
  `method: http`: http first, cloudscraper/Playwright still the chain
  fallback. The resolved profile carries the fetch axis
  (`core/profiles.py`); `fetch: ssr` with `method: playwright` is a
  config error. CI A/B is via publish + `feed-stats.json`/health.
- **Unified article fetcher:** enrichment now shares generate's
  `Fetcher` chain (browser headers, pacing/jitter, retry, session,
  Referer from the site origin, cloudscraper -> Playwright fallback
  capped at 3 browser fetches per feed) instead of a bare httpx
  client. A challenge page escalates the chain and otherwise keeps
  the excerpt; no CAPTCHA/paywall bypass. `fetch_playwright` is
  counted per feed in `feed-stats.json`.
- **Five broken extractions:** razvanbb, hoinaru, computerblog and
  schneier read the body from the publisher's WP REST API
  (`body_source: wp-rest`, slug lookup, link verified, article page +
  selector as fallback); computerblog also gained the
  `detail_article_selector: .post-content` it never had. gabriel-ursan's
  selector was already right (its 996-char median is the post minus a
  704-char promo); its lazy YouTube placeholder now unwraps to the
  real iframe. A rotted `detail_article_selector` (matches nothing)
  falls back to the generic ladder instead of cleaning the whole page.
- **reddit-scenereleases disabled:** `.rss` answers 404 (newest item
  32d stale) and reddit.com/robots.txt disallows all crawling; the
  only legitimate route is the official OAuth API, which needs an
  app registration the pipeline does not have. `enabled: false` with
  the reason in config; enrich/fix/reader now skip disabled sites'
  stale files and the publish orphan sweep removes the feed.
  GUIDs unchanged everywhere else.

# [2026-12-19] - Modules Phase 2: profile registry, preservation gate

- **One profile registry** (`core/profiles.py`): category/kind/folder
  are separate axes, resolved once per site (per-site override >
  category profile > capability default > global). `kind` is required
  and validated (`movie`/`series`/`article`/`release`), `folder`
  defaults from the category so reader grouping is unchanged, and an
  unknown category is a config error instead of silently streaming.
  The seven hardcoded category sets (incl. the zero-site `cinema`
  branches) are deleted; `tests/test_profiles.py` pins all 57 sites'
  resolved profiles against the pre-refactor snapshot.
- **Dead code removed:** the record-only dedup store
  (`core/dedup.py`, `--cache`), the ignored `detail_url_transform`
  key, dead `FIXES` entries, hackread/atlantic selectors that never
  ran, duplicate removals/ad selectors, `enable_generic_removals`,
  unread enrich flags, and the dead VidNest player server (both
  registries; single-sourcing them is Phase 4). Implemented but
  currently unset generic fields stay as capabilities.
- **Preservation gate:** source author, categories and declared
  image (media thumbnail/content, enclosure) are carried unless a
  module explicitly replaces them; article enrichment fills a missing
  byline but never overwrites the source's, and carries the source
  image when extraction finds none. `feed-stats.json` records
  in-vs-out source coverage and raises `author-loss`/`img-loss`
  alerts when enrichment damages what the source supplied. GUIDs
  unchanged.

# [2026-12-19] - Modules Phase 1: body cache, syndicated feeds, quality stats

- **Fetch each article once:** generation carries the previous enriched
  body forward by GUID/link when the source title/date/excerpt are
  unchanged (7-day TTL refresh, old body kept as fallback on a failed
  refresh), so enrichment fetches only new/changed items instead of
  every article item every hour (~449 fetches/run before).
- **`body:` config:** `syndicated` for the 14 feeds that already carry
  full text (securityaffairs, doublepulsar, krebs, malwarebytes,
  securelist, rapid7, the-register, torrentfreak, ghacks, snoop,
  amar-de-zi, manafu, nwradu, edupedu) — article fetch off, not
  re-enabled by a proxy; `excerpt` for start-up, whose article pages
  refuse the CI address. Legacy `excerpt_only: true` still loads as
  `body: excerpt`. Onboarding prints a mechanical syndicated
  suggestion (median content ≥1500 chars and ≥3× description) and
  never applies it automatically.
- **Authors preserved:** source `dc:creator`/`author` is parsed and
  published, and the previous byline is carried forward when the
  source is silent, so syndicated feeds do not lose bylines.
- **Per-feed quality stats:** committed `feeds/feed-stats.json`
  (items, body median, image/author %, fetch attempts/success/reused/
  syndicated-skipped) with regression alerts vs the previous run;
  body-median collapse and author/image drops surface in the
  feed-health summary and open the health issue, staleness >14d stays
  summary-only. GUIDs unchanged.

# [2026-12-18] - Hermetic tests under the publish workflow env

- **Test suite isolation:** `tests/conftest.py` scrubs the pipeline
  secrets/public-base/proxy env and redirects the TMDb disk cache to a
  per-test tmp file, so the publish job's test step (real secrets +
  restored cache) runs the same suite as `tests.yml`. The 2026-12-18
  publish run failed its test step on a SHA that passed `tests.yml`.

# [2026-12-18] - Feed items: metadata, episode facts, summary/body split

- **Streaming items carry the facts that decide a watch:** a
  `★ rating (votes) · runtime · genres · year` line with cast and
  director/creator, a backdrop banner, genre (and season) `<category>`
  tags, and the official trailer as a direct YouTube link instead of a
  search (search remains the fallback). Episode items publish the
  episode name in the title plus its own overview, air date, runtime
  and still image instead of repeating the series synopsis.
- **Summary vs body:** `<description>` is now a short plain-text
  summary and the full HTML lives only in `<content:encoded>` (they
  were byte-identical duplicates, ~6 MB/hour). The poster is also
  published as `media:thumbnail`/`media:content` (never an enclosure),
  links read as one horizontal colour-free row, the poster itself links
  to the player, and posters carry alt text. Reader snippets use the
  summary and thumbnails prefer `media:thumbnail`.
- **Dates:** every item gets a `<pubDate>`. Streaming/torrent items are
  stamped with when they first appeared in the feed (persisted through
  the previously published file, so it is stable across hourly runs);
  the air/release date moves to `dc:date` and the body line. Expect one
  unread reshuffle in external readers when this lands. GUIDs are
  unchanged.
- **Articles** publish `dc:creator` bylines when the page carries one,
  scraped categories reach `<category>`, and channel `<language>`
  follows the site config instead of hard-coded `en`. TMDb cache
  schema bumped to 5 for the new fields.

# [2026-12-18] - Reader redesign, Phase 4: optional sync + PWA

- **Optional cross-device sync, off by default:** connect a private
  GitHub Gist in Options with a token that has only Gist read/write
  access; read/starred state (per-key last-event-wins, so un-marking
  propagates), settings and theme merge across devices, debounced after
  changes and pulled on load. The token stays in that browser's
  localStorage, is sent only to `api.github.com`, never enters the
  synced file, and Disconnect wipes it. Export/import JSON shares the
  same merge code and remains the no-token fallback.
- **Installable PWA:** generated web app manifest + Catppuccin icons
  (`scripts/reader_pwa.py`, no external assets) and a service worker
  caching the reader shell plus feed manifest/metadata/XML
  (stale-while-revalidate), so last-synced articles read offline.
  Install and update prompts live in Options; updates apply on demand,
  never mid-session. The password gate still runs on every launch,
  offline included; sync traffic is never cached.

# [2026-12-18] - Reader redesign, Phase 3: shortcuts, favicons, mobile

- **Full keyboard set:** `j`/`k`/`n`/`p` and Space/Shift+Space move
  through articles (Space at the end jumps to the next feed with
  unread), `o`/Enter opens/closes, `m`/`f`/`v` mark/star/original,
  Shift+A mark all, Shift+M / Ctrl+M mark below/above (with undo),
  Shift+J/K walk the sidebar tree, `g` then `n`/`t`/`s` jumps to
  Newsfeed/Today/Starred, `r` refresh, `d` sidebar, `+`/`-`/`0` text
  size, and `?` opens a shortcuts help dialog (also in Options and on
  the rail).
- **Favicons:** fetched at generation time and inlined into
  `feeds/manifest.json` as data URIs (cached there for a week; the
  hourly publish does not refetch), so the sidebar shows real site
  icons with the letter tile as fallback for sites that refuse the CI
  address. No third-party favicon service is contacted by the reader.
- **Mobile:** bottom navigation bar (Newsfeed/Today/Starred/Feeds/
  Options, safe-area aware), the sidebar becomes a drawer instead of
  squeezing the list, and swipe gestures mark read (right) / star
  (left) on rows and close the open article (right).
- **Folder view:** clicking a folder name lists every article from
  that folder's feeds interleaved (like Newsfeed, scoped); only the
  chevron expands/collapses the tree. Mark-all-read in a folder view
  is scoped to the folder.
- **View settings are global and sticky:** layout, density, sorting
  and grouping are one persisted preference applied to every feed and
  section (Phase 2 remembered them per feed, so Ultra reverted to
  Comfort on the next feed). Existing per-feed values migrate.
- Options gained text-size and column-width reset controls; focus
  rings, aria labels/live notes and reduced-motion handling cover the
  new controls. Themes, Catppuccin default, Unread default, the
  password gate and article sanitisation are unchanged.

# [2026-12-18] - Reader redesign, Phase 2: layouts, state, payload split

- **Five article layouts** (List / Expanded / Column / Card / Magazine,
  keys 1-5), remembered per feed/section along with density
  (Comfort/Compact/Ultra), sorting (newest/oldest) and grouping
  (none/by date/by feed). Scroll-tracking read marking (Expanded default,
  sidebar toggle overrides), 30-day unread expiry, mark-all age filter,
  read/starred state export/import JSON (merge), and starred pruning.
- **Options menu:** theme picker, reset-read (set all as unread),
  unread-only/scroll-mark toggles and state export/import moved into an
  Options dialog (rail ⚙ / sidebar button); the toolbar keeps search,
  mark-all and layout controls. The reader defaults to Unread on first
  visit and remembers the Unread/All choice.
- **Payload split:** the static reader loads per-feed metadata JSON
  (`feeds/reader/<feed>.json`, ~1.1 MB total, gitignored like the manifest)
  for Newsfeed/Today/Starred instead of ~14 MB of feed XML; article bodies
  fetch on open. The manifest carries item dates for the Today count and
  expiry. Star toggling no longer shifts the list scroll position.

# [2026-12-18] - Reader redesign, Phase 1: Inoreader-style shell

- **The reader got an Inoreader-style shell.** Icon rail (Newsfeed /
  Today / Starred / Search / Settings, unread badge, sidebar collapse
  with `D`), virtual Newsfeed/Today/Starred sections, sidebar display
  names with letter tiles and right-aligned unread counts, an
  unread-only toggle, magazine article rows (unread dot, snippet,
  source · relative time, star, thumbnail), a section toolbar with
  Mark-all-read (with undo) and a layout menu (Magazine now, other
  layouts in Phase 2), and an article pane with source line, author /
  date / reading-time, Star / Mark unread / Original / Copy-link
  toolbar, measure-limited typography and A−/A+ text size. Starred
  state persists in `localStorage`; `j`/`k`/`f`/`m`/`v`/`/` keyboard
  shortcuts work. Themes (Catppuccin default, shared choice), the
  password gate and article sanitisation are unchanged. Items now
  carry stable IDs plus author/thumbnail/word-count metadata in both
  the local and static readers.

# [2026-12-18] - Player themes

- **The index and reader have the same themes.** The picker (Catppuccin
  Mocha by default, Dark, Midnight, Slate, Light) now sits on the feed
  index and in the reader sidebar too, sharing the player's saved choice,
  so one pick applies on all three pages. Article code, tables and
  captions follow the theme, and the password gate does too. Light is the
  original cream palette.
- **The player has themes.** A picker beside Setup offers Catppuccin
  (Mocha, the default), Dark (a step darker than the previous chrome),
  Midnight (near-black for OLED), Slate (blue-grey) and Light. The choice
  persists in `localStorage` and is applied before first paint; a first
  visit gets Catppuccin regardless of the system scheme. Layout and
  behaviour are unchanged, and the video area stays black in every theme.

# [2026-12-17] - Feeds that always parse, CI that tests before it merges, and a UI pass

- **Excerpt-only sites stop fetching into a 403 wall.** New per-site
  `excerpt_only: true` config flag: article enrichment keeps the site's
  excerpt and never fetches article pages, reporting the items separately
  instead of as fetch failures. Set for `doublepulsar`, `ghacks` and
  `start-up`, whose article pages refuse the CI address outright (60 doomed
  requests and a warning flood per run, same published output). Bypassed
  automatically when `RSS_GENERATOR_PROXY_URL` is set.

- **Invalid XML can no longer publish.** XML-1.0-illegal characters from
  scraped article bodies are stripped at feed-write and enrichment time,
  every feed write is validated and replaced atomically (keep-last-good on
  failure), and CI audits + quarantines any feed that is not well-formed
  before publishing. This repairs the class of defect that made the Rapid7
  feed unparseable for strict readers.
- **Article HTML is allowlist-sanitised.** Event handlers, `javascript:` /
  `data:text/html` URLs, `srcdoc`, forms and foreign content are stripped at
  enrichment, with the reader applying the same checks again at render;
  legitimate formatting, posters and embeds keep working, and clean
  descriptions pass through byte for byte.
- **Ambient proxy environment no longer leaks into HTTP clients.** Every
  httpx/requests client sets `trust_env=False`; the only proxy is
  `RSS_GENERATOR_PROXY_URL`, and a hostile `NO_PROXY` can no longer abort a
  whole enrichment run.
- **Dependabot merges are tested first.** A new `tests.yml` runs pytest on
  PRs and pushes (Chromium installed before the suite, no retries), and
  auto-merge is restricted to patch/minor updates after pytest, ruff and
  gitleaks pass; majors wait for a human.
- **Feed failures are visible.** Each pipeline run writes a feed-health
  summary, and failures open or update one deduped health issue that closes
  on the first clean run. The index no longer links a feed file that does
  not exist, and one stale feed was removed (its blog went quiet in
  September 2026).
- **Index, reader and player UI pass.** Responsive/mobile layouts, dark
  mode, semantic landmarks, labels, focus states and empty/error states,
  with the same URLs and behaviour. The player page key can now come from a
  dedicated `PLAYER_TMDB_API_KEY` secret, substituted without `sed`.

# [2026-11-25] - Every feed now carries the plot

- **CinemaCity titles keep their release years.** The year check ran before the
  canonical TMDb title replaced the source title, so a source that already
  shipped `Josephine (2026)` lost the year and never got it back. The check now
  reads the title as it stands after replacement, and the final title is
  compared with the original so the rewrite stays a no-op on re-runs.
- **A plot synopsis appears in every streaming feed, movies and episodes
  alike.** TMDb's `overview` is published as an escaped paragraph between the
  poster and the links; episode items use the *series* overview without a
  second API call. The `synopsis` module is on by default for all streaming
  feeds and a site can opt out with `content_modules:` in `config/sites.yaml`.
  Sources that already ship a plot (CinemaCity) are not given a second copy.

# [2026-11-15] - A TV episode steps to its neighbours

- **`‹ Previous episode` and `Next episode ›` sit beside the player's status
  line.** A TV URL that carries `season` and `episode` gains both; a movie, or a
  series page with a season but no episode marker, shows neither. A step is a
  plain navigation of the player's own URL, so it changes only that pair: the
  `tmdb`/`imdb` ids, `type`, `title`, the resolved `epguides` slug and a
  `servers=` narrowing all survive, and the frame reloads on the neighbouring
  episode with the same server row.
- **The edges are real edges.** The published copy has a TMDb key, and
  `/tv/<id>` supplies each season's episode count (cached 30 days like the
  titles). The last episode of a season steps into the next season's first, and
  E1 steps back to the episode that ended the season before. The series finale
  has no Next, so the button is disabled; and on a copy without the key (the
  repository page) the page counts inside the season only, leaving E1's Previous
  disabled instead of guessing `season-1&episode=1`, which would open the first
  episode of the previous season rather than its last.

# [2026-11-14] - The player tab names what it is playing

- **The browser tab reads `Title - Player - RSS Generator`.**
  A link that carries `title` names it outright. A link that carries only
  `?tmdb=<id>&type=movie|tv` — which is what a feed's ▶ Play link becomes once
  the title is dropped, and what "Get the TMDb id" produces — is resolved
  through the TMDb API, cached for 30 days under `movie/<id>` or `tv/<id>`
  (the same number is a different title under the two types). With no name to
  be had the tab falls back to `Movie (id)` / `TV (id)`.
- **"Get the TMDb id" names the tab before it reloads.** Loading the bare
  player, browsing TMDb inside the frame and pressing the button used to leave
  the tab on the generic title until the reloaded page found a name. The button
  now reads the title out of the page's own address (`/movie/550-fight-club` →
  *Fight Club*) and sets the tab immediately; the reloaded page reuses that name
  from a separate slug cache, so it names the tab even on a copy without the
  TMDb key. An API name still wins over the slug, since the slug is only the
  English page address.
- **The tab follows the frame while you browse.** With the reporter userscript
  installed (now 1.1.0), the player asks it to `follow`, and it pushes every
  address or `<title>` change — a `pushState` click and the back button
  included — so a page you are only looking at names the tab, in TMDb's own
  language, on a page whose address carries no slug too. The reporter's
  click-time answer carries that same page name as a fallback, so a `locate`
  reply names the tab even if the slug says nothing. A loaded title outranks a
  browsed page; a page with no movie/TV id (`/person/`, search, lists) never
  renames the tab; and a section page (`/cast`, `/reviews`) keeps the title's
  name, because its own title says `… - Cast & Crew`.
- **The key is not in the repository.** `player/index.html` keeps a
  `__PLAYER_TMDB_API_KEY__` placeholder; the Pages publish step substitutes the
  `TMDB_API_KEY` secret into the published copy. A page opened straight from the
  repository skips the request and titles itself from the slug or the id.

# [2026-11-06] - The iCal follow list stops publishing the episode name

- **TVmaze followed shows: the item body is air date → poster → ▶ Play again.**
  The private iCal feed puts the episode *name* in `DESCRIPTION` ("Lean Girls"),
  not a synopsis, and the parser relayed it, so the name appeared as bare prose
  between the poster and the player link. `Parser.parse_ical` now ignores
  `DESCRIPTION` entirely — an iCal event has no article body, and `SUMMARY`
  already carries the show and the `SxxEyy` marker. Title, link and date are
  parsed as before; only this one feed uses the iCal parser, so no other feed
  changes.

# [2026-11-06] - The ▶ Play link is back on every streaming section

- **Movies, Episodes, Series and Torrents carry the player-page link again.**
  The registry-driven content modules (2026-11-05) filled the `play` module in
  only for `torrents`/`releases`, so those feeds kept generating the ▶ Play
  anchor while the other streaming feeds stopped. `PLAY_CATEGORIES` now names
  every streaming section the index publishes: `movies`, `episodes`, `series`,
  `torrents` and the `releases` alias folded into Torrents. Article feeds get
  no `play` module and are unchanged; an explicit `content_modules:` list still
  wins over the category default.

# [2026-11-01] - "Get the TMDb id" reads the page you are on in the frame

- **A userscript inside the frame answers with its own address.**
  `player/tmdb-frame-reporter.user.js` (Tampermonkey/Violentmonkey, `@match`ed to
  TMDb, `@grant none`, answers only `window.parent` and only the player origins it
  lists) replies to the player's `rss-player:locate` with `location.href`. The
  player asks at click time, so the answer is the page on screen now — a link, a
  `history.pushState` move and the back button all work, and only the frame's
  target origin can be asked at all. A TMDb page with no title answers `No movie
  or TV id on this TMDb page (/person/…)`; a reporter seen before but silent now
  (a page it cannot run on) returns no id rather than anything older. Verified in
  a browser against the live site: `/movie/1058424` → click to `/cast` → the button
  loaded `tmdb=1058424`, a person page said no id, the title clicked from it loaded
  `tmdb=293670`, and a series episode loaded `tmdb=1416&type=tv&season=23&episode=3`.
  Cost: the viewer installs the script; there is no server, key or account.
- **The player offers the install itself.** The TMDb page row now carries
  `Tampermonkey ↗` (`https://www.tampermonkey.net/`) and `Reporter script ↗`
  (the userscript's raw GitHub URL, the same address as its `@downloadURL`) on the
  box's own line, as new-tab links. Both hide with the row, so an embed's frame
  does not leave two orphans in the header.
- **Without the userscript, "Get the TMDb id" no longer returns the page you
  started on.** The frame's
  address is unreadable — `contentWindow.location.href` throws `SecurityError`
  and `src` keeps naming the address the player assigned even after the viewer
  has clicked through (measured against themoviedb.org) — so the button read the
  clipboard, which still held the landing page, and reloaded that id forever.
  `trackFrame()` now counts the one load each `src` assignment causes and treats
  any later load as the viewer's: on one, the page-URL box is emptied (an address
  for a page the frame has left is evidence of nothing) and the row says the
  frame moved. A clipboard address that still names the assigned page is refused
  instead of loaded, so arriving at a different title needs one copy and one
  press, and never a stale id.
- **A TMDb page without a title says so.** A search, list or person page parses
  to no id at all; the row now answers `That TMDb page has no movie or TV id.`
  (naming the path when the frame reported it) rather than `Not a TMDb movie or TV
  page URL.`, and leaves no previous id standing.
- **The counter is armed to one, never incremented.** An embed assigned while the
  page is still loading fires no `load` of its own; an accumulating counter stayed
  one too high for the rest of the page's life and swallowed the viewer's next
  navigation — the same stale id through another door.

# [2026-10-29] - One link order for every feed item

- **Items now read ▶ Play, Trailer, IMDb, TMDb, EpGuides.** The generated block
  appends Trailer before IMDb, the TMDb anchor is anchored directly below IMDb
  and a Trailer anchor written below it is moved above, so a cinema item whose
  site ships its own links and a torrent item whose block we write end up in the
  same order. `_canonical_link_order()` runs at the top of the item loop — ahead
  of the already-enriched skip and of the TMDb lookup — so it costs no API call
  and repairs items no lookup can resolve. Both moves collapse a duplicate on
  the wrong side to one and are no-ops once the order holds, so all 573
  published items settle in a single pass instead of churning hourly.
- **`fix_feeds` no longer strands the TMDb anchor.** `order_poster_and_links()`
  pulls the whitelisted labels out of the body and re-appends them behind the
  prose, in the order they already have — but `TMDb` was not in
  `_POSTER_LINK_LABELS`, so that stage moved ▶ Play, Trailer, IMDb and EpGuides
  and left TMDb alone in the middle of the description. Enrichment and the fix
  stage now agree: run end to end over `filmehd-cc-seriale`, `uindex-tv`,
  `reddit-scenereleases`, `pontv-movies` and `seriale-online-episodes`, every
  item reads `▶ Play, Trailer, IMDb, TMDb[, EpGuides]`.
- **TMDb sits directly under IMDb, not under whatever else lands there.**
  `_attach_epguides_link()` inserts at the same offset the TMDb repair targets,
  so a series whose EpGuides link was resolved in a later run than its TMDb link
  published as `IMDb, EpGuides, TMDb` (2 items on `main`). The repair now keys on
  adjacency rather than "anywhere below", and matches only the labelled block
  link, so a TMDb link inside an article's prose is content and stays content.
- **The second EpGuides pass keeps the order too.** Deploying the adjacency
  repair left 2 items (the `Quite the Girl` episode on `filmehd-cc-seriale` and
  `serialeonline-episodes`) still published as `IMDb, EpGuides, TMDb`: those
  series are missing from the local `allshows.txt` mirror, so their EpGuides
  link is written by `resolve_epguides_misses()` — a pass that runs *after* the
  main loop has repaired the item and so undid it, every hour. The repair moved
  into `_normalize_item_link_order()` and that pass now calls it on the node
  before writing the feed, so the item reaches its final shape in one deploy and
  the next run leaves it alone.

# [2026-10-29] - The player page is served from this repository again

- **`/rss-generator/player/` is the player again.** The Pages deploy used to copy
  `player/redirect.html` there, a forwarder to `https://ibaciu6.github.io/player/`.
  The user site removed its copy ("rss-generator remains its sole home"), so the
  forwarder led every ▶ Play link and the index's *Open Player* button to a 404.
  `player/index.html` is now published at that path, and the unused forwarder is
  gone; old links land on the page itself instead of bouncing. `PLAYER_PAGE_BASE_URL`
  already named this path, so published feeds need no rewrite — and the user-site
  URL stays in `LEGACY_PLAYER_PAGE_BASE_URLS` for any anchor that still carries it.

# [2026-10-29] - Fixed the IMDb year walk and the TMDb link's position under IMDb

- **The hourly deploy publishes again.** Three tests added with the TMDb link
  work were red on `main`, so the `Update RSS and Deploy Pages` run stopped at
  `Run tests` and the Pages site kept its previous artifact — including the
  `/player/` forwarder. The enricher now implements what those tests specify and
  the suite is green, which lets the deploy upload `player/redirect.html` as
  `/player/index.html` again.
- **IMDb suggestions are walked by year again.** Without an explicit year,
  `_imdb_suggest()` asks for `title year` at the current year and walks back one
  year at a time until a candidate is filed under the year it asked for. The
  year in the response is what selects the hit, so a 2025 release found while
  walking 2026 is not accepted until 2025 is reached. A year whose only
  same-title entry is the wrong medium stops the walk (an older film of the same
  name is a different title), and a single broad search remains the last resort.
- **An explicit year is one request.** When the item carries its own year, that
  year is searched once instead of walking back from the current year, which
  spent up to eleven requests to find the same entry.
- **TMDb sits directly below IMDb.** The TMDb link is inserted after the IMDb
  anchor — the generated one, or a site-provided one that sits later in the
  description — instead of ahead of it in the generated block. The
  `_has_tmdb_link()` guard keeps a re-run from adding a second one.
- **Published items are repaired in place.** Items enriched by the older block
  already carry TMDb above IMDb, and the link guard alone would keep that order
  forever. `_move_tmdb_under_imdb()` moves the anchor below the last IMDb anchor
  and drops the separator it leaves behind; an item with two TMDb anchors above
  IMDb keeps the first, because a leftover above IMDb would re-trigger the
  repair on every run. The move runs at the top of the item loop, ahead of the
  already-enriched skip and of the TMDb lookup, so it costs no API call and an
  item no lookup can resolve is repaired too. It is a no-op once the order is
  right, so the feeds converge instead of being rewritten every hour.

# [2026-10-28] - Fixed the ▶ Play link's parameters and the duplicate EpGuides anchors

- **One EpGuides link per item.** The streaming enricher no longer writes a page
  guessed from the title (`epguides.com/Celebrity+Masterchef/`), which 404s
  because real slugs are space-free CamelCase. `_attach_epguides_link()` is the
  only writer, and `scripts/fix_feeds.py` gained `dedupe_epguides_links()`, which
  drops the guessed form and collapses repeats — so published feeds with two
  anchors repair themselves on the next run.
- **▶ Play now reaches the episode.** `build_player_page_link()` passes
  `season`/`episode` parsed from the item title, and the resolved
  `epguides` slug.
- **Year folded into the title.** The link sends `title=Best Medicine (2026)`
  instead of a separate `year=` parameter the player ignored, so its header and
  trailer search use a disambiguated string.
- **Already-published links upgrade in place.** `_upgrade_player_anchor()`
  rewrites an old href (with `year=`, no episode) once, converging like the
  existing `/find?` → `/title/tt…/` upgrade. The rewrite rebuilds through the
  writer's own `build_player_page_url()`, so the two paths cannot drift apart —
  and re-quotes every value it read out of the old href, which is what keeps a
  percent-encoded `<` or `"` in a published link from coming back as live markup
  in a description.
- **The player page frames its metadata.** The row beside the embed servers is
  grouped by what a frame can hold: EpGuides (TV only) and TMDB are iframe
  buttons first, sharing the player's active state — TMDB straight to
  `/tv/{id}/season/{s}/episode/{e}` for an episode — then IMDb and Trailer as
  button-styled links marked ↗, because neither can be framed (YouTube sends
  `X-Frame-Options: SAMEORIGIN`; IMDb's AWS WAF challenge never completes in a
  third-party iframe — measured 2026-10-28 from a browser capture, `202` →
  `challenge.js` → `verify` → `202` → "Max challenge attempts exceeded"), and an
  external button also offers *Open in new tab*. The info bar shows title, year
  and `S{season}E{episode}`, and query-string ids are allowlisted before they
  reach an iframe `src`.
- **Manual lookup on the player page.** Below the metadata row: TMDb id, IMDb
  id, a Movie/TV select, and Season/episode inputs that appear when TV is
  chosen. The form is prefilled from the current URL and submits new query
  parameters, so any title can be played by id without going through a feed,
  and the result is a shareable link. It accepts only what the page can read
  back (digits, a `tt` id, season and episode as a pair) and refuses when there
  is no id, rather than reloading into its own error state. A stale `title` is
  not carried onto new ids.
- **An enriched item no longer costs a lookup every hour.** The short-circuit
  checked the per-server label tags, which feeds stopped writing when the page
  took over the catalogue — so the condition never settled and every torrent
  item re-ran the enrichment on every run. It now checks for the ▶ Play link
  itself, which settles as soon as the link is written. An item whose id never
  resolves stays in the set by design — it is re-asked against the cached TMDb
  miss (5 days) and writes nothing in the meantime.

# [YYYY-MM-DD] - Added standalone player page link to feed items in all player enrichers and end-to-end tests

- Ensured the `build_player_page_link` function is compliant with the `ruff` linter.

- Fixed any issues identified by `ruff`.

- Updated test suite to ensure all player servers are covered.

- Added `▶ Play` label to `_POSTER_LINK_LABELS` for consistency in feeds.

- Updated `scripts/e2e_player_servers.py` to include all 10 players and mock function to return more reliable info.
