"""The player page's metadata row, driven in a real browser.

`tests/test_player_page_link.py` proves the *href* the feeds publish. This proves
what the page built from it, and it is the only guard against the bug the row
exists to avoid: whether a site renders inside a third-party iframe is not
something this page can negotiate, so a refused frame is a blank player with a
correctly built URL. Measured 2026-10-28:

- TMDB and EpGuides render.
- IMDb answers a framed request with its AWS WAF challenge, which loops
  `202 -> challenge.js -> verify -> 202` and ends on "Max challenge attempts
  exceeded" -- while the same request top-level passes.
- youtube.com sends `x-frame-options: SAMEORIGIN`.

So IMDb and Trailer must be new-tab links and EpGuides/TMDB must be iframe
buttons. Asserting the DOM the page builds is also how the query-string
allowlists get a negative case: a hostile `epguides=` must not produce a button.

The page is loaded from `file://` with every network request aborted -- the
assertions are about the elements and the URLs assigned to `player.src`, not
about what those servers answer.
"""
from __future__ import annotations

import functools
import importlib.util
import re
from pathlib import Path

import pytest

PLAYER_PAGE = Path(__file__).resolve().parents[1] / "player" / "index.html"


def _browser_available() -> bool:
    """Chromium is an optional extra here: the suite must still run (skipped)
    where playwright's browser binary was never downloaded."""
    if importlib.util.find_spec("playwright") is None:
        return False
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            p.chromium.launch().close()
    except Exception:  # pragma: no cover - depends on the machine, not the code
        return False
    return True


requires_chromium = pytest.mark.skipif(
    not _browser_available(), reason="playwright chromium is not installed"
)

REPO_ROOT = Path(__file__).resolve().parents[1]
UPDATE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "update.yml"


class TestTheTmdbKeyIsInjectedNotCommitted:
    """The player learns a title from TMDb when the URL has only an id, and TMDb
    needs a key. A key committed to a public repository is a leaked key (and the
    secret scan refuses the push), so the page carries a placeholder and the
    deploy substitutes the repository secret into the published copy."""

    def test_the_page_carries_a_placeholder_not_a_key(self):
        page = PLAYER_PAGE.read_text(encoding="utf-8")
        assert "__PLAYER_TMDB_API_KEY__" in page
        # No 32-hex TMDb-shaped key anywhere: the key in the URL is the leak.
        assert not [
            token for token in re.findall(r"[0-9a-f]{32}", page)
        ], "a TMDb key is committed in player/index.html"

    def test_the_publish_step_substitutes_the_placeholder(self):
        workflow = UPDATE_WORKFLOW.read_text(encoding="utf-8")
        # A dedicated player key (pipeline key only as fallback), substituted
        # by a Python replace -- not sed, whose replacement string a key
        # containing "/" or "&" would corrupt.
        assert "PLAYER_TMDB_API_KEY" in workflow
        assert "inject-player-key" in workflow
        # Substitution must target the published copy, not the tracked page.
        assert "--path .site/player/index.html" in workflow


class TestVidFastDoesNotForceAutoplay:
    """VidFast starts the first embed on page load, before the reader has
    clicked anything, so the frame has no user activation. `?autoPlay=true`
    therefore makes its player call play() into a browser that refuses the
    sound, and VidFast retries muted -- reported as "vidfast media server
    playback is starting muted". Without the parameter the player waits for
    its own play button, whose click is the gesture that lets the video start
    with sound. The mode is not a preference this page can set from outside a
    cross-origin frame, so the URL is the fix."""

    def test_the_page_templates_carry_no_autoplay_parameter(self):
        page = PLAYER_PAGE.read_text(encoding="utf-8")
        entry = re.search(r"\bvidfast: \{(.*?)\},", page, re.S)
        assert entry, "the vidfast server entry is missing from player/index.html"
        assert "autoPlay" not in entry.group(1)
        assert "vidfast.vc/movie/{tmdb}" in entry.group(1)
        assert "vidfast.vc/tv/{tmdb}/{season}/{episode}" in entry.group(1)

    def test_the_python_catalogue_agrees(self):
        from scripts.enrichers.player_servers import PLAYER_SERVERS

        server = PLAYER_SERVERS["vidfast"]
        assert server.movie_url == "https://vidfast.vc/movie/{tmdb}"
        assert server.tv_url == "https://vidfast.vc/tv/{tmdb}/{season}/{episode}"


@requires_chromium
class TestTheTitleWhenTheUrlHasNoTitle:
    """`?tmdb=<id>&type=movie` still owes the tab a title. The repo copy has no
    key, so it must not send the placeholder to TMDb — and the fallback, with the
    id, is what the viewer sees."""

    def test_the_uninjected_page_skips_the_lookup_and_falls_back(self, page):
        requested: list[str] = []
        page.on("request", lambda request: requested.append(request.url))
        page.goto(
            f"{_page_url()}?tmdb=1570488&type=movie", wait_until="domcontentloaded"
        )
        page.wait_for_function(
            "document.title !== 'Player - RSS Generator'", timeout=30000
        )
        assert page.title() == "Movie (1570488) - Player - RSS Generator"
        from urllib.parse import urlsplit
        assert [url for url in requested if urlsplit(url).hostname == "api.themoviedb.org"] == []


@functools.lru_cache(maxsize=1)
def _page_url() -> str:
    return PLAYER_PAGE.resolve().as_uri()


@pytest.fixture
def page(browser):
    page = browser.new_page()
    page.route(
        "http://**", lambda route: route.abort()
    )  # the iframe's embed servers
    page.route("https://**", lambda route: route.abort())
    yield page
    page.close()


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        instance = playwright.chromium.launch()
        yield instance
        instance.close()


def _open(page, query: str) -> None:
    page.goto(f"{_page_url()}?{query}", wait_until="domcontentloaded")
    # Wait for init() to finish, not merely to start: the metadata row is
    # built before the server row and the status line, so waiting on
    # #externalLinks alone let assertions race the rest of init on a slow
    # CI runner (main Tests run 50588118074 failed once on a SHA that
    # passed on the PR and in the publish run). Init is done when the
    # server row exists and either the status line or the error box
    # says what happened (an IMDb-only episode builds no embed URL, so
    # its status line stays empty and the error box carries it).
    page.wait_for_function(
        "document.getElementById('serverButtons').children.length > 0 &&"
        " (document.getElementById('playerStatus').textContent !== '' ||"
        "  document.getElementById('error').style.display === 'block')",
        timeout=30000,
    )
    page.wait_for_selector("#externalLinks > *")


def _row(page) -> list[tuple[str, str]]:
    """The metadata row as ``[(tag, label), ...]`` — tag says which kind."""
    return page.eval_on_selector_all(
        "#externalLinks > *", "els => els.map(e => [e.tagName, e.textContent.trim()])"
    )


def _sequence(page) -> list[str]:
    """The row as ``['button:EpGuides', 'a:IMDb ↗', ...]`` — the grouping is the
    contract, so the tags and the labels are asserted together."""
    return [f"{tag.lower()}:{label}" for tag, label in _row(page)]


def _src(page) -> str:
    return page.evaluate("document.getElementById('player').src")

def _query(page) -> str:
    return page.url.split("?", 1)[1] if "?" in page.url else ""



def _labels(page, tag: str) -> list[str]:
    return [label for t, label in _row(page) if t.lower() == tag]


def _manual(page, query: str):
    """Open the page for the manual-lookup assertions. A bare URL renders no
    metadata row, so this waits on the form instead of ``#externalLinks``.
    The lookup is collapsed while something plays, so expand it the way a
    viewer would before touching its fields."""
    page.goto(f"{_page_url()}?{query}", wait_until="domcontentloaded")
    page.wait_for_selector("#manual", state="attached")
    page.evaluate("document.getElementById('lookup').open = true")


def _row_shown(page) -> bool:
    """The TMDb page-URL row is visible when manual paste/lookup is available."""
    return page.is_visible(".manual-page")


def _tmdb(page) -> None:
    """TMDb can no longer be framed (it blocks cross-site iframes). The
    page-URL row is shown in browse/manual mode; for tests that used to click
    the TMDB frame button, just ensure the row is visible."""
    page.evaluate(
        "() => { document.getElementById('lookup').open = true;"
        " const r=document.querySelector('.manual-page'); if(r) r.hidden=false; }"
    )
    page.wait_for_selector(".manual-page:not([hidden])")


def _await_hint(page, text: str) -> str:
    """Wait until the row says exactly `text`, and return what it says.

    A click can still be in flight when the assertion runs — the clipboard read
    and the frame's locate question are both async — so waiting on the words
    beats a fixed sleep, which is what CI proved by failing one of these.
    """
    page.wait_for_function(
        "t => document.getElementById('manualHint').textContent === t",
        arg=text,
        timeout=30000,
    )
    return page.inner_text("#manualHint")


def _clipboard(page, text: str) -> None:
    """What "Get the TMDb id" falls back to when the page-URL field is empty.
    Chromium only grants `clipboard-read` to an origin it trusts and these pages
    load from `file://`, so the method is replaced rather than permitted — the
    handler is unchanged either way."""
    page.evaluate(
        "text => { navigator.clipboard.readText = () => Promise.resolve(text); }", text
    )


