"""Independently enableable content modules for a feed item.

Each module owns one bit of an item's body (the air date, the poster, the plot
synopsis, the play link, the trailer, the magnet download, IMDb, TMDb,
EpGuides) and declares where
that bit belongs: a **lead** module goes above the poster, the **poster** is the
item's anchor, a **body** module sits in the prose between poster and links, and
a **tail** module goes after the body with the other links.

A feed lists the modules it wants in ``config/sites.yaml``::

    content_modules: [air-date, poster, play]

Omitting the key falls back to the category profile's modules
(core/profiles.py, via :func:`default_modules`). An explicit empty list
disables every module for that feed.

The composer is a placement pass, not a generator. The streaming enricher writes
each fragment once; this pass claims it back from wherever the source put it and
lays the enabled modules out in one canonical order. Disabling a module never
deletes content: it only stops that bit from being generated and placed. That
matters for article feeds, where the first image is an illustration and the
site's own links belong to the prose.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from html import unescape
from typing import Literal

ModuleSlot = Literal["lead", "poster", "body", "tail"]

def _player_labels() -> tuple[str, ...]:
    """Every label the enricher has ever written for a play link.

    The player-page link is labelled ``▶ Play`` now; older items can still carry
    one of the per-server anchors (``CineSrc``, ``VidSrc``, …). They are all the
    same module, so the composer has to recognise every published spelling.
    """
    # VidNest is removed from the registries (dead since 2026-10) but
    # its label stays claimable so an old item's anchor still layouts.
    labels = ["▶ Play", "VidNest"]
    try:
        from scripts.enrichers.player_servers import EMBED_SERVERS
    except ImportError:  # pragma: no cover - direct module use without the package
        return tuple(labels)
    labels.extend(server.guard.removesuffix("</b>") for server in EMBED_SERVERS.values())
    return tuple(dict.fromkeys(labels))


@dataclass(frozen=True)
class ContentModule:
    """One independently enableable piece of an item body."""

    name: str
    slot: ModuleSlot
    #: Anchor labels this module claims back from the body, if it is a tail bit.
    labels: tuple[str, ...] = ()


# Registry order is the layout order: a lead module first, the poster next, then
# tail modules in the order their links should read.
CONTENT_MODULES: tuple[ContentModule, ...] = (
    ContentModule(name="air-date", slot="lead"),
    ContentModule(name="poster", slot="poster"),
    # The synopsis is generated from TMDb's overview and written into the item's
    # prose. It has no anchor to claim: the composer leaves it in the body.
    ContentModule(name="synopsis", slot="body"),
    ContentModule(name="play", slot="tail", labels=_player_labels()),
    ContentModule(name="trailer", slot="tail", labels=("Trailer",)),
    # The magnet anchor is written by the fix stage (fix_magnet_download_link)
    # for items whose own <link> is a magnet URI; claiming it here puts it in
    # the secondary button row instead of wherever that stage left it.
    ContentModule(name="magnet", slot="tail", labels=("Magnet",)),
    ContentModule(name="imdb", slot="tail", labels=("IMDb",)),
    ContentModule(name="tmdb", slot="tail", labels=("TMDb",)),
    ContentModule(name="epguides", slot="tail", labels=("EpGuides",)),
)

MODULE_BY_NAME: dict[str, ContentModule] = {m.name: m for m in CONTENT_MODULES}
MODULE_NAMES: tuple[str, ...] = tuple(MODULE_BY_NAME)


def known_modules() -> list[str]:
    """Names accepted by ``content_modules:`` (for config validation)."""
    return list(MODULE_NAMES)



def default_modules(
    *,
    kind: str | None = None,
    category: str | None = None,
    enhance_mode: str | None = None,
    player_servers: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    """The modules a feed gets when it does not configure ``content_modules``.

    Delegates to the profile registry (core/profiles.py): the category
    profile decides, ``enhance_mode``/``player_servers`` override. An
    unknown category raises, as it does at config load.
    """
    from core.profiles import resolve_profile

    return resolve_profile(
        category=category,
        kind=kind,
        enhance_mode=enhance_mode,
        player_servers=player_servers,
    ).content_modules


def resolve_modules(
    configured: tuple[str, ...] | list[str] | None,
    *,
    kind: str | None = None,
    category: str | None = None,
    enhance_mode: str | None = None,
    player_servers: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    """Resolve a feed's configured module list, or its defaults when absent.

    ``None`` means "not configured"; ``()`` means "configured as empty, so run
    nothing". An explicit list keeps the caller's tail order (so a site can put
    Trailer before ▶ Play) while lead/poster modules stay in their fixed slots.
    """
    if configured is None:
        return default_modules(
            kind=kind,
            category=category,
            enhance_mode=enhance_mode,
            player_servers=player_servers,
        )
    # Validate names here as well as in core.config so a direct caller fails
    # loudly instead of silently dropping a typo.
    unknown = [name for name in configured if name not in MODULE_BY_NAME]
    if unknown:
        raise ValueError(
            f"unknown content module(s) {sorted(unknown)}; known: {sorted(MODULE_BY_NAME)}"
        )
    # Keep the caller's relative order for tail modules, but drop duplicates.
    return tuple(dict.fromkeys(str(name).strip() for name in configured))


def module_enabled(modules: tuple[str, ...] | None, name: str) -> bool:
    """Whether `name` runs for this feed.

    ``None`` means "no module list supplied" (a direct caller that predates the
    registry); treat that as every module enabled, which is the old behaviour.
    """
    return modules is None or name in modules


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------

_IMG_TAG_RE = re.compile(r"<img\s[^>]*>", re.IGNORECASE)
# The poster may be wrapped in the player link (finalise_item does that);
# the wrap is part of the poster unit, not a tail link to claim.
_POSTER_UNIT_RE = re.compile(
    r'<a\b[^>]*href="[^"]*/player/\?[^"]*"[^>]*>\s*<img\s[^>]*>\s*</a>'
    r"|<img\s[^>]*>",
    re.IGNORECASE,
)
_FEED_LINKS_RE = re.compile(
    r'<(?:p|table)\s+class="feed-links"[^>]*>.*?</(?:p|table)>',
    re.IGNORECASE | re.DOTALL,
)
_ANCHOR_RE = re.compile(r"<a\b[^>]*>.*?</a>", re.IGNORECASE | re.DOTALL)
# The empty-body fallback paragraph finalise_item appends (audit #5).
# It is generated furniture like the air date: the composer claims it
# and re-places it after the link row, where finalise wrote it, so
# enrich -> fix -> enrich converges instead of moving it every run.
_FEED_FALLBACK_RE = re.compile(
    r'<p\s+class="feed-fallback">.*?</p>', re.IGNORECASE | re.DOTALL
)
_FEED_DAY_RE = re.compile(
    r'(?:<br\s*/?>\s*)?<p id="feed-day">.*?</p>', re.IGNORECASE | re.DOTALL
)
_EDGE_BR_RE = re.compile(
    r"^(?:\s*<br\s*/?>)+\s*|\s*(?:<br\s*/?>\s*)+$", re.IGNORECASE
)
_BR_RUN_RE = re.compile(r"<br\s*/?>(?:[ \t\r\n]*<br\s*/?>)+", re.IGNORECASE)

# Remove a stray one-word episode title only in the narrow generated-feed shape
# where it appears between a break and the break that starts the body paragraph.
# The negative lookahead protects the conventional "Body" label.
_EPISODE_NAME_RE = re.compile(
    r"<br\s*/?>\s*(?!Body\b)[^\s<]+?(?=<br\s*/?>\s*(?:<p\b|$))", re.IGNORECASE
)
_LEADING_BR_RE = re.compile(r"^(?:\s*<br\s*/?>\s*)+", re.IGNORECASE)


def _anchor_text(anchor: str) -> str:
    return unescape(re.sub(r"<[^>]+>", "", anchor)).strip()


def air_date_html(value: str | None) -> str:
    """The generated air-date paragraph for a date string, or "" without one.

    Accepts the RFC 2822 spelling a feed's ``<pubDate>`` uses and an ISO date,
    because a legacy item may carry either. Only the date part is published.
    """
    if not value:
        return ""
    text = value.strip()
    parsed: datetime | None = None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return ""
    return (
        f'<p id="feed-day"><strong>Air date:</strong> '
        f"{parsed.strftime('%Y-%m-%d')}</p>"
    )


def _clean_body(text: str) -> str:
    """Drop the breaks left behind when fragments were lifted out of the body.

    Removing the poster, the date and a run of links leaves the `<br>` junctions
    that separated them. Collapsing runs is deterministic, so re-running the
    composer cannot add one more break per pass (the bug that made the air-date
    pass grow a `<br>` on every run of a poster feed).
    """
    # Separators left behind when a "Play · Trailer · IMDb" row is claimed
    # anchor by anchor: a run of middots with no words between breaks.
    text = re.sub(
        r"(?:<br\s*/?>)?\s*(?:·\s*){2,}(?=<br\s*/?>|<p\b|$)", "", text
    )
    text = _EDGE_BR_RE.sub("", text.strip())
    text = _BR_RUN_RE.sub("<br>", text)
    return text.strip()



# Play and Trailer are the primary actions: large Catppuccin buttons directly
# under the poster. Inoreader strips/overrides inline background+color on
# anchors (verified 2026-12-23: padding/font-size survived, colours did
# not), so each button is an email-style table cell: the presentational
# ``bgcolor`` attribute carries the colour where CSS is dropped, and the
# inline styles stay for readers that honour them. Dark text on pastel
# reads on light and dark reader themes alike.
_PRIMARY_MODULES = frozenset({"play", "trailer"})
_BUTTON_STYLE = (
    "display:inline-block;padding:12px 26px;margin:8px 10px 8px 0;"
    "border-radius:8px;font-size:18px;font-weight:700;line-height:1.2;"
    "text-decoration:none;color:#1e1e2e;background:{bg};"
)
_BUTTON_BG = {"play": "#a6e3a1", "trailer": "#cba6f7"}
# Every other generated action link (Magnet, IMDb, TMDb, EpGuides) is a
# smaller button in a row directly under Play/Trailer, so all of an item's
# actions sit together under the poster instead of trailing the body.
_SECONDARY_BUTTON_STYLE = (
    "display:inline-block;padding:6px 14px;margin:4px 8px 4px 0;"
    "border-radius:6px;font-size:14px;font-weight:600;line-height:1.2;"
    "text-decoration:none;color:#1e1e2e;background:{bg};"
)
_SECONDARY_BUTTON_BG = {
    "magnet": "#fab387",
    "imdb": "#f9e2af",
    "tmdb": "#89b4fa",
    "epguides": "#94e2d5",
}


def secondary_button_style(module: str) -> str:
    """Inline style for a secondary action button (Magnet/IMDb/TMDb/EpGuides).

    Shared with the fix stage, which writes the Magnet anchor before the
    composer claims it, so the two never drift apart.
    """
    return _SECONDARY_BUTTON_STYLE.format(bg=_SECONDARY_BUTTON_BG[module])
_ANCHOR_OPEN_RE = re.compile(r"<a\b[^>]*>", re.IGNORECASE)
_STYLE_ATTR_RE = re.compile(r'\sstyle="[^"]*"', re.IGNORECASE)
_B_STYLE_RE = re.compile(r'(<b)\s+style="[^"]*"(\s*>)', re.IGNORECASE)


def _button_anchor(anchor: str, module: str) -> str:
    """Restyle a claimed action anchor as a button cell, idempotently.

    Play/Trailer get the large primary button; every other claimed link
    (Magnet, IMDb, TMDb, EpGuides) gets the smaller secondary one. The
    anchor text stays exactly the label (``▶ Play``, ``Trailer``, ...) so
    label-based claiming and the native reader's button extraction keep
    working; the colour lives on the cell's ``bgcolor`` as well as in the
    inline styles, for readers that drop CSS backgrounds.
    """
    if module in _PRIMARY_MODULES:
        bg = _BUTTON_BG[module]
        style = _BUTTON_STYLE.format(bg=bg)
        cell_padding = "0"
        radius = "8px"
    else:
        bg = _SECONDARY_BUTTON_BG[module]
        style = secondary_button_style(module)
        cell_padding = "0"
        radius = "6px"

    def restyle(match: re.Match[str]) -> str:
        opening = _STYLE_ATTR_RE.sub("", match.group(0))
        return opening[:-1] + f' style="{style}">'

    anchor = _ANCHOR_OPEN_RE.sub(restyle, anchor, count=1)
    anchor = _B_STYLE_RE.sub(r"\1\2", anchor)
    return (
        f'<td bgcolor="{bg}" align="center" '
        f'style="background:{bg};border:none;border-radius:{radius};'
        f'padding:{cell_padding};text-align:center;">{anchor}</td>'
    )


def _button_row(cells: list[str]) -> str:
    """One button row as a table.

    The anchor's own padding (which Inoreader keeps) gives the button its
    bulk and the cell's ``bgcolor`` paints that whole box, so the cell
    itself needs no padding -- adding it would double-pad in readers
    that honour CSS.
    """
    return (
        '<table class="feed-links" border="0" cellpadding="0" '
        'cellspacing="8" style="border-collapse:separate;'
        'border-spacing:8px 4px;margin:4px 0;"><tr>'
        + "".join(cells)
        + "</tr></table>"
    )


def compose_description(
    desc: str,
    modules: tuple[str, ...] | None,
    *,
    pub_date: str | None = None,
) -> str:
    """Lay an item's enabled content modules out in their canonical order.

    ``modules`` is the resolved list for the feed. ``None`` leaves the
    description untouched: an article feed, or a caller that predates the
    registry, must not have its prose reordered. An empty tuple is also a
    no-op -- with no modules there is no layout to impose.
    """
    if not desc or not modules:
        return desc

    enabled = [name for name in modules if name in MODULE_BY_NAME]
    if not enabled:
        return desc

    spans: list[tuple[int, int]] = []
    poster = ""
    date_paragraph = ""

    if module_enabled(modules, "poster"):
        img_match = _POSTER_UNIT_RE.search(desc)
        if img_match:
            poster = img_match.group(0)
            spans.append((img_match.start(), img_match.end()))

    if module_enabled(modules, "air-date"):
        date_match = _FEED_DAY_RE.search(desc)
        if date_match:
            # The leading `<br>` belongs to the paragraph's slot, not the
            # paragraph: keeping it would put a stray break above the date every
            # time the composer lifts the date to the top.
            date_paragraph = _LEADING_BR_RE.sub("", date_match.group(0))
            spans.append((date_match.start(), date_match.end()))
        else:
            date_paragraph = air_date_html(pub_date)
    else:
        # The air date is the pipeline's own paragraph, not the source's text, so
        # disabling the module also retires the copy a previous run generated.
        # Site prose is never matched here: the marker id is ours.
        for date_match in _FEED_DAY_RE.finditer(desc):
            spans.append((date_match.start(), date_match.end()))

    links: list[str] = []
    primary_links: list[str] = []
    claimed_labels: set[str] = set()
    for name in enabled:
        module = MODULE_BY_NAME[name]
        if module.slot != "tail":
            continue
        # A module that follows one with the same label (none today) would have
        # nothing left to claim; the guard keeps that honest.
        labels = set(module.labels) - claimed_labels
        claimed = False
        for match in _ANCHOR_RE.finditer(desc):
            if _anchor_text(match.group(0)) in labels:
                if name in _PRIMARY_MODULES:
                    primary_links.append(_button_anchor(match.group(0), name))
                else:
                    links.append(_button_anchor(match.group(0), name))
                spans.append((match.start(), match.end()))
                claimed = True
        if claimed:
            claimed_labels.update(labels)

    fallback_match = _FEED_FALLBACK_RE.search(desc)
    fallback = fallback_match.group(0) if fallback_match else ""
    if fallback_match:
        spans.append((fallback_match.start(), fallback_match.end()))

    body = desc
    for start, end in sorted(spans, key=lambda span: span[0], reverse=True):
        body = body[:start] + body[end:]
    body = _FEED_LINKS_RE.sub("", body)
    # Remove the isolated episode-name fragment without touching HTML body copy.
    body = _EPISODE_NAME_RE.sub("", body)
    body = _clean_body(body)

    pieces: list[str] = []
    if date_paragraph:
        pieces.append(date_paragraph)
    if poster:
        pieces.append(poster)

    if pieces:
        out = "<br>".join(pieces)
        # Play/Trailer are the two links actually clicked, and the eye goes
        # poster -> buttons, so they sit directly under the poster as large
        # buttons. The other action links (Magnet, IMDb, TMDb, EpGuides)
        # follow as a row of smaller buttons under them, before the body,
        # so every action is in one place.
        if primary_links:
            out += _button_row(primary_links)
        if links:
            out += _button_row(links)
        if body:
            out += "<br>" + body
        if fallback:
            out += fallback
        return out

    # No lead/poster module claimed anything. The body may still carry a poster
    # that a disabled poster module must not delete; it is left exactly where it
    # was, and only the enabled tail links are moved to the end.
    out = body
    if primary_links or links:
        buttons = ""
        if primary_links:
            buttons += _button_row(primary_links)
        if links:
            buttons += _button_row(links)
        # A poster the disabled poster module left in the body still anchors
        # the buttons; without one they lead, where they cannot be missed.
        img = _POSTER_UNIT_RE.search(out)
        out = out[: img.end()] + buttons + out[img.end() :] if img else buttons + out
    if fallback:
        out += fallback
    return out


def strip_air_date(desc: str) -> str:
    """Remove the generated air-date paragraph (used by feeds that disable it)."""
    return _FEED_DAY_RE.sub("", desc or "").strip()
