from __future__ import annotations

import hashlib
import html as _html
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import unescape

import elementpath
from bs4 import BeautifulSoup
from dateutil import parser as date_parser
from lxml import etree, html

from core.logging_utils import get_logger

logger = get_logger(__name__)


@dataclass
class ParsedItem:
    title: str
    link: str
    description: str | None
    pub_date: datetime | None
    categories: list[str] = field(default_factory=list)
    # Byline as the source feed states it (dc:creator / author), when it
    # does. Dropping it here is how author went 100% -> 0% on 14 sites:
    # the article enricher then had to re-derive it from the article page,
    # and for syndicated feeds there is no article fetch at all.
    author: str | None = None
    # Stable item identity when the link is not stable (PreDB: the
    # representative release's info link changes as groups re-post).
    # None = GUID is the link, as everywhere else.
    guid: str | None = None


_DC_CREATOR_TAG = "{http://purl.org/dc/elements/1.1/}creator"
# RSS <author> is specified as an email, conventionally "mail (Name)".
_AUTHOR_EMAIL_RE = re.compile(r"^[^()\s]+@[^()\s]+\s*\((.+)\)$")


# Byline placeholders themes ship when no author is set (audit #9:
# apador/hackingpassion "Author" on every item). A placeholder is worse
# than no byline -- it reads as a person named Author in the reader.
_PLACEHOLDER_AUTHORS = frozenset({
    "author", "admin", "administrator", "editor", "staff", "unknown",
    "anonymous", "n/a", "none", "the editors", "webmaster", "root",
    "user", "default", "guest", "contributor",
})

# A username-shaped byline: "daniel.tomoni" / "brian_krebs". The person
# is real, only the formatting is a login name.
_USERNAME_AUTHOR_RE = re.compile(r"^([A-Za-zÀ-ſ]{2,})[._]([A-Za-zÀ-ſ]{2,})$")
# CamelCase login with no space: "BrianKrebs".
_CAMEL_AUTHOR_RE = re.compile(r"^([A-Z][a-zÀ-ſ]{2,})([A-Z][a-zÀ-ſ]{2,})$")
_BRAND_AUTHOR_SUFFIXES = frozenset({
    "news", "newswire", "wire", "times", "post", "daily", "blog",
    "media", "press", "journal", "herald", "tribune", "gazette",
    "chronicle", "observer", "guardian", "labs", "team", "staff",
})


def clean_author(raw: str | None) -> str | None:
    """A publishable byline from a source-feed author string, else None.

    Rejects bare emails, profile URLs and theme placeholders (not
    bylines), unwraps the "mail (Name)" RSS convention, humanises a
    username-shaped byline ("daniel.tomoni" -> "Daniel Tomoni",
    "BrianKrebs" -> "Brian Krebs"), and caps the length like the
    article enricher's extractor does. A single lowercase handle
    ("hoinaru") is kept as-is: it is the blog's own name for its
    author, and inventing a fuller name would be fabrication.
    """
    value = re.sub(r"\s+", " ", (raw or "")).strip()
    match = _AUTHOR_EMAIL_RE.match(value)
    if match:
        value = match.group(1).strip()
    if not value or "@" in value or value.lower().startswith(("http://", "https://")):
        return None
    if value.lower().strip(".") in _PLACEHOLDER_AUTHORS:
        return None
    username = _USERNAME_AUTHOR_RE.match(value)
    if username:
        value = f"{username.group(1).title()} {username.group(2).title()}"
    else:
        camel = _CAMEL_AUTHOR_RE.match(value)
        # "BrianKrebs" is a login; "CyberNewswire" is a wire service's
        # name. A news-noun second half means brand, not a surname.
        if camel and camel.group(2).lower() not in _BRAND_AUTHOR_SUFFIXES:
            value = f"{camel.group(1)} {camel.group(2)}"
    return value[:120]


def clean_categories(raw: Iterable[str | None]) -> list[str]:
    """Source category terms, bounded and deduped.

    Real categories are carried through publication (the preservation
    gate) unless a module explicitly replaces them -- streaming genres
    are added alongside, never instead. Free tags are not categories:
    callers drop the terms a source itself labels as tags (WordPress
    ``domain="post_tag"``, WP REST ``taxonomy: post_tag``) before they
    reach here, because publishing them made every tag a <category> in
    Inoreader (1,149 distinct values). Publication additionally caps
    how many of these ship per item (core.feed.MAX_ITEM_CATEGORIES);
    the bound here keeps the parsed list itself sane for the
    blocked_categories filter, which runs before publication.
    """
    out: list[str] = []
    seen: set[str] = set()
    for term in raw:
        value = re.sub(r"\s+", " ", term or "").strip()[:80]
        if value and value.lower() not in seen:
            seen.add(value.lower())
            out.append(value)
        if len(out) >= 10:
            break
    return out