def _navigate_inside_frame(page) -> None:
    """What the page observes when the viewer clicks through inside the frame.

    Measured 2026-11-01 against themoviedb.org: a navigation inside a
    cross-origin frame leaves `src` at the address the embedder assigned and
    `contentWindow.location.href` throws SecurityError, so the only thing that
    crosses the boundary is the frame's `load` event, with no address attached.
    Dispatching that event is exactly the signal the page gets, without the
    network.

    The page counts the one load its own `src` assignment causes and takes every
    later one for the viewer's, so an event dispatched while that first load is
    still outstanding is counted as the page's own. The dispatch therefore
    repeats until the row reports the move — a browser sends one event per
    navigation anyway.
    """
    # 40 x 250ms: on a loaded CI runner the frame's own load can take
    # seconds to land, and 8 dispatches (2s) could all be swallowed as
    # the page's own before the viewer's move is ever reported.
    for _ in range(40):
        page.evaluate(
            "document.getElementById('player').dispatchEvent(new Event('load'))"
        )
        if page.inner_text("#manualHint"):
            return
        page.wait_for_timeout(250)
    raise AssertionError("the page never reported the frame as moved")


TV = (
    "tmdb=156933&imdb=tt17677860&type=tv&season=1&episode=8"
    "&epguides=PresumedInnocent&title=Presumed%20Innocent%20%282024%29"
)
MOVIE = "tmdb=575265&imdb=tt9603208&type=movie&title=Rogue%20Mission%20%282025%29"


@requires_chromium
class TestMetadataRow:
    def test_a_series_groups_the_framable_entries_first(self, page):
        _open(page, TV)

        assert _sequence(page) == [
            "button:EpGuides",
            "a:TMDB ↗",
            "a:TMDb Trailer ↗",
            "a:IMDb ↗",
            "a:Trailer ↗",
        ]

    def test_a_movie_gets_no_epguides_entry_at_all(self, page):
        _open(page, MOVIE)

        assert _sequence(page) == [
            "a:TMDB ↗",
            "a:TMDb Trailer ↗",
            "a:IMDb ↗",
            "a:Trailer ↗",
        ]

    def test_the_tmdb_link_opens_the_episode_page(self, page):
        _open(page, TV)
        tmdb = page.locator("#externalLinks a:text-is('TMDB ↗')")

        assert tmdb.get_attribute("target") == "_blank"
        assert tmdb.get_attribute("href") == "https://www.themoviedb.org/tv/156933/season/1/episode/8"

    def test_the_epguides_button_frames_the_resolved_slug(self, page):
        _open(page, TV)
        page.click("#externalLinks > button:text-is('EpGuides')")

        assert _src(page) == "https://epguides.com/PresumedInnocent/"

    def test_an_underscored_slug_still_frames(self, page):
        """The resolver's own slugs carry underscores — `DoctorWho_2005`,
        `Office_US` — and an allowlist that rejects them silently demotes the
        show to the Google-CSE new-tab search."""
        _open(page, TV.replace("epguides=PresumedInnocent", "epguides=DoctorWho_2005"))
        page.click("#externalLinks > button:text-is('EpGuides')")

        assert _src(page) == "https://epguides.com/DoctorWho_2005/"

    def test_imdb_never_reaches_the_iframe(self, page):
        """The blank-player regression this row exists for: IMDb's bot challenge
        cannot complete in a frame, so its entry must stay a new-tab link."""
        _open(page, TV)
        imdb = page.locator("#externalLinks a[href*='imdb.com']")

        assert imdb.get_attribute("target") == "_blank"
        assert imdb.get_attribute("rel") == "noopener noreferrer"
        assert imdb.get_attribute("href") == "https://www.imdb.com/title/tt17677860/"
        tmdb_href = page.get_attribute("#externalLinks a:text-is('TMDB ↗')", "href")
        assert "imdb.com" not in (tmdb_href or "")

    def test_an_unresolved_slug_falls_back_to_the_site_search_link(self, page):
        _open(page, TV.replace("&epguides=PresumedInnocent", ""))

        # The search link cannot be framed, so it loses the first group's place
        # rather than moving the iframe buttons after it.
        assert _sequence(page) == [
            "a:EpGuides ↗",
            "a:TMDB ↗",
            "a:TMDb Trailer ↗",
            "a:IMDb ↗",
            "a:Trailer ↗",
        ]

    def test_a_hostile_slug_builds_no_button_and_stays_encoded(self, page):
        """Negative case for the query-string allowlist: the payload is not a
        slug, so it must not become an iframe src, and a payload in the title
        stays percent-encoded wherever it is used."""
        payload = "%3Cscript%3Eboom%3C%2Fscript%3E"
        _open(
            page,
            f"tmdb=1&imdb=tt2&type=tv&season=1&episode=2"
            f"&epguides={payload}&title={payload}",
        )

        # No EpGuides button: the TMDb link still carries the episode path.
        assert _labels(page, "button") == []
        assert page.get_attribute("#externalLinks a:text-is('TMDB ↗')", "href") == (
            "https://www.themoviedb.org/tv/1/season/1/episode/2"
        )

        hrefs = page.eval_on_selector_all(
            "#externalLinks a", "els => els.map(e => e.href)"
        )
        assert all("<script>" not in href for href in hrefs)
        # The payload reaches only the two links that quote the title, encoded.
        with_payload = [href for href in hrefs if payload in href]
        assert all("<script>" not in href for href in hrefs)
        assert len(with_payload) == 2

    def test_the_active_state_is_shared_across_both_rows(self, page):
        _open(page, TV)
        page.click("#externalLinks > button:text-is('EpGuides')")

        assert page.locator(".server-btn.active").all_text_contents() == ["EpGuides"]

        page.click("#serverButtons > button:nth-child(2)")

        second = page.locator("#serverButtons > button:nth-child(2)")
        assert page.locator(".server-btn.active").all_text_contents() == [
            second.text_content()
        ]

    def test_open_in_new_window_tracks_the_current_embed(self, page):
        _open(page, TV)
        link = page.locator("#openInNewWindow")
        assert link.is_visible()
        assert link.get_attribute("target") == "_blank"
        assert "noopener" in (link.get_attribute("rel") or "")
        first = link.get_attribute("href")
        assert first and first == page.get_attribute("#player", "src")

        page.click("#serverButtons > button:nth-child(2)")
        assert link.get_attribute("href") == page.get_attribute("#player", "src")
        assert link.get_attribute("href") != first

    def test_the_info_bar_shows_the_folded_title_and_the_episode(self, page):
        """The title is the page H1; the meta line under it carries the
        type, the episode marker and the id."""
        _open(page, TV)

        assert page.inner_text("#titleHeading") == "Presumed Innocent (2024)"
        assert page.inner_text("#info") == "TV • S1E8 • TMDB:156933"


# A series episode with everything a feed link can carry, so stepping can be
# proved to keep the rest of it: the ids, the resolved EpGuides slug and the
# narrowed server row all still name the same title after a step.
EPISODE = (
    "tmdb=156933&imdb=tt17677860&type=tv&season=1&episode=8"
    "&epguides=PresumedInnocent&servers=vidlink"
)


