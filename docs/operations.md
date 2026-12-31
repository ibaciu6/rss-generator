# Operations: heartbeat, external trigger, omission windows

The dominant freshness constraint is not the pipeline, it is the
schedule: measured 2026-12-19, GitHub's hourly cron delivered only
~20 scheduled runs in 7 days (gaps median ≈6.5h, max ≈21.7h). Two
external pieces close that gap and make silence visible. Both need a
one-time setup by the repository owner; the in-repo code is already in
place and inert until configured.

## 1. Dead-man's-switch heartbeat

`scripts/heartbeat.py` pings a healthchecks.io-style monitor at the end
of the publish job (`ci_feed_summary.py summary` calls it; success when
generation succeeded, `/fail` when it crashed). If pings stop arriving
-- schedule dead, test step failing every run, workflow disabled --
the monitor alerts. Unset `RSS_HEARTBEAT_URL` means no ping and no
network call.

Setup (healthchecks.io free tier is enough):

1. Create an account at https://healthchecks.io and add a check, e.g.
   name `rss-generator publish`.
2. Period / grace: without an external trigger (below), set
   **Period 1 day, Grace 12 hours** -- that detects a total stop
   without alerting on GitHub's normal multi-hour cron gaps. With the
   hourly external trigger, tighten to **Period 1 hour, Grace
   30 minutes**.
3. Copy the check's ping URL (`https://hc-ping.com/<uuid>`).
4. In the GitHub repo: **Settings → Secrets and variables → Actions →
   New repository secret**, name `RSS_HEARTBEAT_URL`, value the ping
   URL. Treat it as a capability: anyone holding it can ping the
   check, so it goes in secrets, never in the repo.
5. The workflow must pass it to the health-summary step (the pending
   workflow patch adds exactly this):

   ```yaml
       - name: Feed health summary
         env:
           RSS_HEARTBEAT_URL: ${{ secrets.RSS_HEARTBEAT_URL }}
   ```

6. Verify: trigger `update.yml` manually (Actions → Update RSS and
   Deploy Pages → Run workflow); the run log shows
   `Heartbeat ping (success) sent to hc-ping.com.` and the check turns
   green. To test the alert path, pause the check's expected period or
   send one manual fail ping:

   ```bash
   RSS_HEARTBEAT_URL=https://hc-ping.com/<uuid> \
     python scripts/heartbeat.py fail
   ```

## 2. External schedule trigger (optional, for real hourly freshness)

GitHub cron drops most runs; an external scheduler calling the
`workflow_dispatch` API does not. Any cron service works
(cron-job.org free tier, a home server, a Cloudflare Worker cron).
Do **not** add more cron entries to the workflow itself -- coalescing
means they do not help.

Setup:

1. Create a **fine-grained personal access token**
   (GitHub → Settings → Developer settings → Fine-grained tokens):
   - Repository access: only `ibaciu6/rss-generator`.
   - Permissions: **Actions: Read and write** (that is the only one
     `workflow_dispatch` needs; Contents stays read-only/none).
   - Expiry: set a calendar reminder before it lapses; an expired
     token silently returns the pipeline to GitHub-cron freshness
     (the heartbeat above is what makes that visible).