def _is_tag_taxonomy(value: str | None) -> bool:
    """True when a source labels a term as a free tag, not a category.

    WordPress RSS states it in the ``domain`` attribute
    (``domain="category"`` vs ``domain="post_tag"``), WP REST in the
    term's ``taxonomy``, Atom in the category ``scheme``. A term with
    no taxonomy stated is kept -- most non-WordPress feeds state none,
    and the publication cap bounds those.
    """
    taxonomy = (value or "").strip().lower()
    return taxonomy in {"post_tag", "tag", "tags"} or taxonomy.endswith(
        ("/post_tag", "#post_tag", "/tag", "#tag")
    )


def _fallback_author(node: ET.Element) -> str | None:
    """Byline from the tags some feeds use instead of dc:creator/author.

    Namespace-agnostic on the local name: ``itunes:author``,
    ``media:credit``, an Atom ``<author><name>`` embedded in RSS, or a
    ``dc:creator`` under a prefix ElementTree expanded differently.
    First non-empty wins; ``clean_author`` still vets the value.
    """
    for child in node:
        local = child.tag.rsplit("}", 1)[-1].lower() if isinstance(child.tag, str) else ""
        if local in ("creator", "author", "credit"):
            if child.text and child.text.strip():
                return child.text
            for sub in child:
                sub_local = (
                    sub.tag.rsplit("}", 1)[-1].lower()
                    if isinstance(sub.tag, str) else ""
                )
                if sub_local == "name" and sub.text and sub.text.strip():
                    return sub.text
    return None


_MEDIA_NS = "{http://search.yahoo.com/mrss/}"


def _source_image_url(node: ET.Element) -> str | None:
    """The item's declared image (media:content/thumbnail, enclosure).

    Many feeds state the lead image only here, not in the body; dropping
    it is how image coverage fell 100% -> 13% on the-register. Only
    http(s) URLs are carried, and the caller escapes the attribute.
    """
    candidates: list[str] = []
    for tag in (f"{_MEDIA_NS}content", f"{_MEDIA_NS}thumbnail"):
        for el in node.findall(tag):
            medium = (el.get("medium") or "").lower()
            mime = (el.get("type") or "").lower()
            if tag.endswith("thumbnail") or medium == "image" or mime.startswith("image/"):
                candidates.append(el.get("url") or "")
    for el in node.findall("enclosure"):
        if (el.get("type") or "").lower().startswith("image/"):
            candidates.append(el.get("url") or "")
    for url in candidates:
        url = url.strip()
        if url.lower().startswith(("http://", "https://")) and '"' not in url:
            return url
    return None


def _with_source_image(description: str | None, image_url: str | None) -> str | None:
    """Prepend the declared source image when the body shows none."""
    if not image_url or (description and "<img" in description.lower()):
        return description
    tag = f'<img src="{_html.escape(image_url, quote=True)}">'
    return tag + (description or "")


class ParserError(Exception):
    pass