@requires_chromium
class TestEpisodeStepper:
    """A TV episode has neighbours, so the top bar carries
    Previous/Next, coloured to stand out.
    A step is a plain navigation of
    the player's own URL: it changes only the season/episode pair and keeps
    every parameter that still names the same title. A movie, or a series page
    with no episode marker, has no stepper at all — a control that cannot move
    is worse than no control."""

    def test_a_tv_episode_shows_both_buttons(self, page):
        _open(page, EPISODE)

        assert page.is_visible("#episodeNav")
        assert page.locator("#episodeNav button").all_text_contents() == [
            "\u2039 Previous episode",
            "Next episode \u203a",
        ]

    def test_the_stepper_sits_in_the_topbar(self, page):
        """Episode stepping is a playback control, not part of the manual
        lookup: it sits in the top bar, names the current episode between
        the buttons, and the lookup stays collapsed. Setup, a once-only
        job, is not in the top bar any more."""
        _open(page, EPISODE)

        assert page.locator(".topactions #episodeNav").count() == 1
        assert page.locator(".deck #episodeNav").count() == 0
        assert page.locator("#manual #episodeNav").count() == 0
        assert page.locator(".topbar #setupToggle").count() == 0
        assert page.inner_text("#episodeNow") == "S1 · E8"
        stage = page.locator(".stage").bounding_box()
        nav = page.locator("#episodeNav").bounding_box()
        assert nav["y"] + nav["height"] <= stage["y"] + 1
        assert not page.evaluate("document.getElementById('lookup').open")

    def test_the_stepper_buttons_are_coloured_to_stand_out(self, page):
        """Previous is Catppuccin blue, Next green, both bold with crust
        text; a disabled step drops the colour so the season end reads
        as an end."""
        _open(page, EPISODE)

        def style(selector):
            return page.eval_on_selector(
                selector,
                "e => { const c = getComputedStyle(e);"
                " return [c.backgroundColor, c.color, c.fontWeight]; }",
            )

        assert style("#prevEpisode") == ["rgb(137, 180, 250)", "rgb(17, 17, 27)", "700"]
        assert style("#nextEpisode") == ["rgb(166, 227, 161)", "rgb(17, 17, 27)", "700"]

        _open(page, "tmdb=156933&type=tv&season=1&episode=1")
        assert page.is_disabled("#prevEpisode")
        assert style("#prevEpisode")[0] != "rgb(137, 180, 250)"
        assert style("#nextEpisode")[0] == "rgb(166, 227, 161)"

    def test_a_late_frame_load_retracts_the_error_overlay(self, page):
        """An embed can be playing while its document is still loading
        past the 15s timeout (VidFast on Next episode): the timeout
        error must come down when the load event finally fires, hint
        included, instead of sitting over the video."""
        _open(page, EPISODE)
        # Settle the frame first: the aborted embed's own load event can
        # arrive late on a slow runner and would retract the error this
        # test is about to stage, racing the assertion below.
        page.evaluate(
            "() => new Promise(resolve => {"
            " const f = document.getElementById('player');"
            " f.addEventListener('load', resolve, { once: true });"
            " setTimeout(resolve, 2000); f.src = 'about:blank'; })"
        )
        page.evaluate(
            "() => { const e = document.getElementById('error');"
            " e.querySelector('div').textContent ="
            " 'VidFast did not load in the frame.';"
            " document.getElementById('errorHint').hidden = false;"
            " e.style.display = 'block'; }"
        )
        assert page.is_visible("#error")
        page.evaluate(
            "document.getElementById('player')"
            ".dispatchEvent(new Event('load'))"
        )
        assert not page.is_visible("#error")
        assert page.evaluate("document.getElementById('errorHint').hidden")

    def test_next_steps_one_episode_forward(self, page):
        _open(page, EPISODE)

        page.click("#nextEpisode")
        page.wait_for_url(lambda url: "episode=9" in url)

        assert "season=1" in _query(page)
        assert "episode=9" in _query(page)

    def test_previous_steps_one_episode_back(self, page):
        _open(page, EPISODE)

        page.click("#prevEpisode")
        page.wait_for_url(lambda url: "episode=7" in url)

        assert "season=1" in _query(page)
        assert "episode=7" in _query(page)

    def test_stepping_keeps_the_ids_the_slug_and_the_server_row(self, page):
        """The next episode is the same title: dropping `servers=` after one
        click would silently widen the row, and dropping `epguides=` would lose
        the resolved series page."""
        _open(page, EPISODE)

        page.click("#nextEpisode")
        page.wait_for_url(lambda url: "episode=9" in url)

        query = _query(page)
        assert "tmdb=156933" in query
        assert "imdb=tt17677860" in query
        assert "epguides=PresumedInnocent" in query
        assert "servers=vidlink" in query
        assert _src(page) == "https://vidlink.pro/tv/156933/1/9?autoplay=true"

    def test_the_buttons_name_the_episode_they_will_play(self, page):
        _open(page, EPISODE)

        assert page.get_attribute("#prevEpisode", "title") == "Previous episode (S1E7)"
        assert page.get_attribute("#nextEpisode", "title") == "Next episode (S1E9)"

    def test_the_first_episode_of_the_season_has_no_previous(self, page):
        """E1 has no honest predecessor unless TMDb says which episode ended the
        season before it. The repository copy has no key, so the button is
        disabled rather than guessing S0E1."""
        _open(page, "tmdb=156933&type=tv&season=1&episode=1")

        assert page.is_disabled("#prevEpisode")
        assert page.is_enabled("#nextEpisode")

    def test_a_movie_has_no_stepper(self, page):
        _open(page, MOVIE)

        assert not page.is_visible("#episodeNav")

    def test_a_series_page_without_an_episode_has_no_stepper(self, page):
        _open(page, "tmdb=156933&type=tv&season=1")

        assert not page.is_visible("#episodeNav")

    def test_an_imdb_only_episode_steps_without_a_tmdb_id(self, page):
        _open(page, "imdb=tt17677860&type=tv&season=2&episode=3")

        page.click("#nextEpisode")
        page.wait_for_url(lambda url: "episode=4" in url)

        assert "imdb=tt17677860" in _query(page)

    @pytest.mark.parametrize(
        "params, seasons, expected",
        [
            (
                {"season": "2", "episode": "1"},
                [{"season": 1, "episodes": 10}, {"season": 2, "episodes": 8}],
                {
                    "previous": {"season": "1", "episode": "10"},
                    "next": {"season": "2", "episode": "2"},
                },
            ),
            (
                {"season": "2", "episode": "8"},
                [
                    {"season": 1, "episodes": 10},
                    {"season": 2, "episodes": 8},
                    {"season": 3, "episodes": 6},
                ],
                {
                    "previous": {"season": "2", "episode": "7"},
                    "next": {"season": "3", "episode": "1"},
                },
            ),
            (
                {"season": "3", "episode": "6"},
                [
                    {"season": 1, "episodes": 10},
                    {"season": 2, "episodes": 8},
                    {"season": 3, "episodes": 6},
                ],
                # Last known episode, but TMDb counts can lag behind releases:
                # keep Next usable so a real next episode can still be opened.
                {
                    "previous": {"season": "3", "episode": "5"},
                    "next": {"season": "3", "episode": "7"},
                },
            ),
            (
                {"season": "1", "episode": "1"},
                [{"season": 1, "episodes": 10}],
                {"previous": None, "next": {"season": "1", "episode": "2"}},
            ),
        ],
    )
    def test_the_season_list_widens_the_edges(self, page, params, seasons, expected):
        """Counting inside a season is all the page can do without TMDb; the
        season counts are what make the last episode's neighbour the next
        season's first, and E1's the episode that ended the season before."""
        _manual(page, "")

        assert page.evaluate(
            "([params, seasons]) => episodeNeighbours(params, seasons)",
            [params, seasons],
        ) == expected

    def test_without_the_season_list_it_counts_inside_the_season_only(self, page):
        _manual(page, "")

        assert page.evaluate(
            "() => episodeNeighbours({season: '2', episode: '1'}, null)"
        ) == {"previous": None, "next": {"season": "2", "episode": "2"}}


def _fields(page) -> dict[str, str]:
    return page.evaluate(
        "() => Object.fromEntries([...document.getElementById('manual').elements]"
        ".filter(e => e.name).map(e => [e.name, e.value]))"
    )