2. In the cron service, create an hourly job (offset from the
   workflow's `:19` cron, e.g. minute `:07`, so the two rarely race;
   the workflow's concurrency group serialises overlaps anyway):
   - URL: `https://api.github.com/repos/ibaciu6/rss-generator/actions/workflows/update.yml/dispatches`
   - Method: `POST`
   - Headers:
     - `Authorization: Bearer <the fine-grained token>`
     - `Accept: application/vnd.github+json`
     - `X-GitHub-Api-Version: 2022-11-28`
     - `Content-Type: application/json`
   - Body: `{"ref": "main"}`
   - Success is HTTP `204 No Content` with an empty body.
3. Tighten the heartbeat period/grace as in step 2 above.
4. Verify: the Actions tab shows hourly `workflow_dispatch` runs, and
   feed `pubDate`s stop bunching into multi-hour batches.

Note: each triggered run is a full scrape (~22 min median). Hourly is
the cadence the reader polling already assumes; do not trigger more
often than every 30 minutes.

## 3. Omission-window audit (2026-12-19)

An item is omitted forever if it enters and leaves a feed's published
window between two successful runs. With cron gaps up to ~22h, every
feed's window should cover ~24h. Measured from the published feeds
(items at cap, span of item dates):

| Feed(s) | Window | Bound |
|---|---|---|
| predb-movies / predb-episodes | >24h each at cap 90 | API limit 100/section; split 2026-12-24 so movies/episodes stop competing for one cap |
| hydrahd, ridomovies, filmehd (×2), serialeonline (×2) | 9–12h at cap 24 | source listing page shows 24; cap = page size, raising the cap alone adds nothing without pagination |
| uindex movies/tv | 10–12h at cap 50 | source top-list size |
| cinejoy-movies | ~13h (20 of cap 25) | source listing size |
| pontv-movies | ~9h, 55 items, no cap | source listing size |
| fsonline, seriale-online, watchtv, moviedb | one listing batch | source listing size |
| b365 (4 items, ~2h), buletin-de-bucuresti (10 items, ~7h) | source RSS window | the source feed itself only carries that many; cap 30 is not the bound. A `posts_per_page` widening was not verified live, so the URL is unchanged |
| edupedu (~47h), thehackernews (~50h), start-up (~53h at cap 20 → cap raised to 30) | >24h | article caps; edupedu kept at 30 for size (trimming is a separate phase) |
| all other article/blog feeds | days to months | — |

Conclusions:

- Article feeds are safe at current caps except the two source-window
  feeds (b365, buletin-de-bucuresti), where only a source-side change
  or a shorter run gap helps.
- Streaming listing feeds are bounded by their source pages, not by
  `max_items`. The real fix is the external trigger above (gap ≤1h
  makes a 9h window ample), not per-site pagination scraping.
- The standing guard is automated: `feed-stats.json` now records each
  feed's `window_hours`, and a feed at cap with a <24h window raises a
  summary-only `omission-risk` alert in the health summary, so a feed
  whose window shrinks is visible without re-auditing by hand.

## 4. start-up.ro egress (decision needed; code ready)

`start-up` was `body: excerpt`: its article pages 403'd the CI
egress address (measured 2026-12-17), so the feed published the
site excerpt (cleaned by its declared `ad_selectors`/`removals`
since Phase D). On 2026-12-31 it was flipped to `body: article` to
retest CI egress on a real publish. If `kept_excerpt` in
`feed-stats.json` falls to 0, the wall has lifted and this section
is done; if it stays above 0, enrichment is keeping the cleaned
excerpt and the ways out below apply, in order of preference:

1. **Allowlist (best, free).** Ask start-up.ro to allowlist the
   pipeline's user agent / GitHub Actions egress, or check whether
   they offer a full-text feed endpoint. (`body: article` is already
   set since 2026-12-31; with an allowlist the next publish should
   show `kept_excerpt` falling to 0.)
2. **Proxy.** Set the repository secret `RSS_GENERATOR_PROXY_URL`
   (Settings → Secrets and variables → Actions) to an HTTP(S) proxy
   URL you control, e.g. `http://user:pass@host:port`. Since Phase D
   generation and enrichment agree on the mode
   (`core.config.effective_body_mode`): with the secret set, excerpt
   flips to article in *both* stages, body-cache stamps are written,
   and only new/changed items are fetched through the proxy — not
   all 30 every run. The workflow patch passes the secret to the
   generate/enrich steps only. Verify on the next run: start-up's
   `fetch_attempts` ≈ new items, `reused` grows thereafter,
   `kept_excerpt` = 0. If the proxy dies, unset the secret and the
   feed falls back to clean excerpts automatically.
3. **Accept excerpts.** No action; Inoreader's own full-text fetch
   covers reading, and the excerpt is now ad-cleaned.

Do not set the proxy secret before the workflow patch lands: the
steps must receive it in their env, and a workflow-wide secret would
also reach `pip install` and the test step.