class Parser:
    """
    HTML parser using lxml (XPath) with BeautifulSoup as a helper when needed.
    """

    def parse_items(
        self,
        html_content: str,
        item_selector: str,
        title_selector: str,
        link_selector: str,
        description_selector: str | None = None,
        date_selector: str | None = None,
        allow_empty_title: bool = False,
        title_transform: str | None = None,
        category_selector: str | None = None,
    ) -> list[ParsedItem]:
        try:
            # Handle potential encoding issues and parse
            parser = html.HTMLParser(encoding='utf-8')
            root = html.fromstring(html_content.encode('utf-8'), parser=parser)
        except Exception as exc:
            logger.error("parser.html_parse_failed", error=str(exc))
            raise ParserError("Failed to parse HTML") from exc

        items_nodes = self._select_nodes(root, item_selector)

        parsed_items: list[ParsedItem] = []
        for node in items_nodes:
            try:
                title_parts = self._select_values(node, title_selector)
                link_parts = self._select_values(node, link_selector)

                if not link_parts:
                    continue

                title = self._normalize_text(str(title_parts[0])) if title_parts else ""
                if title and title_transform == "title_case":
                    title = title.title()
                link = self._normalize_text(str(link_parts[0]))

                if not title and not allow_empty_title:
                    continue

                description: str | None = None
                if description_selector:
                    desc_parts = self._select_values(node, description_selector)
                    if desc_parts:
                        # For description, we might want to keep the raw HTML if it's complex
                        description = "".join(map(str, desc_parts)).strip()
                
                pub_date: datetime | None = None
                if date_selector:
                    date_parts = self._select_values(node, date_selector)
                    if date_parts:
                        parsed_dt = self._try_parse_date(self._normalize_text(str(date_parts[0])))
                        pub_date = parsed_dt

                categories: list[str] = []
                if category_selector:
                    cat_parts = self._select_values(node, category_selector)
                    categories = clean_categories(str(c) for c in cat_parts)

                parsed_items.append(
                    ParsedItem(
                        title=title,
                        link=link,
                        description=description,
                        pub_date=pub_date,
                        categories=categories,
                    )
                )
            except Exception as e:
                logger.warning("parser.item_extraction_failed", error=str(e))
                continue

        logger.info("parser.items_parsed", count=len(parsed_items))
        return parsed_items

    _ATOM_NS = "{http://www.w3.org/2005/Atom}"

    def parse_rss_items(self, xml_content: str) -> list[ParsedItem]:
        try:
            root = ET.fromstring(xml_content)
        except ET.ParseError as exc:
            logger.error("parser.rss_parse_failed", error=str(exc))
            raise ParserError("Failed to parse RSS XML") from exc

        tag = root.tag
        if (isinstance(tag, str) and tag.endswith("}feed")) or tag == "feed":
            return self._parse_atom_items(root)

        parsed_items = []
        content_tag = "{http://purl.org/rss/1.0/modules/content/}encoded"
        for node in root.findall(".//item"):
            title = self._normalize_text(self._html_to_text(node.findtext("title") or ""))
            link = self._normalize_text(node.findtext("link") or node.findtext("guid") or "")
            description = node.findtext(content_tag) or node.findtext("description")
            pub_date_text = self._normalize_text(node.findtext("pubDate") or "")
            pub_date = self._try_parse_date(pub_date_text) if pub_date_text else None
            author = clean_author(
                node.findtext(_DC_CREATOR_TAG)
                or node.findtext("author")
                or _fallback_author(node)
            )
            categories = clean_categories(
                el.text
                for el in node.findall("category")
                if not _is_tag_taxonomy(el.get("domain"))
            )
            description = _with_source_image(
                description.strip() if description else None,
                _source_image_url(node),
            )

            if not title or not link:
                continue

            parsed_items.append(
                ParsedItem(
                    title=title,
                    link=link,
                    description=description,
                    pub_date=pub_date,
                    categories=categories,
                    author=author,
                )
            )

        logger.info("parser.rss_items_parsed", count=len(parsed_items))
        return parsed_items

    def _parse_atom_items(self, root: ET.Element) -> list[ParsedItem]:
        ns = self._ATOM_NS
        parsed_items: list[ParsedItem] = []

        for node in root.findall(f"{ns}entry"):
            title = self._normalize_text(
                self._html_to_text(node.findtext(f"{ns}title") or "")
            )
            link = ""
            for link_node in node.findall(f"{ns}link"):
                href = link_node.get("href", "")
                rel = link_node.get("rel", "alternate")
                if href and rel in ("alternate", None):
                    link = self._normalize_text(href)
                    break
            if not link:
                link = self._normalize_text(node.findtext(f"{ns}id") or "")

            description = self._clean_atom_description(
                node.findtext(f"{ns}content")
            )
            pub_text = self._normalize_text(
                node.findtext(f"{ns}published") or node.findtext(f"{ns}updated") or ""
            )
            pub_date = self._try_parse_date(pub_text) if pub_text else None
            author = clean_author(node.findtext(f"{ns}author/{ns}name"))
            categories = clean_categories(
                el.get("label") or el.get("term")
                for el in node.findall(f"{ns}category")
                if not _is_tag_taxonomy(el.get("scheme"))
            )
            description = _with_source_image(description, _source_image_url(node))

            if not title or not link:
                continue

            parsed_items.append(
                ParsedItem(
                    title=title,
                    link=link,
                    description=description,
                    pub_date=pub_date,
                    categories=categories,
                    author=author,
                )
            )

        logger.info("parser.atom_items_parsed", count=len(parsed_items))
        return parsed_items

    @staticmethod
    def _clean_atom_description(content_value: str | None) -> str | None:
        """Strip Reddit's "submitted by /u/x [link] [comments]" boilerplate.

        Reddit's Atom ``<content>`` is a single line that repeats the author
        and navigation links already implied by the entry itself. Drop those
        anchors and the ``submitted by`` line; return ``None`` when nothing
        meaningful remains.
        """
        if not content_value:
            return None
        soup = BeautifulSoup(content_value, "html.parser")
        for anchor in soup.find_all("a"):
            if anchor.get_text(" ", strip=True).lower() in ("[link]", "[comments]"):
                anchor.decompose()
        text = soup.get_text(" ", strip=True)
        text = re.sub(r"(?i)^submitted by\s+.*$", "", text).strip()
        return text or None

    def parse_wordpress_posts(self, json_content: str) -> list[ParsedItem]:
        try:
            payload = json.loads(json_content)
        except json.JSONDecodeError as exc:
            logger.error("parser.wordpress_json_parse_failed", error=str(exc))
            raise ParserError("Failed to parse WordPress JSON") from exc

        if not isinstance(payload, list):
            raise ParserError("Unexpected WordPress API payload")

        parsed_items: list[ParsedItem] = []
        for post in payload:
            if not isinstance(post, dict):
                continue

            title = self._normalize_text(
                self._html_to_text(self._wordpress_rendered_field(post.get("title")))
            )
            link = self._normalize_text(str(post.get("link") or ""))
            description = self._wordpress_description(post)
            date_value = self._normalize_text(str(post.get("date_gmt") or post.get("date") or ""))
            pub_date = self._try_parse_date(date_value) if date_value else None
            embedded = post.get("_embedded") if isinstance(post.get("_embedded"), dict) else {}
            authors = embedded.get("author") if isinstance(embedded, dict) else None
            author = clean_author(
                str(authors[0].get("name") or "")
                if isinstance(authors, list) and authors and isinstance(authors[0], dict)
                else None
            )

            if not title or not link:
                continue

            terms = embedded.get("wp:term") if isinstance(embedded, dict) else None
            categories = clean_categories(
                term.get("name")
                for group in (terms if isinstance(terms, list) else [])
                for term in (group if isinstance(group, list) else [])
                if isinstance(term, dict)
                and not _is_tag_taxonomy(str(term.get("taxonomy") or ""))
            )
            parsed_items.append(
                ParsedItem(
                    title=title,
                    link=link,
                    description=description,
                    pub_date=pub_date,
                    categories=categories,
                    author=author,
                )
            )

        logger.info("parser.wordpress_items_parsed", count=len(parsed_items))
        return parsed_items

    def parse_ical(self, ical_content: str) -> list[ParsedItem]:
        """Parse iCal feed content into ParsedItems.

        Expected to contain VEVENT components with at least SUMMARY (title),
        DTSTART (date/time), and URL (or LOCATION) for the episode link. The
        method extracts these fields, normalises text, and returns a list of
        ParsedItem objects. Missing fields are tolerated: items without a title
        or link are skipped.

        DESCRIPTION is deliberately not published. In TVmaze's calendar it is
        the episode *name* ("Lean Girls"), not a body: relaying it put a bare
        name between the poster and the player link. The title already names
        the show and the SxxEyy marker, and an iCal event has no article body
        to fall back on.
        """
        try:
            from icalendar import Calendar
        except Exception as exc:
            logger.error("parser.ical_import_failed", error=str(exc))
            raise ParserError("Failed to import icalendar for iCal parsing") from exc
        try:
            cal = Calendar.from_ical(ical_content)
        except Exception as exc:
            logger.error("parser.ical_parse_failed", error=str(exc))
            raise ParserError("Failed to parse iCal content") from exc
        parsed_items: list[ParsedItem] = []
        for component in cal.walk():
            if component.name != "VEVENT":
                continue
            # title
            title_raw = component.get('SUMMARY')
            if not title_raw:
                continue
            title = self._normalize_text(str(title_raw))
            # link – try URL, then LOCATION
            link_raw = component.get('URL') or component.get('LOCATION')
            link = self._normalize_text(str(link_raw)) if link_raw else ''
            if not link:
                continue
            # description is ignored on purpose (see the docstring): an iCal
            # DESCRIPTION is the episode name, and publishing it leaked that
            # name into the item body as stray prose.
            # pub_date from DTSTART
            pub_date = None
            dt = component.get('DTSTART')
            if dt:
                try:
                    pub_date = dt.dt if hasattr(dt, 'dt') else None
                except Exception:
                    pub_date = None
            parsed_items.append(ParsedItem(
                title=title,
                link=link,
                description=None,
                pub_date=pub_date,
                categories=["tv", "episode"]
            ))
        logger.info("parser.ical_items_parsed", count=len(parsed_items))
        return parsed_items

    def parse_tmdb_json(self, json_content: str, item_path: str = "results", 
                        title_field: str = "title", link_field: str = "id",
                        poster_field: str = "poster_path", date_field: str = "release_date",
                        name_field: str = "name", air_date_field: str = "first_air_date",
                        link_base: str = "https://www.themoviedb.org") -> list[ParsedItem]:
        """Parse TMDB JSON API response into ParsedItems.
        
        Args:
            json_content: Raw JSON string from TMDB API
            item_path: Path to items array (default: "results")
            title_field: Field for movie title (default: "title")
            link_field: Field for ID to build link (default: "id")
            poster_field: Field for poster path (default: "poster_path")
            date_field: Field for movie release date (default: "release_date")
            name_field: Field for TV show name (default: "name")
            air_date_field: Field for TV first air date (default: "first_air_date")
            link_base: Base URL for TMDB links
            
        Returns:
            List of ParsedItem objects
        """
        try:
            payload = json.loads(json_content)
        except json.JSONDecodeError as exc:
            logger.error("parser.tmdb_json_parse_failed", error=str(exc))
            raise ParserError("Failed to parse TMDB JSON") from exc

        if not isinstance(payload, dict):
            raise ParserError("Unexpected TMDB API payload: not an object")

        items = payload.get(item_path, [])
        if not isinstance(items, list):
            raise ParserError(f"TMDB API {item_path} is not a list")

        parsed_items: list[ParsedItem] = []
        for item in items:
            if not isinstance(item, dict):
                continue

            # Determine if movie or TV show
            is_tv = "first_air_date" in item or "name" in item
            title = item.get(title_field) if not is_tv else item.get(name_field)
            if not title:
                continue

            title = self._normalize_text(title)
            
            # Build TMDB link
            item_id = item.get(link_field)
            if not item_id:
                continue
            if is_tv:
                link = f"{link_base}/tv/{item_id}"
                date_str = item.get(air_date_field) or ""
            else:
                link = f"{link_base}/movie/{item_id}"
                date_str = item.get(date_field) or ""

            pub_date = self._try_parse_date(date_str) if date_str else None

            # Build description with poster
            poster_path = item.get(poster_field)
            description_parts = []
            if poster_path:
                poster_url = f"https://image.tmdb.org/t/p/w500{poster_path}"
                description_parts.append(
                    f'<img src="{poster_url}" style="width:300px;height:auto;max-height:450px;object-fit:contain;display:block;border-radius:4px;">'
                )
            
            description = "<br>".join(description_parts) if description_parts else None

            parsed_items.append(
                ParsedItem(
                    title=title,
                    link=link,
                    description=description,
                    pub_date=pub_date,
                )
            )

        logger.info("parser.tmdb_items_parsed", count=len(parsed_items))
        return parsed_items

    def parse_tvmaze_schedule(self, json_content: str) -> list[ParsedItem]:
        """Parse TVmaze schedule JSON into ParsedItems.

        Handles both /schedule (show at item.show) and /schedule/web
        (show at item._embedded.show) shapes.

        Args:
            json_content: Raw JSON string from TVmaze API (root-level array)

        Returns:
            List of ParsedItem objects with episode titles like "Show S01E02"
        """
        try:
            items = json.loads(json_content)
        except json.JSONDecodeError as exc:
            logger.error("parser.tvmaze_json_parse_failed", error=str(exc))
            raise ParserError("Failed to parse TVmaze JSON") from exc

        if not isinstance(items, list):
            raise ParserError("Unexpected TVmaze schedule payload: not an array")

        parsed_items = []
        for item in items:
            if not isinstance(item, dict):
                continue

            # Episode data
            show_name = None
            poster_url = None
            season = item.get("season")
            number = item.get("number")
            airdate = item.get("airdate")
            episode_url = item.get("url")

            # Show data location differs between /schedule and /schedule/web
            show = item.get("show")
            if show is None:
                embedded = item.get("_embedded")
                if isinstance(embedded, dict):
                    show = embedded.get("show")

            if isinstance(show, dict):
                show_name = show.get("name")
                image = show.get("image")
                if isinstance(image, dict):
                    poster_url = image.get("medium")

            if not show_name:
                continue

            # Build title: "Show Name S{season}E{number}"
            if season is not None and number is not None:
                title = f"{show_name} S{season:02d}E{number:02d}"
            else:
                title = show_name

            link = episode_url or (show.get("url") if isinstance(show, dict) else None)
            if not link:
                continue

            pub_date = self._try_parse_date(airdate) if airdate else None

            # Build description with poster only.
            # The episode name is already part of the title ("Show S01E02 - Name")
            # and must not also appear as a standalone <p> in the description,
            # which would render as stray text between the link block and EpGuides.
            description_parts = []
            if poster_url:
                safe_poster = _html.escape(poster_url, quote=True)
                description_parts.append(
                    f'<img src="{safe_poster}" style="width:300px;height:auto;max-height:450px;object-fit:contain;display:block;border-radius:4px;">'
                )

            description = "<br>".join(description_parts) if description_parts else None

            parsed_items.append(
                ParsedItem(
                    title=title,
                    link=link,
                    description=description,
                    pub_date=pub_date,
                    categories=["tv", "episode"],
                )
            )

        logger.info("parser.tvmaze_items_parsed", count=len(parsed_items))
        return parsed_items

    # Release-name tags that mark a row as not a watchable release:
    # internal encodes and NFO-only reposts. Matched as whole tokens so a
    # title containing the letters does not trip the filter.
    _PREDB_DROP_TAGS = (
        "INTERNAL", "READNFO", "DIRFIX", "NFOFIX", "SAMPLEFIX",
        # Cinema captures are not the curated signal this feed carries.
        "CAM", "HDCAM", "HDTS", "TELESYNC", "TELECINE",
    )

    def parse_predb(self, json_content: str) -> list[ParsedItem]:
        """Parse a PreDB.net API response into ParsedItems.

        Metadata only: title is the scene release name, link is the
        predb.net info page, description is section/group/size. No
        download, magnet or NFO links are carried. Nuked rows
        (status != 0) and INTERNAL/READNFO-style tags are dropped here;
        cross-section dedupe/capping is `curate_predb_items`.
        """
        try:
            payload = json.loads(json_content)
        except json.JSONDecodeError as exc:
            raise ParserError("Failed to parse PreDB JSON") from exc
        if not isinstance(payload, dict):
            raise ParserError("Unexpected PreDB payload: not an object")
        if payload.get("status") != "success":
            # "No results found" is a legitimate empty section, not a
            # failure; anything else is an API error worth surfacing.
            if payload.get("results") == 0:
                return []
            raise ParserError(f"PreDB API error: {payload.get('message')!r}")
        rows = payload.get("data") or []
        if not isinstance(rows, list):
            raise ParserError("PreDB API data is not a list")

        parsed: list[ParsedItem] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            release = self._normalize_text(str(row.get("release") or ""))
            if not release:
                continue
            if row.get("status") not in (0, "0", None):
                continue  # nuked / otherwise flagged
            tokens = {t.upper() for t in re.split(r"[.\-_ ]+", release)}
            if tokens & set(self._PREDB_DROP_TAGS):
                continue
            # Info-page link only, and only the documented /rls/ path:
            # a hostile or drifted payload must not turn the feed into
            # a link farm.
            url = str(row.get("url") or "")
            if not url.startswith("/rls/") or '"' in url or " " in url:
                continue
            link = f"https://predb.net{url}"
            pretime = row.get("pretime")
            pub_date = None
            if isinstance(pretime, (int, float)) and pretime > 0:
                pub_date = datetime.fromtimestamp(pretime, tz=UTC)
            section = self._normalize_text(str(row.get("section") or ""))
            group = self._normalize_text(str(row.get("group") or ""))
            size_mb = row.get("size")
            parts = [p for p in (section, group) if p]
            if isinstance(size_mb, (int, float)) and size_mb > 0:
                parts.append(
                    f"{size_mb / 1024:.1f} GB" if size_mb >= 1024
                    else f"{size_mb:.0f} MB"
                )
            parsed.append(ParsedItem(
                title=release,
                link=link,
                description=" · ".join(parts) or None,
                pub_date=pub_date,
                categories=clean_categories([section]),
                # Stable GUID from the dedupe key, not the representative
                # release's link: a newer same-quality group (or a quality
                # upgrade) changes the link, and GUID=link made the same
                # film reappear unread. One-time reshuffle on adoption.
                guid=self.predb_guid(release),
            ))
        logger.info("parser.predb_items_parsed", count=len(parsed))
        return parsed

    @classmethod
    def predb_guid(cls, title: str) -> str:
        digest = hashlib.sha256(
            cls._predb_dedupe_key(title).encode("utf-8")
        ).hexdigest()[:32]
        return f"predb:{digest}"

    @staticmethod
    def _predb_dedupe_key(title: str) -> str:
        """Normalised title+year (movies) / title+season-episode (TV).

        Everything from the year or SxxExx marker on is release
        furniture (quality/source/codec/group) that differs between
        dupes of the same title; the marker itself stays in the key so
        distinct episodes and remakes survive.
        """
        flat = re.sub(r"[._\-]+", " ", title).lower()
        match = re.search(r"\b(s\d{1,2}(?:e\d{1,3})?)\b", flat)
        if match:
            return f"{flat[:match.start()].strip()} {match.group(1)}"
        match = re.search(r"\b(19|20)\d{2}\b", flat)
        if match:
            return flat[:match.end()].strip()
        return flat.strip()

    @staticmethod
    def _predb_quality_rank(title: str) -> int:
        upper = title.upper()
        rank = 0
        for marker, score in (("2160P", 40), ("1080P", 30), ("720P", 20)):
            if marker in upper:
                rank += score
                break
        for marker, score in (("BLURAY", 8), ("REMUX", 7), ("WEB-DL", 6),
                              ("WEBRIP", 4), ("HDTV", 2)):
            if marker in upper:
                rank += score
                break
        return rank

    @staticmethod
    def predb_is_tv(item: ParsedItem) -> bool:
        """TV if the section is TV-* or the title carries Sxx(Eyy).

        Both signals: an x265 TV pack can surface in the X265 section
        (marker catches it) and a date-based special can lack the
        marker (section catches it). Section rides in categories.
        """
        if any(c.upper().startswith("TV") for c in item.categories):
            return True
        flat = re.sub(r"[._\-]+", " ", item.title).lower()
        return re.search(r"\bs\d{1,2}(?:e\d{1,3})?\b", flat) is not None

    @classmethod
    def curate_predb_items(
        cls, items: list[ParsedItem], cap: int = 25,
        kind: str | None = None,
    ) -> list[ParsedItem]:
        """Merge section results into the curated feed list.

        `kind` movie/series filters to that media type BEFORE dedupe
        and cap, so the split feeds each fill their own cap instead
        of competing for one (2026-12-24); None/release keeps all.
        Dedupe by title+year/season keeping the best quality (newest
        wins ties), then newest-first capped at `cap`.
        """
        if kind == "movie":
            items = [i for i in items if not cls.predb_is_tv(i)]
        elif kind == "series":
            items = [i for i in items if cls.predb_is_tv(i)]
        best: dict[str, ParsedItem] = {}
        for item in items:
            key = cls._predb_dedupe_key(item.title)
            current = best.get(key)
            if current is None:
                best[key] = item
                continue
            rank_new = (cls._predb_quality_rank(item.title),
                        item.pub_date or datetime.min.replace(tzinfo=UTC))
            rank_cur = (cls._predb_quality_rank(current.title),
                        current.pub_date or datetime.min.replace(tzinfo=UTC))
            if rank_new > rank_cur:
                best[key] = item
        curated = sorted(
            best.values(),
            key=lambda i: i.pub_date or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
        return curated[:cap] if cap > 0 else curated

    # --- Release-variant dedupe (uIndex) -------------------------------
    # uIndex's top listing carries every quality of a title as its own
    # row (720p/1080p/2160p WEBRip...), so a 50-item feed held ~21
    # films. Collapse to the best-quality row per title identity, the
    # way curate_predb_items does for PreDB, but with a key/rank tuned
    # to uIndex naming (bracket tags, year-before-SxxExx, CAM rows,
    # seeders in the description). PreDB's key is deliberately NOT
    # reused: changing it would churn its already-stable GUIDs.

    @staticmethod
    def _release_dedupe_key(title: str) -> str:
        """Normalised title+year (movies) / title+season-episode (TV).

        Everything from the identity marker on is release furniture.
        The movie year is the LAST year that is followed by furniture
        (quality/source/bracket/end), so a year inside the title
        ("Blade Runner 2049 2021 1080p", "1917 2019 1080p") is not
        mistaken for the release year. A year before SxxExx
        ("Yellowstone 2018 S03E09" vs "Yellowstone S03E09") is show
        furniture and dropped. Multi-episode markers (S18E04E05) stay
        whole so they do not collapse into the single episode.
        """
        flat = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        match = re.search(r"\b(s\d{1,2}(?:e\d{1,3})+|s\d{1,2})\b", flat)
        if match:
            head = re.sub(r"\b(19|20)\d{2}\b", " ", flat[: match.start()])
            return f"{' '.join(head.split())} {match.group(1)}"
        years = list(re.finditer(r"\b(19|20)\d{2}\b", flat))
        furniture = (
            r"(?:\d{3,4}p|4k|uhd|bluray|bdrip|brrip|web|hdtv|dvdrip|"
            r"hdts|cam|repack|proper|multi|vostfr|dual|hc|v\d)\b"
        )
        chosen = None
        for year in years:
            rest = flat[year.end():].strip()
            if not rest or re.match(furniture, rest):
                chosen = year  # keep scanning: last such year wins
        if chosen is not None:
            return flat[: chosen.end()].strip()
        if years:
            return flat[: years[-1].end()].strip()
        return flat

    @staticmethod
    def _release_quality_rank(item: ParsedItem) -> tuple[int, int]:
        """(quality, seeders) -- higher is the row worth keeping.

        Resolution dominates, source breaks the tier, CAM/TS rows are
        penalised below any clean lower resolution (a 1080p CAM is
        worse than a 720p WEBRip), HDR/Atmos/REPACK are small bonuses.
        Seeders (from the uIndex description) only break exact ties.
        """
        upper = item.title.upper()
        rank = 0
        for marker, score in (("2160P", 40), ("1080P", 30),
                              ("720P", 20), ("480P", 10)):
            if marker in upper:
                rank += score
                break
        for markers, score in (
            (("REMUX",), 9),
            (("BLURAY", "BLU-RAY"), 8),
            (("WEB-DL", "WEBDL"), 6),
            (("WEBRIP", "WEB"), 4),
            (("HDTV",), 2),
            (("BDRIP", "BRRIP", "DVDRIP"), 1),
        ):
            if any(marker in upper for marker in markers):
                rank += score
                break
        tokens = set(re.split(r"[^A-Z0-9]+", upper))
        if tokens & {"CAM", "HDCAM", "HDTS", "TS", "TELESYNC", "TELECINE"}:
            rank -= 25
        if tokens & {"HDR", "DOVI", "DV"}:
            rank += 2
        if "ATMOS" in tokens:
            rank += 1
        if tokens & {"REPACK", "PROPER"}:
            rank += 1
        seeders = 0
        match = re.search(
            r"Seeders:</strong>\s*([\d,]+)", item.description or ""
        )
        if match:
            seeders = int(match.group(1).replace(",", ""))
        return rank, seeders

    @classmethod
    def dedupe_release_variants(
        cls, items: list[ParsedItem], guid_prefix: str
    ) -> list[ParsedItem]:
        """One row per title identity, best quality, listing order kept.

        The keeper's GUID is a hash of the dedupe key, not its link:
        when a better variant replaces today's keeper the item must
        not reappear unread (same lesson as PreDB). One-time reshuffle
        on adoption, since GUIDs were the details-page links.
        """
        best: dict[str, ParsedItem] = {}
        order: list[str] = []
        for item in items:
            key = cls._release_dedupe_key(item.title)
            current = best.get(key)
            if current is None:
                best[key] = item
                order.append(key)
            elif cls._release_quality_rank(item) > cls._release_quality_rank(
                current
            ):
                best[key] = item
        deduped = []
        for key in order:
            item = best[key]
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
            item.guid = f"{guid_prefix}:{digest}"
            deduped.append(item)
        return deduped


    def extract_first(self, html_content: str, selector: str) -> str | None:
        try:
            parser = etree.HTMLParser(encoding="utf-8")
            root = etree.HTML(html_content.encode("utf-8"), parser=parser)
        except (etree.ParserError, TypeError, ValueError) as exc:  # pragma: no cover - defensive
            raise ParserError("Failed to parse HTML") from exc

        if root is None:  # pragma: no cover - defensive
            raise ParserError("Failed to parse HTML")

        values = self._select_values(root, selector)
        if not values:
            return None
        return self._normalize_text(str(values[0]))

    @staticmethod
    def _split_selector_candidates(selector: str) -> list[str]:
        return [candidate.strip() for candidate in selector.split("||") if candidate.strip()]

    def _select_nodes(self, root: html.HtmlElement, selector: str) -> Iterable[html.HtmlElement]:
        for candidate in self._split_selector_candidates(selector):
            nodes = root.xpath(candidate)
            if nodes:
                return nodes
        return []

    def _select_values(self, node: html.HtmlElement, selector: str) -> list[str]:
        for candidate in self._split_selector_candidates(selector):
            try:
                # elementpath requires standard lxml _Element nodes; lxml.html
                # creates specialised subtypes (InputElement, SelectElement …)
                # for form elements, which elementpath cannot traverse.
                # Serialise and re-parse as plain XML so elementpath always
                # receives well-typed nodes.
                ep_node: etree._Element = node  # type: ignore[assignment]
                if isinstance(node, html.HtmlElement):
                    with suppress(etree.XMLSyntaxError):
                        # keep original node; elementpath may still fail
                        ep_node = etree.fromstring(etree.tostring(node))
                values = elementpath.select(ep_node, candidate)
                if values is not None:
                    if isinstance(values, (str, float, int)):
                        return [str(values)]
                    if isinstance(values, list) and values:
                        result = []
                        for v in values:
                            if isinstance(v, (str, etree._ElementUnicodeResult)):
                                if str(v).strip():
                                    result.append(str(v))
                            elif isinstance(v, (float, int)):
                                result.append(str(v))
                        if result:
                            return result
            except Exception:
                # Fallback to standard lxml XPath 1.0
                try:
                    values = node.xpath(candidate)
                    if values is None:
                        continue
                    if isinstance(values, (str, float, int)):
                        return [str(values)]
                    if isinstance(values, list) and values:
                        result = []
                        for v in values:
                            if isinstance(v, (etree._ElementUnicodeResult, str)):
                                if str(v).strip():
                                    result.append(str(v))
                            elif isinstance(v, (float, int)):
                                result.append(str(v))
                        if result:
                            return result
                except Exception as e:
                    logger.debug("parser.xpath_failed", selector=candidate, error=str(e))
                    continue
        return []

    @staticmethod
    def _normalize_text(text: str) -> str:
        return " ".join(str(text).split())

    @staticmethod
    def _try_parse_date(value: str) -> datetime | None:
        # Heuristic parsing using BeautifulSoup + standard formats.
        # In production we might prefer `dateutil.parser`, but we keep dependencies minimal.
        normalized = value.strip()
        if not normalized:
            return None

        # Romanian month names (gabriel-ursan archive dates read
        # "22 decembrie 2026"); dateutil only knows English, and an
        # undated merged item would sort last and fall off the cap.
        _ro_months = {
            "ianuarie": "January", "februarie": "February",
            "martie": "March", "aprilie": "April", "mai": "May",
            "iunie": "June", "iulie": "July", "august": "August",
            "septembrie": "September", "octombrie": "October",
            "noiembrie": "November", "decembrie": "December",
        }
        normalized = re.sub(
            r"\b(" + "|".join(_ro_months) + r")\b",
            lambda m: _ro_months[m.group(1).lower()],
            normalized,
            flags=re.IGNORECASE,
        )

        try:
            return datetime.fromisoformat(normalized.replace("Z", "+00:00"))
        except ValueError:
            pass

        candidates = [
            "%Y-%m-%d",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S%z",
            "%d %b %Y",
            "%d %b %Y %H:%M",
            "%a, %d %b %Y %H:%M:%S %z",
        ]
        for fmt in candidates:
            try:
                return datetime.strptime(normalized, fmt)
            except ValueError:
                continue

        # Last resort: ``dateutil`` handles a broad range of human formats
        # (e.g. "March 16, 2026 10:00 AM"). Keep ``fuzzy=False`` so noisy
        # strings do not silently turn into dates.
        try:
            return date_parser.parse(normalized, fuzzy=False)
        except (ValueError, OverflowError, TypeError):
            return None

    @staticmethod
    def _html_to_text(value: str) -> str:
        return BeautifulSoup(unescape(str(value)), "html.parser").get_text(" ", strip=True)

    @staticmethod
    def _wordpress_rendered_field(value: object) -> str:
        if isinstance(value, dict):
            return str(value.get("rendered") or "")
        return str(value or "")

    def _wordpress_description(self, post: dict) -> str | None:
        excerpt = self._wordpress_rendered_field(post.get("excerpt"))
        content = self._wordpress_rendered_field(post.get("content"))
        image_url = self._wordpress_featured_image(post)

        parts: list[str] = []
        if image_url:
            parts.append(f'<img src="{image_url}" style="max-width:220px;border-radius:4px;">')
        if excerpt:
            parts.append(excerpt.strip())
        elif content:
            parts.append(content.strip())

        if not parts:
            return None
        return "".join(parts)

    @staticmethod
    def _wordpress_featured_image(post: dict) -> str | None:
        embedded = post.get("_embedded")
        if not isinstance(embedded, dict):
            return None

        media_items = embedded.get("wp:featuredmedia")
        if not isinstance(media_items, list) or not media_items:
            return None

        first_media = media_items[0]
        if not isinstance(first_media, dict):
            return None

        return str(first_media.get("source_url") or "") or None