@requires_chromium
class TestManualLookup:
    def test_the_form_is_prefilled_from_the_current_query(self, page):
        """The form mirrors the URL rather than starting blank, so Load replays
        what the page is already playing."""
        _manual(page, TV)

        assert _fields(page) == {
            "tmdb": "156933",
            "imdb": "tt17677860",
            "type": "tv",
            "season": "1",
            "episode": "8",
            "pageurl": "",
        }

    def test_a_bare_page_still_offers_the_form(self, page):
        _manual(page, "")

        assert _fields(page)["tmdb"] == ""
        assert page.inner_text("#manualHint") == ""

    def test_the_episode_fields_follow_the_type(self, page):
        _manual(page, TV)
        assert page.is_visible("#manualEpisode")
        _manual(page, MOVIE)

        assert not page.is_visible("#manualEpisode")

    def test_picking_tv_reveals_the_episode_fields(self, page):
        _manual(page, MOVIE)
        page.select_option("#manual select[name='type']", "tv")

        assert page.is_visible("#manualEpisode")

    def test_submitting_navigates_to_what_it_types(self, page):
        _manual(page, "")
        page.fill("#manual input[name='tmdb']", "211288")
        page.select_option("#manual select[name='type']", "tv")
        page.fill("#manual input[name='season']", "2")
        page.fill("#manual input[name='episode']", "5")
        page.click("#manual button[type='submit']")
        page.wait_for_url(lambda url: "season=2" in url)

        assert page.url.split("?", 1)[1] == "tmdb=211288&type=tv&season=2&episode=5"
        assert page.inner_text("#titleHeading") == "TV"
        assert page.inner_text("#info") == "S2E5 • TMDB:211288"

    def test_an_id_less_submit_refuses_and_says_why(self, page):
        """Without an id there is nothing to build a server URL from, and the
        page would reload into its own "no parameters" state. The hint is the
        only answer."""
        _manual(page, "")
        page.click("#manual button[type='submit']")

        assert page.inner_text("#manualHint") == "Enter a TMDb or IMDb id."
        assert "tmdb=" not in page.url

    def test_a_non_numeric_id_is_not_a_navigation(self, page):
        """Negative case: the ids are constrained where they are entered, so a
        typed payload never reaches the query string the iframe URLs are built
        from. Chromium blocks the submit on validation instead."""
        _manual(page, "")
        page.fill("#manual input[name='tmdb']", "211288")
        page.fill("#manual input[name='imdb']", "tt<script>")
        page.click("#manual button[type='submit']")

        assert page.evaluate(
            "document.querySelector(\"#manual input[name='imdb']\").validity.patternMismatch"
        )
        assert "script" not in page.url

    def test_a_manual_imdb_only_lookup_reaches_the_player(self, page):
        _manual(page, "")
        page.fill("#manual input[name='imdb']", "tt9603208")
        page.click("#manual button[type='submit']")
        page.wait_for_url(lambda url: "imdb=" in url)

        assert page.url.split("?", 1)[1] == "imdb=tt9603208&type=movie"
        # TMDB is offered even with no TMDb id: it points at the browse
        # list, the page "Get the TMDb id" then reads an id out of. TMDb
        # blocks cross-site iframe requests, so it must be a new-tab link.
        assert _sequence(page) == ["a:TMDB ↗", "a:IMDb ↗"]
        assert page.get_attribute("#externalLinks a:text-is('TMDB ↗')", "href") == (
            "https://www.themoviedb.org/movie"
        )

    def test_a_junk_season_never_reaches_the_query_string(self, page):
        """Negative case for the second layer. Season and episode keep their
        values when the type is flipped back to Movie, and a control that is not
        rendered is not one the browser will validate — so the submit handler
        checks the same allowlists `getParams()` reads with, and refuses."""
        _manual(page, MOVIE.replace("type=movie", "type=tv&season=1&episode=2"))
        payload = '1"><img src=x onerror=alert(1)>'
        page.fill("#manual input[name='season']", payload)
        page.select_option("#manual select[name='type']", "movie")
        url_at_load = page.url

        page.click("#manual button[type='submit']")

        assert page.url == url_at_load, "the junk marker was submitted"
        assert "onerror" not in page.url

        # And the handler's own refusal, with validation bypassed: dispatching the
        # event directly is the only way to reach the JS layer deterministically,
        # because the browser may block the click before the handler runs.
        page.evaluate(
            "document.getElementById('manual')"
            ".dispatchEvent(new Event('submit', {cancelable: true}))"
        )

        assert page.url == url_at_load
        assert page.inner_text("#manualHint") != ""

    def test_the_title_is_not_carried_onto_new_ids(self, page):
        """The header text and the trailer search both come from `title`, and it
        belongs to whatever the ids name. Replay it after swapping the TMDb id
        and the page plays one show under another's name."""
        _manual(page, TV)
        page.fill("#manual input[name='tmdb']", "211288")
        page.click("#manual button[type='submit']")
        page.wait_for_url(lambda url: "tmdb=211288" in url)

        assert "title=" not in page.url and "epguides=" not in page.url
        assert page.inner_text("#info") == "S1E8 • TMDB:211288"
        assert _sequence(page) == [
            "a:TMDB ↗",
            "a:TMDb Trailer ↗",
            "a:IMDb ↗",
        ]


@requires_chromium
class TestDefaultBrowse:
    """Opened with nothing to play, there is nothing to embed. The TMDb browse
    link stays visible as an escape hatch, but the page must not frame TMDb,
    which blocks cross-site iframe requests (the reported "Request blocked")."""

    def _bare(self, page):
        page.goto(_page_url(), wait_until="domcontentloaded")
        page.wait_for_selector("#externalLinks > *")

    def test_the_frame_does_not_load_tmdb(self, page):
        self._bare(page)

        assert _sequence(page) == ["a:TMDB ↗"]
        assert page.get_attribute("#externalLinks a:text-is('TMDB ↗')", "href") == (
            "https://www.themoviedb.org/movie"
        )
        assert not page.is_visible("#player")

    def test_the_server_row_stays_visible_but_disabled(self, page):
        self._bare(page)

        buttons = page.eval_on_selector_all(
            "#serverButtons button",
            "els => els.map(e => [e.textContent.trim(), e.disabled])",
        )
        assert buttons == [
            ["VidFast", True],
            ["cdnm.ink", True],
            ["CineSrc", True],
            ["VidSrc.buzz", True],
            ["VEmbed", True],
            ["MedMedia03", True],
            ["2Embed", True],
            ["Flicky", True],
            ["Embedo", True],
            ["YapGrid", True],
            ["Nxsha", True],
            ["VidSrc", True],
            ["VidAPI", True],
            ["VidLink", True],
        ]
        assert page.locator(".server-btn.active").count() == 0

    def test_the_info_line_says_what_to_do_next(self, page):
        self._bare(page)

        assert page.inner_text("#info") == (
            'Browse TMDb, then use the page URL box to load it here'
        )


@requires_chromium
class TestTmdbTrailer:
    def test_a_movie_links_to_its_tmdb_trailer_list(self, page):
        _open(page, MOVIE)
        link = page.locator("#externalLinks a:text-is('TMDb Trailer ↗')")

        assert link.get_attribute("target") == "_blank"
        assert link.get_attribute("href") == (
            "https://www.themoviedb.org/movie/575265/videos?active_nav_item=Trailers"
        )

    def test_a_series_links_to_the_tv_trailer_path(self, page):
        _open(page, TV)

        assert page.get_attribute("#externalLinks a:text-is('TMDb Trailer ↗')", "href") == (
            "https://www.themoviedb.org/tv/156933/videos?active_nav_item=Trailers"
        )

    def test_no_trailer_link_without_a_tmdb_id(self, page):
        """The path needs an id of TMDb's own: an IMDb-only item has none, and a
        `/movie/tt…/videos` URL is not a page."""
        page.goto(f"{_page_url()}?imdb=tt9603208&type=movie", wait_until="domcontentloaded")
        page.wait_for_selector("#externalLinks > *")

        assert "TMDb Trailer ↗" not in _labels(page, "a")


@requires_chromium
class TestGetTheTmdbId:
    """A TMDb page address becomes player parameters. TMDb blocks cross-site
    iframe requests, so the page cannot frame TMDb to read it live; instead the
    address is pasted into the page URL field, and an empty field falls back to
    the clipboard. The tests keep the manual/clipboard parsing contract."""

    def test_the_button_is_named_for_the_id_it_brings(self, page):
        """"Grab from page" promised the address of the page in the frame, which
        this page cannot see. The label names what the click produces: the TMDb id
        read out of the URL in the box above it."""
        _manual(page, TV)
        _tmdb(page)

        assert page.inner_text("#grabPage") == "Get the TMDb id"

    @pytest.mark.parametrize(
        "clip, expected",
        [
            ("https://www.themoviedb.org/movie/1058424", "tmdb=1058424&type=movie"),
            (
                "https://www.themoviedb.org/movie/1101412-the-magic-brush",
                "tmdb=1101412&type=movie",
            ),
            ("https://www.themoviedb.org/tv/1416", "tmdb=1416&type=tv"),
            (
                "https://www.themoviedb.org/tv/1416-grey-s-anatomy",
                "tmdb=1416&type=tv",
            ),
            (
                "https://www.themoviedb.org/tv/1416-grey-s-anatomy/season/23",
                "tmdb=1416&type=tv&season=23",
            ),
            (
                "https://www.themoviedb.org/tv/1416-grey-s-anatomy/season/23/episode/3",
                "tmdb=1416&type=tv&season=23&episode=3",
            ),
        ],
    )
    def test_a_page_address_reads_into_parameters(self, page, clip, expected):
        _manual(page, "")
        _tmdb(page)
        _clipboard(page, clip)

        page.click("#grabPage")
        page.wait_for_url(lambda url: "tmdb=" in url)

        assert page.url.split("?", 1)[1] == expected

    def test_it_replaces_the_id_already_loaded(self, page):
        """The reported bug: with a TMDb id in the field, Grab used to leave it
        there, because Enter in the address field submitted the lookup form
        instead of grabbing."""
        _manual(page, "tmdb=550&type=movie")
        _tmdb(page)
        _clipboard(
            page, "https://www.themoviedb.org/tv/1416-grey-s-anatomy/season/23/episode/3"
        )

        page.click("#grabPage")
        page.wait_for_url(lambda url: "season=23" in url)

        assert _fields(page) == {
            "tmdb": "1416",
            "imdb": "",
            "type": "tv",
            "season": "23",
            "episode": "3",
            "pageurl": "",
        }
        assert _src(page) == "https://vidfast.vc/tv/1416/23/3"

    def test_a_season_page_loads_without_an_episode(self, page):
        """Half a marker is deliberate here: TMDb has season landing pages, and
        the manual form refuses one only because the feeds never write it."""
        _manual(page, "")
        _tmdb(page)
        _clipboard(page, "https://www.themoviedb.org/tv/1416-grey-s-anatomy/season/23")

        page.click("#grabPage")
        page.wait_for_url(lambda url: "season=" in url)

        assert page.url.split("?", 1)[1] == "tmdb=1416&type=tv&season=23"

    def test_the_id_fields_live_in_the_collapsed_lookup(self, page):
        """The lookup is collapsed while something plays and expands from
        its summary; inside, the id fields and Load share one row."""
        _open(page, TV)
        assert not page.evaluate("document.getElementById('lookup').open")
        assert not page.is_visible("#manual input[name='tmdb']")

        page.click("#lookup summary")
        assert page.is_visible("#manual input[name='tmdb']")
        tmdb = page.locator("#manual input[name='tmdb']").bounding_box()
        load = page.locator("#manual button[type='submit']").bounding_box()
        assert load["x"] > tmdb["x"]
        assert tmdb["height"] >= 44

    def test_the_address_box_and_grab_are_a_row_of_their_own(self, page):
        """The box carries a whole TMDb path, so sharing the ids row pushed the
        lookup off the header. Below the ids, the lookup button comes first and
        the box follows it, both starting at the page's left edge."""
        _manual(page, TV)
        _tmdb(page)
        box = page.locator("#manual input[name='pageurl']").bounding_box()
        grab = page.locator("#grabPage").bounding_box()
        load = page.locator("#manual button[type='submit']").bounding_box()

        assert box["y"] > load["y"] + load["height"] - 1
        assert abs(grab["y"] - box["y"]) < box["height"]
        assert grab["x"] + grab["width"] <= box["x"]
        assert box["width"] > 200

    def test_a_grab_clears_every_field_the_page_was_opened_with(self, page):
        """The resurfaced bug: the id field kept the previous title's values, so a
        later click on Load replayed them. Grab drops all of them and enters only
        what the address says — including the IMDb id and the season pair, which
        the address never mentions."""
        _manual(page, f"{TV}&servers=vidlink")
        _tmdb(page)
        page.fill("#manual input[name='pageurl']", "https://www.themoviedb.org/movie/1058424")

        page.click("#grabPage")
        page.wait_for_url(lambda url: "tmdb=1058424" in url)

        assert _fields(page) == {
            "tmdb": "1058424",
            "imdb": "",
            "type": "movie",
            "season": "",
            "episode": "",
            "pageurl": "",
        }

    def test_load_defers_to_the_address_in_the_box(self, page):
        """Two ways of naming the same title, and the box is the fresher one: a
        click on Load with a stale id field and an address in the box must not
        reload the stale id."""
        _manual(page, "tmdb=550&type=movie")
        _tmdb(page)
        page.fill("#manual input[name='pageurl']", "https://www.themoviedb.org/tv/1416/season/23")

        page.click("#manual button[type='submit']")
        page.wait_for_url(lambda url: "season=23" in url)

        assert page.url.split("?", 1)[1] == "tmdb=1416&type=tv&season=23"

    @pytest.mark.parametrize(
        "clip, hint",
        [
            ("https://example.com/movie/1", "Not a TMDb movie or TV page URL — e.g. https://www.themoviedb.org/movie/1038392"),
            ("", "Paste a TMDb page URL first — e.g. https://www.themoviedb.org/movie/1038392"),
        ],
    )
    def test_a_non_tmdb_clipboard_says_so_and_does_not_move(self, page, clip, hint):
        """Negative case: an address from anywhere else must not become an id,
        and a refusal must not reload the page the viewer is watching."""
        _manual(page, "")
        _tmdb(page)
        _clipboard(page, clip)
        url_before = page.url

        page.click("#grabPage")
        page.wait_for_function(
            "hint => document.getElementById('manualHint').textContent === hint",
            arg=hint,
        )

        assert page.url == url_before
        # Clipboard garbage never lands in the field.
        assert _fields(page)["pageurl"] == ""
        assert page.evaluate("document.activeElement.id") == "manualPageUrl"

    def test_a_stale_clipboard_names_the_page_it_already_plays(self, page):
        """The reported stall: the viewer browses on to another title and clicks
        Grab, but the clipboard still holds the address copied for the previous
        one, so the same id loads again and again and the button looks dead. The
        address is now in the field and the hint says what happened."""
        _manual(page, "tmdb=1058424&type=movie")
        _tmdb(page)
        _clipboard(page, "https://www.themoviedb.org/movie/1058424-the-magic-brush")
        url_before = page.url

        page.click("#grabPage")

        assert _await_hint(page, "Already loaded: movie/1058424") == (
            "Already loaded: movie/1058424"
        )
        assert page.url == url_before
        assert _fields(page)["tmdb"] == "1058424"
        assert _fields(page)["pageurl"] == (
            "https://www.themoviedb.org/movie/1058424-the-magic-brush"
        )

    def test_a_different_address_still_loads_from_the_clipboard(self, page):
        """The other side of the same check: only an address that names the
        current parameters is refused as a no-op."""
        _manual(page, "tmdb=1058424&type=movie")
        _tmdb(page)
        _clipboard(page, "https://www.themoviedb.org/tv/1668-friends")

        page.click("#grabPage")
        page.wait_for_url(lambda url: "tmdb=1668" in url)

        assert page.url.split("?", 1)[1] == "tmdb=1668&type=tv"

    def test_a_lookalike_host_is_not_tmdb(self, page):
        _manual(page, "")
        _tmdb(page)
        _clipboard(page, "https://themoviedb.org.tv.evil.test/movie/666")
        url_before = page.url

        page.click("#grabPage")

        assert _await_hint(page, "Not a TMDb movie or TV page URL — e.g. https://www.themoviedb.org/movie/1038392") == (
            "Not a TMDb movie or TV page URL — e.g. https://www.themoviedb.org/movie/1038392"
        )
        assert page.url == url_before

    def test_the_field_is_read_before_the_clipboard(self, page):
        """The field is the reliable path: it needs no clipboard permission and
        no focus dance, and it is what a viewer reaches for when the framed page
        will not hand over its own address."""
        _manual(page, "")
        _tmdb(page)
        page.fill(
            "#manual input[name='pageurl']",
            "https://www.themoviedb.org/tv/1416-grey-s-anatomy/season/23/episode/3",
        )

        page.click("#grabPage")
        page.wait_for_url(lambda url: "episode=3" in url)

        assert page.url.split("?", 1)[1] == "tmdb=1416&type=tv&season=23&episode=3"
        assert page.inner_text("#manualHint") == ""

    def test_enter_in_the_field_grabs_instead_of_submitting_the_lookup(self, page):
        """The reported bug: the field sits inside the lookup form, so Enter used
        to submit that form — reloading on the id already in the field and
        dropping the URL just pasted."""
        _manual(page, "tmdb=550&type=movie")
        _tmdb(page)
        page.fill("#manual input[name='pageurl']", "https://www.themoviedb.org/movie/1058424")

        page.keyboard.press("Enter")
        page.wait_for_url(lambda url: "tmdb=1058424" in url)

        assert page.url.split("?", 1)[1] == "tmdb=1058424&type=movie"

    def test_a_field_value_that_is_not_an_address_is_refused(self, page):
        """Negative case for the field path, which is unvalidated text: only the
        host and the digit allowlists in `parseTmdbPageUrl` decide what loads, and
        a refusal keeps the loaded ids rather than clearing them."""
        _manual(page, "tmdb=550&type=movie")
        _tmdb(page)
        page.fill("#manual input[name='pageurl']", "https://example.com/movie/1")
        url_before = page.url

        page.click("#grabPage")

        assert _await_hint(page, "Not a TMDb movie or TV page URL — e.g. https://www.themoviedb.org/movie/1038392") == (
            "Not a TMDb movie or TV page URL — e.g. https://www.themoviedb.org/movie/1038392"
        )
        assert page.url == url_before
        assert _fields(page)["tmdb"] == "550"
        # Typing clears the error.
        page.fill("#manual input[name='pageurl']", "themoviedb.org/movie/550")
        assert page.inner_text("#manualHint") == ""

    def test_a_bare_tmdb_url_without_scheme_loads(self, page):
        _manual(page, "")
        _tmdb(page)
        page.fill("#manual input[name='pageurl']", "www.themoviedb.org/tv/1668-friends")
        page.click("#grabPage")
        page.wait_for_url(lambda url: "tmdb=1668" in url)
        assert page.url.split("?", 1)[1] == "tmdb=1668&type=tv"

    def test_a_grab_with_nothing_to_read_keeps_the_lookup(self, page):
        """Empty box + empty clipboard: friendly prompt with example, focus in
        the field, and the loaded ids stay put."""
        _manual(page, TV)
        _tmdb(page)
        _clipboard(page, "")
        url_before = page.url

        page.click("#grabPage")

        assert _await_hint(
            page, "Paste a TMDb page URL first — e.g. https://www.themoviedb.org/movie/1038392"
        ) == "Paste a TMDb page URL first — e.g. https://www.themoviedb.org/movie/1038392"
        assert page.url == url_before
        assert _fields(page)["tmdb"] == "156933"
        assert _fields(page)["pageurl"] == ""
        assert page.evaluate("document.activeElement.id") == "manualPageUrl"

    def test_a_bare_field_falls_back_to_the_clipboard(self, page):
        _manual(page, "")
        _tmdb(page)
        _clipboard(page, "https://www.themoviedb.org/movie/1058424")

        page.click("#grabPage")
        page.wait_for_url(lambda url: "tmdb=1058424" in url)

        assert page.url.split("?", 1)[1] == "tmdb=1058424&type=movie"

    def test_a_later_frame_load_does_not_replace_the_answer(self, page):
        """The refusal is about the state the viewer just asked about; a load that
        arrives after it (a slow redirect, the frame's own error page) must not
        take the words away. CI caught this as a flaky assertion, not as a bug."""
        _manual(page, TV)
        _tmdb(page)
        page.fill("#manual input[name='pageurl']", "https://example.com/movie/1")
        page.click("#grabPage")
        page.wait_for_function(
            "document.getElementById('manualHint').textContent"
            " === 'Not a TMDb movie or TV page URL — e.g. https://www.themoviedb.org/movie/1038392'"
        )

        # Three loads, so at least one is the viewer's whatever the frame's own
        # assignment still owes the counter. Settle two animation frames
        # after each dispatch instead of sleeping a fixed 250ms: a fixed
        # sleep is a guess about runner speed, frames are not.
        for _ in range(3):
            page.evaluate(
                "document.getElementById('player').dispatchEvent(new Event('load'))"
            )
            page.evaluate(
                "() => new Promise(r => requestAnimationFrame("
                "() => requestAnimationFrame(r)))"
            )

        assert page.inner_text("#manualHint") == "Not a TMDb movie or TV page URL — e.g. https://www.themoviedb.org/movie/1038392"

    def test_a_grab_resets_every_parameter_the_page_was_opened_with(self, page):
        """A feed URL, then TMDb, then a different title: only what the grabbed
        page says survives. `imdb`, `epguides`, `title` and `servers` are not
        carried over — they name the old item, the row rebuilds without them, and
        the header stops calling a movie by the previous show's name."""
        _manual(page, f"{TV}&servers=vidlink")
        _tmdb(page)
        _clipboard(page, "https://www.themoviedb.org/movie/1058424-the-magic-brush")

        page.click("#grabPage")
        page.wait_for_url(lambda url: "tmdb=1058424" in url)

        assert page.url.split("?", 1)[1] == "tmdb=1058424&type=movie"
        assert _fields(page) == {
            "tmdb": "1058424",
            "imdb": "",
            "type": "movie",
            "season": "",
            "episode": "",
            "pageurl": "",
        }
        assert _sequence(page) == ["a:TMDB ↗", "a:TMDb Trailer ↗"]
        # The heading names the grabbed title (from its TMDb slug), not
        # the previous show.
        page.wait_for_function(
            "document.getElementById('titleHeading').textContent"
            " === 'The Magic Brush'"
        )
        assert page.inner_text("#info") == "TMDB:1058424"

    def test_grabbing_an_episode_page_from_a_movie_resets_the_other_direction(
        self, page
    ):
        """Same reset with the types flipped, including the episode fields the
        movie item had left empty."""
        _manual(page, MOVIE)
        _tmdb(page)
        _clipboard(
            page, "https://www.themoviedb.org/tv/1416-grey-s-anatomy/season/23/episode/3"
        )

        page.click("#grabPage")
        page.wait_for_url(lambda url: "episode=3" in url)

        assert page.url.split("?", 1)[1] == "tmdb=1416&type=tv&season=23&episode=3"
        assert _fields(page)["imdb"] == ""
        page.click("#lookup summary")  # collapsed again on the new title
        assert page.is_visible("#manualEpisode")


@requires_chromium
class TestPageRowVisibility:
    """The manual lookup is collapsed while something plays -- one tap on
    its summary brings the TMDb URL row back -- and opens itself in browse
    mode, where loading a title is the page's only job."""

    def test_the_row_is_one_tap_away_during_playback(self, page):
        _open(page, TV)

        assert not _row_shown(page)
        page.click("#lookup summary")
        assert _row_shown(page)
        assert _src(page) == "https://vidfast.vc/tv/156933/1/8"

    def test_the_row_remains_available_for_epguides(self, page):
        _open(page, TV)

        page.click("#externalLinks > button:text-is('EpGuides')")
        page.click("#lookup summary")

        assert _src(page) == "https://epguides.com/PresumedInnocent/"
        assert _row_shown(page)

    def test_browse_mode_shows_the_row_for_manual_paste(self, page):
        _open(page, "")

        assert page.evaluate("document.getElementById('lookup').open")
        assert _row_shown(page)
        assert not page.is_visible("#player")


def _server_buttons(page) -> list[str]:
    return page.eval_on_selector_all(
        "#serverButtons button", "els => els.map(e => e.textContent.trim())"
    )


# The same film as MOVIE with the IMDb id left out: everything the feed could
# resolve but the id the two IMDb-slot providers need.
MOVIE_NO_IMDB = "tmdb=575265&type=movie&title=Rogue%20Mission%20%282025%29"


@requires_chromium
class TestImdbSlotServers:
    """VidSrc and VidAPI put the id in the IMDb slot of their embed path. A bare
    TMDb number only reaches those sites as `tt<tmdb>` — a TMDb id wearing an
    IMDb prefix — and the report was that it does not resolve there, so the two
    sit behind every TMDb-playable server but VidLink, and are not offered at
    all without an IMDb id."""

    def test_the_imdb_slot_servers_trail_the_tmdb_servers(self, page):
        _open(page, TV)

        # Everything ahead of the pair plays from a TMDb id alone; only VidLink,
        # restored as the row's last resort, sits behind them.
        assert _server_buttons(page)[-3:-1] == ["VidSrc", "VidAPI"]

    def test_the_row_puts_vidfast_first(self, page):
        """VidFast leads the row, ahead of the popup-free cdnm.ink (2026-11-11).
        MedMedia03, the other popup-free server, keeps the slot VidFast vacated.
        On TV pages, cdnm.ink hides because it serves movies only."""
        _open(page, MOVIE)

        assert _server_buttons(page)[:2] == ["VidFast", "cdnm.ink"]
        assert _server_buttons(page)[5] == "MedMedia03"

        _open(page, TV)
        assert "cdnm.ink" not in _server_buttons(page)
        assert _server_buttons(page)[0] == "VidFast"

    def test_a_named_server_alone_renders_one_button_and_plays(self, page):
        """`?servers=vidlink` narrows the row to the one server — its button is
        drawn (VidLink is back in the row, not hidden) and its embed loads."""
        _open(page, f"{TV}&servers=vidlink")

        assert _server_buttons(page) == ["VidLink"]
        assert _src(page) == "https://vidlink.pro/tv/156933/1/8?autoplay=true"

    def test_a_title_with_only_a_tmdb_id_offers_neither(self, page):
        _open(page, MOVIE_NO_IMDB)

        buttons = _server_buttons(page)
        assert "VidSrc" not in buttons
        assert "VidAPI" not in buttons
        assert len(buttons) == 11

    def test_the_server_that_leads_the_row_still_plays(self, page):
        """The reordered row is not just reshuffled — it still loads its own
        first entry, which is what the frame shows on arrival."""
        _open(page, MOVIE_NO_IMDB)

        assert page.locator(".server-btn.active").all_text_contents() == ["VidFast"]
        assert _src(page) == "https://vidfast.vc/movie/575265"

    def test_an_imdb_id_brings_both_back(self, page):
        _open(page, f"{MOVIE_NO_IMDB}&imdb=tt9603208")

        assert _server_buttons(page)[-3:-1] == ["VidSrc", "VidAPI"]
        assert len(_server_buttons(page)) == 14

    def test_asking_only_for_an_imdb_server_without_an_imdb_id_plays_nothing(self, page):
        """`?servers=` is the e2e override, and an override that survives no more
        than the ids is the empty row the page already knows how to hide — no
        buttons, no frame, no half-built embed."""
        _manual(page, f"{MOVIE_NO_IMDB}&servers=vidapi")

        assert _server_buttons(page) == []
        assert not page.is_visible("#player")



@requires_chromium
class TestOpenInPlayerUserscriptLink:
    def test_the_userscript_link_is_visible_in_setup_panel(self, page):
        _manual(page, "")

        # The setup panel starts collapsed; expand it, then the userscript
        # link inside is visible and carries the external-link attributes.
        page.locator("#setupToggle").click()
        link = page.locator("#openInPlayerScriptLink")
        assert link.is_visible()
        assert link.get_attribute("target") == "_blank"
        assert link.get_attribute("href") == (
            "https://raw.githubusercontent.com/ibaciu6/rss-generator/main/player/tmdb-open-in-player.user.js"
        )

    def test_the_setup_toggle_sits_on_the_epguides_line(self, page):
        """Setup is used once, so it ends the metadata row -- the same
        line as EpGuides -- not the top bar; a peach fill, slightly
        different from the quiet title links beside it, says it is a
        control of this page. The theme picker lives inside its panel,
        hidden until opened, and the panel rises above the button."""
        _open(page, TV)

        assert page.locator(".topbar #setupToggle").count() == 0
        assert page.locator(".deck #setupToggle").count() == 1
        epguides = page.locator("#externalLinks > button:text-is('EpGuides')").bounding_box()
        toggle = page.locator("#setupToggle").bounding_box()
        # Same line: their vertical spans overlap, Setup after EpGuides.
        assert toggle["y"] < epguides["y"] + epguides["height"]
        assert epguides["y"] < toggle["y"] + toggle["height"]
        assert toggle["x"] > epguides["x"]
        assert toggle["height"] >= 44
        style = page.eval_on_selector(
            "#setupToggle",
            "e => { const c = getComputedStyle(e);"
            " return [c.backgroundColor, c.color]; }",
        )
        assert style == ["rgb(250, 179, 135)", "rgb(17, 17, 27)"]
        assert not page.is_visible("#themeSelect")

        page.locator("#setupToggle").click()
        assert page.is_visible("#themeSelect")
        panel = page.locator("#setupPanel").bounding_box()
        theme = page.locator("#themeSelect").bounding_box()
        assert panel["x"] <= theme["x"] < panel["x"] + panel["width"]
        assert panel["y"] <= theme["y"] < panel["y"] + panel["height"]
        assert panel["y"] + panel["height"] <= toggle["y"] + 1

    def test_the_userscript_file_exists_and_targets_tmdb_pages(self):
        script = Path(__file__).resolve().parents[1] / "player" / "tmdb-open-in-player.user.js"
        text = script.read_text()
        assert "@match        https://www.themoviedb.org/*" in text
        assert "Open in RSS Player" in text
        assert "/rss-generator/player/" in text


@requires_chromium
class TestEmbedoServer:
    """embedo.cc is the player StreameX's "Nova" source frames (measured
    2026-12-10). TMDB ids sit in the path for both shapes, so it belongs with
    the TMDb-playable servers rather than behind the IMDb slot."""

    def test_the_movie_embed_uses_the_tmdb_path(self, page):
        _open(page, MOVIE_NO_IMDB)

        page.click("#serverButtons button:text-is('Embedo')")
        assert _src(page) == "https://embedo.cc/embed/movie/575265"

    def test_the_tv_embed_carries_season_and_episode(self, page):
        _open(page, TV)

        page.click("#serverButtons button:text-is('Embedo')")
        assert _src(page) == "https://embedo.cc/embed/tv/156933/1/8"


@requires_chromium
class TestYapGridServer:
    """yapgrid.com (measured 2026-12-10, playing films and episodes framed by
    this page). TMDb ids in the path for both shapes; its series-level page
    502s, so an episode-less TV link falls back to S01E01."""

    def test_the_movie_embed_uses_the_tmdb_path(self, page):
        _open(page, MOVIE_NO_IMDB)

        page.click("#serverButtons button:text-is('YapGrid')")
        assert _src(page) == "https://yapgrid.com/embed/movie/575265"

    def test_the_tv_embed_carries_season_and_episode(self, page):
        _open(page, TV)

        page.click("#serverButtons button:text-is('YapGrid')")
        assert _src(page) == "https://yapgrid.com/embed/tv/156933/1/8"

    def test_a_series_without_an_episode_falls_back_to_the_first(self, page):
        _open(page, "tmdb=156933&type=tv")

        page.click("#serverButtons button:text-is('YapGrid')")
        assert _src(page) == "https://yapgrid.com/embed/tv/156933/1/1"


@requires_chromium
class TestNxshaServer:
    """web.nxsha.app is the player EmbedWave (embedwave.cc) frames (measured
    2026-12-10: films and episodes play framed by this page). The bare host
    nxsha.app 404s the embed path, so `web.` is part of the address; the
    series-level page stalls on "Loading...", so an episode-less TV link falls
    back to S01E01."""

    def test_the_movie_embed_uses_the_tmdb_path(self, page):
        _open(page, MOVIE_NO_IMDB)

        page.click("#serverButtons button:text-is('Nxsha')")
        assert _src(page) == "https://web.nxsha.app/embed/movie/575265"

    def test_the_tv_embed_carries_season_and_episode(self, page):
        _open(page, TV)

        page.click("#serverButtons button:text-is('Nxsha')")
        assert _src(page) == "https://web.nxsha.app/embed/tv/156933/1/8"

    def test_a_series_without_an_episode_falls_back_to_the_first(self, page):
        _open(page, "tmdb=156933&type=tv")

        page.click("#serverButtons button:text-is('Nxsha')")
        assert _src(page) == "https://web.nxsha.app/embed/tv/156933/1/1"



class TestPlayerThemes:
    """The theme picker: five palettes behind data-theme, persisted, with
    Catppuccin Mocha as the default regardless of the system scheme."""

    THEMES = ("dark", "midnight", "slate", "catppuccin", "light")

    @staticmethod
    def _page() -> str:
        return PLAYER_PAGE.read_text(encoding="utf-8")

    def test_every_theme_has_a_palette_and_a_picker_option(self):
        page = self._page()
        for theme in self.THEMES:
            assert f':root[data-theme="{theme}"]' in page, theme
            assert f'<option value="{theme}"' in page, theme
        assert '<option value="catppuccin" selected>' in page
        assert 'id="themeSelect"' in page
        assert 'for="themeSelect"' in page
        # The picker sits inside the Setup panel, not the top bar.
        assert page.index('id="setupPanel"') < page.index('id="themeSelect"')

    def test_catppuccin_is_mocha(self):
        page = self._page()
        block = re.search(
            r':root\[data-theme="catppuccin"\] \{(.*?)\n        \}', page, re.S
        ).group(1)
        for hex_value in ("#11111b", "#181825", "#1e1e2e", "#313244",
                          "#cdd6f4", "#a6adc8", "#cba6f7", "#89b4fa"):
            assert hex_value in block, hex_value

    def test_the_theme_is_applied_before_first_paint(self):
        page = self._page()
        # The early script must precede the stylesheet, or a stored theme
        # flashes the default before it applies.
        assert page.index("rss-player-theme") < page.index("<style>")
        assert "localStorage.setItem('rss-player-theme'" in page


@requires_chromium
class TestPlayerThemesInBrowser:
    def test_the_choice_persists_across_reloads(self, page):
        # First visit defaults to Catppuccin even on a light system scheme.
        page.emulate_media(color_scheme="light")
        _open(page, MOVIE)
        assert page.evaluate("document.documentElement.dataset.theme") == "catppuccin"
        page.locator("#setupToggle").click()
        page.select_option("#themeSelect", "dark")
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        page.select_option("#themeSelect", "catppuccin")
        assert page.evaluate("document.documentElement.dataset.theme") == "catppuccin"
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#externalLinks > *")
        assert page.evaluate("document.documentElement.dataset.theme") == "catppuccin"
        assert page.eval_on_selector("#themeSelect", "el => el.value") == "catppuccin"
        chrome_top = page.evaluate(
            "getComputedStyle(document.documentElement)"
            ".getPropertyValue('--chrome-top').trim()"
        )
        assert chrome_top == "#181825"

    def test_a_bogus_stored_theme_falls_back_to_catppuccin(self, page):
        page.emulate_media(color_scheme="dark")
        _open(page, MOVIE)
        page.evaluate("localStorage.setItem('rss-player-theme', 'neon')")
        page.reload(wait_until="domcontentloaded")
        page.wait_for_selector("#externalLinks > *")
        assert page.evaluate("document.documentElement.dataset.theme") == "catppuccin"


class TestPlayerAccessibility:
    """Static guards for the header's accessibility contract; the browser
    class below proves the parts that only exist once the page runs."""

    @staticmethod
    def _page() -> str:
        return PLAYER_PAGE.read_text(encoding="utf-8")

    def test_the_iframe_is_titled_and_referrer_tightened(self):
        page = self._page()
        assert '<meta name="description"' in page
        assert 'id="player" title="Video player"' in page
        assert 'referrerpolicy="strict-origin-when-cross-origin"' in page
        # Only the permissions playback needs; NO sandbox (regression
        # guard): several media servers detect sandboxing and refuse
        # playback ("please disable sandbox", 2026-12-19), and the
        # embeds need popups-for-login / own-origin storage anyway.
        assert 'allow="autoplay; fullscreen; encrypted-media"' in page
        iframe = page.split('id="player"')[1].split(">")[0]
        assert "sandbox" not in iframe
        # No sandbox attribute anywhere on the page, not just the iframe
        # tag as written today (the word itself stays in the comment
        # that explains why).
        assert "sandbox=" not in page

    def test_open_in_new_window_link_is_present_and_safe(self):
        page = self._page()
        assert 'id="openInNewWindow"' in page
        assert "Open in new window" in page
        link = page.split('id="openInNewWindow"')[1].split(">")[0]
        assert 'target="_blank"' in link
        assert "noopener" in link

    def test_every_manual_input_has_a_label(self):
        page = self._page()
        for field in ("manualTmdb", "manualImdb", "manualType",
                      "manualSeason", "manualEpisodeInput", "manualPageUrl"):
            assert f'for="{field}"' in page, field
            assert f'id="{field}"' in page, field

    def test_status_and_errors_are_live_regions(self):
        page = self._page()
        assert 'id="manualHint" class="manual-hint" role="status" aria-live="polite"' in page
        assert 'id="info" role="status" aria-live="polite"' in page
        assert 'id="loading" role="status" aria-live="polite"' in page
        assert 'id="error" role="alert"' in page
        assert 'aria-label="Embed servers"' in page
        assert 'aria-label="Episode navigation"' in page
        assert 'aria-controls="setupPanel"' in page

    def test_focus_light_theme_and_mobile_layout(self):
        page = self._page()
        assert ":focus-visible" in page
        # Light is a picker theme now, not a system-scheme media query:
        # Catppuccin is the default whatever the system scheme says.
        assert ':root[data-theme="light"]' in page
        assert "@media (prefers-color-scheme: light)" not in page
        assert "@media (max-width: 640px)" in page
        assert "@media (prefers-reduced-motion: reduce)" in page


@requires_chromium
class TestPlayerAccessibilityInBrowser:
    def test_the_active_server_is_pressed_and_moves_with_the_click(self, page):
        _open(page, MOVIE)
        pressed = page.eval_on_selector_all(
            "#serverButtons button",
            "els => els.map(e => e.getAttribute('aria-pressed'))",
        )
        assert pressed[0] == "true"
        assert set(pressed[1:]) == {"false"}
        page.click("#serverButtons > button:nth-child(2)")
        pressed = page.eval_on_selector_all(
            "#serverButtons button",
            "els => els.map(e => e.getAttribute('aria-pressed'))",
        )
        assert pressed[1] == "true"
        assert pressed[0] == "false"

    def test_ids_no_server_can_serve_say_so_instead_of_blanking(self, page):
        """An IMDb-only server asked for with only a TMDb id used to hide the
        frame and the error alike: a blank page that read as broken."""
        _manual(page, f"{MOVIE_NO_IMDB}&servers=vidapi")
        assert _server_buttons(page) == []
        assert page.is_visible("#error")
        assert "No embed server can play" in page.inner_text("#error")


@requires_chromium
class TestPlayerRedesign:
    """The 2026-12-20 redesign: title H1 + meta, video hero, control deck
    with 44px server chips, one-tap try-next-server recovery, collapsed
    manual lookup, episode nav promoted (bottom bar on phones)."""

    def test_try_next_server_cycles_the_row_and_wraps(self, page):
        _open(page, MOVIE)
        first_src = _src(page)
        assert page.is_enabled("#nextServer")

        page.click("#nextServer")
        second = page.locator("#serverButtons > button:nth-child(2)")
        assert second.get_attribute("aria-pressed") == "true"
        assert _src(page) != first_src
        # Open-in-new-window and the status line follow the recovery.
        assert page.get_attribute("#openInNewWindow", "href") == _src(page)
        assert second.text_content() in page.inner_text("#playerStatus")
        assert page.inner_text("#nowServer") == second.text_content()
        # The remembered server follows too, like a chip click.
        assert page.evaluate("localStorage.getItem('rss-player-server')") is not None

        # Walking the whole row wraps back to the first server.
        count = page.locator("#serverButtons button").count()
        for _ in range(count - 1):
            page.click("#nextServer")
        assert _src(page) == first_src
        first = page.locator("#serverButtons > button:nth-child(1)")
        assert first.get_attribute("aria-pressed") == "true"

    def test_try_next_after_epguides_starts_the_row(self, page):
        _open(page, TV)
        page.click("#externalLinks > button:text-is('EpGuides')")
        page.click("#nextServer")
        first = page.locator("#serverButtons > button:nth-child(1)")
        assert first.get_attribute("aria-pressed") == "true"
        assert _src(page) == "https://vidfast.vc/tv/156933/1/8"

    def test_try_next_is_disabled_with_nothing_to_cycle(self, page):
        _open(page, f"{TV}&servers=vidlink")
        assert page.is_disabled("#nextServer")
        _open(page, "")
        assert page.is_disabled("#nextServer")

    def test_server_chips_are_touch_sized_and_not_colour_only(self, page):
        _open(page, MOVIE)
        heights = page.eval_on_selector_all(
            "#serverButtons button", "els => els.map(e => e.getBoundingClientRect().height)"
        )
        assert heights and min(heights) >= 44
        check = page.eval_on_selector(
            "#serverButtons button[aria-pressed='true']",
            "e => getComputedStyle(e, '::before').content",
        )
        assert "\\2713" in check or "✓" in check

    def test_the_episode_nav_stays_in_the_topbar_on_phones(self, page):
        page.set_viewport_size({"width": 390, "height": 844})
        _open(page, EPISODE)
        nav = page.locator("#episodeNav").bounding_box()
        assert page.eval_on_selector(
            "#episodeNav", "e => getComputedStyle(e).position"
        ) != "fixed"
        assert nav["y"] < 120
        assert page.locator(".topbar #setupToggle").count() == 0
        assert page.is_visible("#prevEpisode")
        assert page.is_visible("#nextEpisode")

        page.set_viewport_size({"width": 1280, "height": 800})
        assert page.eval_on_selector(
            "#episodeNav", "e => getComputedStyle(e).position"
        ) != "fixed"

    def test_dpad_order_reaches_controls_before_the_iframe(self, page):
        """Fire TV (Silk, D-pad): servers, try-next, open-in-new-window and
        episode nav come before the embed iframe in DOM/tab order, and the
        lookup summary after it, so focus is never trapped by the frame
        with nowhere to land. Visual order stays stage-first."""
        _open(page, TV)
        order = page.evaluate(
            "() => [...document.querySelectorAll("
            "'a[href], button, select, input, summary, iframe')]"
            ".filter(e => !e.disabled && e.offsetParent !== null)"
            ".map(e => e.id || e.textContent.trim())"
        )
        # The theme picker is inside the closed Setup panel, so a D-pad
        # walk does not land on it until Setup is opened.
        assert "themeSelect" not in order
        keys = ["prevEpisode", "nextEpisode",
                "nextServer", "openInNewWindow", "player"]
        positions = [order.index(k) for k in keys]
        assert positions == sorted(positions), order
        # Server chips precede try-next; lookup summary follows the frame.
        assert order.index("VidLink") < order.index("nextServer")
        assert order.index("player") < order.index("Load another title")
        # Setup ends the metadata row: the walk reaches it with the
        # title links, after EpGuides and before the frame.
        assert order.index("EpGuides") < order.index("setupToggle")
        assert order.index("setupToggle") < order.index("player")
        stage = page.locator(".stage").bounding_box()
        deck = page.locator(".deck").bounding_box()
        assert stage["y"] < deck["y"]

    def test_focus_ring_is_tv_visible(self, page):
        """4px outline plus halo on plain :focus (Silk spatial navigation
        does not always match :focus-visible)."""
        _open(page, MOVIE)
        page.focus("#nextServer")
        style = page.eval_on_selector(
            "#nextServer",
            "e => { const c = getComputedStyle(e);"
            " return [c.outlineWidth, c.outlineStyle, c.boxShadow]; }",
        )
        assert style[0] == "4px" and style[1] == "solid"
        assert style[2] != "none"


@requires_chromium
class TestFireTvMode:
    """Fire TV Stick (2026-12-20): VidFast renders black there while
    CineSrc plays, so a Fire TV user agent (AFT model code, "Fire TV",
    Silk) puts CineSrc first and defaults to it. No embed exposes a
    quality parameter and cross-origin quality cannot be forced, so the
    status line names that limit instead of pretending to set it."""

    FIRE_TV_UA = (
        "Mozilla/5.0 (Linux; Android 9; AFTMM Build/PS7663) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Silk/126.1.20 "
        "Chrome/126.0.0.0 Safari/537.36"
    )

    def _fire_tv_page(self, browser):
        context = browser.new_context(user_agent=self.FIRE_TV_UA)
        page = context.new_page()
        page.route("http://**", lambda route: route.abort())
        page.route("https://**", lambda route: route.abort())
        return context, page

    def test_cinesrc_leads_and_plays_on_fire_tv(self, browser):
        context, page = self._fire_tv_page(browser)
        try:
            _open(page, MOVIE)
            assert _server_buttons(page)[0] == "CineSrc"
            assert page.locator(".server-btn.active").all_text_contents() == [
                "CineSrc"
            ]
            assert _src(page) == "https://cinesrc.st/embed/movie/575265"
            status = page.inner_text("#playerStatus")
            assert "Fire TV mode" in status
            assert "quality is chosen inside the embed" in status
        finally:
            context.close()

    def test_a_desktop_remembered_server_does_not_drag_fire_tv_back(
        self, browser
    ):
        context, page = self._fire_tv_page(browser)
        try:
            page.add_init_script(
                "localStorage.setItem('rss-player-server', 'vidfast')"
            )
            _open(page, MOVIE)
            assert page.locator(".server-btn.active").all_text_contents() == [
                "CineSrc"
            ]
        finally:
            context.close()

    def test_an_explicit_fire_tv_choice_is_remembered_separately(
        self, browser
    ):
        context, page = self._fire_tv_page(browser)
        try:
            _open(page, MOVIE)
            page.click("#serverButtons > button:text-is('VidFast')")
            assert (
                page.evaluate(
                    "localStorage.getItem('rss-player-server-firetv')"
                )
                == "vidfast"
            )
            _open(page, MOVIE)
            assert page.locator(".server-btn.active").all_text_contents() == [
                "VidFast"
            ]
        finally:
            context.close()

    def test_no_fire_tv_note_off_the_stick(self, page):
        _open(page, MOVIE)
        assert "Fire TV mode" not in page.inner_text("#playerStatus")
        assert _server_buttons(page)[0] == "VidFast"
