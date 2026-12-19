from __future__ import annotations

import contextlib
import hashlib
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from html import unescape as _html_unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import (
    BeautifulSoup,
    CData,
    Comment,
    Doctype,
    NavigableString,
    ProcessingInstruction,
)
from feedgen.feed import FeedGenerator

from core.first_seen import FirstSeenStore
from core.logging_utils import get_logger
from scraper.parser import ParsedItem

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# XML 1.0 character safety
# ---------------------------------------------------------------------------
# Scraped article text carries characters XML 1.0 forbids outright -- a
# vertical tab (\x0b) in a Rapid7 article body reached the published feed and
# made the whole document unparseable for strict readers. ElementTree happily
# *writes* such characters, so nothing downstream complained. Every string
# that reaches a feed file therefore passes through here first, and every
# feed write is validated before it replaces the previous file (below).
#
# Legal XML 1.0 characters are #x9, #xA, #xD, #x20-#xD7FF, #xE000-#xFFFD and
# #x10000-#x10FFFF, so the illegal set is exactly the C0 controls other than
# tab/LF/CR, lone surrogates, and \ufffe/\uffff. A space replaces each
# illegal character rather than deleting it: in prose the character was
# usually a line/word break (\x0b, \x0c), and deleting it would glue two
# words together.
_XML_ILLEGAL_TABLE = {
    codepoint: " "
    for codepoint in (
        *range(0x00, 0x09),
        0x0B,
        0x0C,
        *range(0x0E, 0x20),
        *range(0xD800, 0xE000),
        0xFFFE,
        0xFFFF,
    )
}


def strip_xml_illegal_chars(text: str) -> str:
    """Replace every XML-1.0-illegal character in ``text`` with a space."""
    if not text:
        return text
    return text.translate(_XML_ILLEGAL_TABLE)


def feed_xml_error(path: Path) -> str | None:
    """Why ``path`` is not well-formed XML, or None when it parses."""
    try:
        ET.parse(path)
    except (ET.ParseError, OSError) as exc:
        return str(exc)
    return None


def _strip_tree_xml_illegal_chars(root: ET.Element) -> None:
    """Strip illegal characters from every text node and attribute in a tree.

    The last line of defence at write time: a stage that built a description
    by string concatenation (rather than through :func:`generate_rss` or the
    article enricher, which strip on the way in) still cannot publish a
    document no reader can parse.
    """
    for el in root.iter():
        if el.text:
            el.text = strip_xml_illegal_chars(el.text)
        if el.tail:
            el.tail = strip_xml_illegal_chars(el.tail)
        for key, value in list(el.attrib.items()):
            cleaned = strip_xml_illegal_chars(value)
            if cleaned != value:
                el.set(key, cleaned)


def write_feed_tree(tree: ET.ElementTree, path: Path) -> None:
    """Write ``tree`` to ``path`` only if the result is well-formed XML.

    Serialises to bytes, strips XML-illegal characters, and re-parses the
    bytes before anything touches ``path``; the file is then replaced
    atomically. A serialisation that would not parse raises ``ValueError``
    and leaves the previous feed -- the last good copy -- exactly as it was,
    which is the keep-last-good rule the generation stage already applies to
    fetch failures, extended to the write itself.
    """
    root = tree.getroot()
    _strip_tree_xml_illegal_chars(root)
    data = ET.tostring(root, encoding="UTF-8", xml_declaration=True)
    try:
        ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"refusing to write invalid XML to {path}: {exc}") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        # mkstemp creates 0600; published feeds were world-readable before.
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


# ---------------------------------------------------------------------------
# Article-HTML sanitisation (reader XSS)
# ---------------------------------------------------------------------------
# Item descriptions are third-party HTML rendered with ``innerHTML`` by the
# reader, so a compromised or hostile source site must not be able to smuggle
# script into the reader's origin. Enrichment already removed <script> and
# friends, but event-handler attributes and ``javascript:`` URLs survived --
# a published feed carried ``onclick="perfmattersLazyLoadVideo(this);"``.
#
# This is an allowlist: when anything dangerous is present, the fragment is
# re-serialised keeping only known-safe tags/attributes and URL schemes.
# When nothing dangerous is present the input is returned byte for byte --
# invariant 19 in docs/agent-guide.md: a stage that rewrites HTML must be a
# no-op on HTML it has already rewritten, and a BeautifulSoup round-trip is
# never free (it re-escapes entities and normalises attribute order), so
# clean descriptions are never round-tripped at all. Detection is therefore
# a cheap scan, and the expensive parse only runs on the rare dirty item.
#
# No new dependency: BeautifulSoup/lxml are already in the tree, and the
# trigger scan below is deliberately broader than the cleaner (foreign
# content such as <svg>/<math>, where parser differentials breed mXSS, is
# dropped whole rather than cleaned node by node).

# Tags whose whole subtree goes: script-bearing, form machinery, foreign
# content, and document-head furniture that has no business in an article.
_SANITISE_DROP_TAGS = frozenset(
    {
        "script", "style", "form", "object", "embed", "applet", "base",
        "meta", "link", "title", "head", "svg", "math", "template",
        "frame", "frameset", "input", "select", "textarea", "keygen",
        "isindex", "xmp", "noembed", "noframes", "listing", "portal",
    }
)

_SANITISE_ALLOWED_TAGS = frozenset(
    {
        "a", "abbr", "address", "article", "aside", "audio", "b", "bdi",
        "bdo", "blockquote", "br", "caption", "center", "cite", "code",
        "col", "colgroup", "data", "dd", "del", "details", "dfn", "div",
        "dl", "dt", "em", "figcaption", "figure", "font", "footer", "h1",
        "h2", "h3", "h4", "h5", "h6", "header", "hr", "i", "iframe", "img",
        "ins", "kbd", "li", "main", "mark", "meter", "nav", "ol", "p",
        "picture", "pre", "progress", "q", "rp", "rt", "ruby", "s", "samp",
        "section", "small", "source", "span", "strong", "sub", "summary",
        "sup", "table", "tbody", "td", "tfoot", "th", "thead", "time",
        "tr", "track", "u", "ul", "var", "video", "wbr",
    }
)

# Attributes allowed on every kept tag. ``data-*`` and ``aria-*`` are handled
# by prefix below: lazy-load attributes (data-src and friends) are how many
# article images arrive, and they are inert unless reader JS acts on them.
# ``class`` is deliberately absent: article markup rendered in the reader
# must not invoke reader UI classes. The pipeline's own generated markers
# (feed-links/feed-meta/feed-synopsis on <p>) are the sole exception,
# enforced by value in the cleaner and the trigger scan.
_SANITISE_GLOBAL_ATTRS = frozenset(
    {"id", "title", "lang", "dir", "style", "role", "translate"}
)
_GENERATED_CLASSES = frozenset({"feed-links", "feed-meta", "feed-synopsis"})

_SANITISE_TAG_ATTRS: dict[str, frozenset[str]] = {
    "a": frozenset({"href", "target", "rel", "hreflang", "type", "name"}),
    "img": frozenset(
        {"src", "srcset", "sizes", "alt", "width", "height", "loading",
         "decoding", "referrerpolicy", "crossorigin", "fetchpriority"}
    ),
    "source": frozenset({"src", "srcset", "sizes", "type", "media", "width", "height"}),
    "video": frozenset(
        {"src", "poster", "controls", "width", "height", "preload", "loop",
         "muted", "playsinline", "crossorigin"}
    ),
    "audio": frozenset({"src", "controls", "preload", "loop", "muted", "crossorigin"}),
    "track": frozenset({"src", "kind", "srclang", "label", "default"}),
    # Only an absolute-https iframe src may stay (plus the about:blank
    # lazy-load placeholder), and the cleaner forces a sandbox without
    # allow-same-origin / allow-top-navigation on it. A relative or
    # protocol-relative src resolves against the *reader's* origin, so the
    # framed page would be same-origin with the reader and could script
    # its parent; an absolute https src can still name the reader's own
    # host, which is why the sandbox must not grant same-origin either.
    # Legitimate video embeds are absolute https and keep working under
    # allow-scripts. srcdoc never survives (not in this set).
    "iframe": frozenset(
        {"src", "width", "height", "loading", "allow", "allowfullscreen",
         "referrerpolicy", "sandbox"}
    ),
    "tr": frozenset({"align", "valign"}),
    "td": frozenset({"colspan", "rowspan", "scope", "headers", "abbr", "align", "valign", "width"}),
    "th": frozenset({"colspan", "rowspan", "scope", "headers", "abbr", "align", "valign", "width"}),
    "table": frozenset({"border", "cellpadding", "cellspacing", "width", "align", "summary"}),
    "col": frozenset({"span", "width", "align", "valign"}),
    "colgroup": frozenset({"span", "width", "align", "valign"}),
    "ol": frozenset({"start", "type", "reversed"}),
    "ul": frozenset({"type"}),
    "li": frozenset({"value"}),
    "blockquote": frozenset({"cite"}),
    "q": frozenset({"cite"}),
    "del": frozenset({"cite", "datetime"}),
    "ins": frozenset({"cite", "datetime"}),
    "time": frozenset({"datetime"}),
    "data": frozenset({"value"}),
    "meter": frozenset({"value", "min", "max", "low", "high", "optimum"}),
    "progress": frozenset({"value", "max"}),
    "details": frozenset({"open"}),
    "font": frozenset({"color", "face", "size"}),
    "div": frozenset({"align"}),
    "p": frozenset({"align", "class"}),
    "span": frozenset({"align"}),
    "h1": frozenset({"align"}),
    "h2": frozenset({"align"}),
    "h3": frozenset({"align"}),
    "h4": frozenset({"align"}),
    "h5": frozenset({"align"}),
    "h6": frozenset({"align"}),
    "pre": frozenset({"width"}),
}

# URL-bearing attributes and the schemes each may carry. Anything else --
# javascript:, vbscript:, data:text/html, file:, blob: -- loses the
# attribute (the tag and its text stay). Relative and protocol-relative
# URLs have no scheme and are allowed. ``magnet:`` stays because torrent
# feeds publish it as a download anchor; ``mailto:``/``tel:`` are ordinary
# article links. Raster ``data:image/`` stays (inline placeholders/posters);
# ``data:image/svg+xml`` does not, because an SVG document can carry script.
_DATA_IMAGE_RE = re.compile(
    r"^data:image/(?:png|jpe?g|gif|webp|avif|bmp|x-icon)[;,]", re.IGNORECASE
)
_DATA_MEDIA_RE = re.compile(
    r"^data:(?:video/(?:mp4|webm|ogg)|audio/(?:mpeg|ogg|wav|mp4))[;,]",
    re.IGNORECASE,
)
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")

_LINK_SCHEMES = frozenset({"http", "https", "mailto", "tel", "magnet"})
_MEDIA_SCHEMES = frozenset({"http", "https"})


def _url_scheme(value: str) -> str | None:
    """The scheme a browser would see in ``value``, or None if relative.

    Browsers strip leading C0 controls/space and remove tab/newline anywhere
    in a URL before scheme parsing, and HTML entities in the attribute have
    already been decoded by the parser (or are decoded here for the trigger
    scan), so ``java&#9;script:`` and ``&#106;avascript:`` both resolve to
    ``javascript``. The check mirrors that normalisation or it is decorative.
    """
    normalised = re.sub(r"[\x00-\x20]+", "", _html_unescape(value or ""))
    match = _SCHEME_RE.match(normalised)
    return match.group(1).lower() if match else None


def _url_allowed(value: str, schemes: frozenset[str], *, data_re: re.Pattern | None = None) -> bool:
    # Parser-differential residue: ``<img/src=x/onerror=alert(1)>`` is an
    # onerror handler to a browser but a single src value to html.parser.
    # The re-serialised quoted value would be inert, but a URL carrying a
    # handler-shaped fragment or markup characters is never legitimate.
    if re.search(
        r"[\s/]on(?:error|click|dblclick|load|unload|mouseover|mouseout|"
        r"mousedown|mouseup|keydown|keyup|keypress|focus|blur|change|input|"
        r"submit|toggle|animationstart|transitionend|pointerdown|"
        r"pointerup|touchstart|touchend|wheel|scroll|resize|contextmenu|"
        r"dragstart|drop|paste|copy|cut|beforeinput|invalid|reset|select|"
        r"abort|canplay|ended|play|pause|seeking|volumechange|waiting|"
        r"message|storage|hashchange|popstate|pageshow|pagehide)\s*=",
        value or "",
        re.IGNORECASE,
    ):
        return False
    if any(char in (value or "") for char in '<>"`'):
        return False
    scheme = _url_scheme(value)
    if scheme is None:
        return True
    if scheme in schemes:
        return True
    if scheme == "data" and data_re is not None:
        normalised = re.sub(r"^[\x00-\x20]+", "", _html_unescape(value or ""))
        return bool(data_re.match(normalised))
    return False


def _srcset_allowed(value: str) -> bool:
    """Every candidate URL in a srcset must be an allowed image URL."""
    for candidate in (value or "").split(","):
        url = candidate.strip().split()[0] if candidate.strip() else ""
        if url and not _url_allowed(url, _MEDIA_SCHEMES, data_re=_DATA_IMAGE_RE):
            return False
    return True


# The sandbox every surviving iframe is forced into, and the only
# Permissions-Policy tokens its ``allow`` may carry. No allow-same-origin
# (an https src can still name the reader's own host, and
# allow-scripts + allow-same-origin would then script the parent and
# strip the sandbox), no allow-top-navigation / allow-popups (phishing
# and reader hijack), no camera/microphone/geolocation/payment.
_IFRAME_SANDBOX = "allow-scripts allow-presentation"
_IFRAME_ALLOW_TOKENS = frozenset(
    {"autoplay", "fullscreen", "encrypted-media", "picture-in-picture"}
)
_IFRAME_REFERRER_POLICIES = frozenset(
    {"no-referrer", "strict-origin-when-cross-origin", "same-origin"}
)


def _iframe_src_allowed(value: str) -> bool:
    """Absolute https (or the about:blank placeholder) only.

    Relative and protocol-relative srcs resolve against the reader's
    origin; http is a downgrade a video embed never needs.
    """
    cleaned = re.sub(r"[\x00-\x20]+", "", _html_unescape(value or ""))
    if cleaned.lower() == "about:blank":
        return True
    return cleaned.lower().startswith("https://") and _url_allowed(
        value, frozenset({"https"})
    )


def _iframe_allow_clean(value: str) -> str:
    tokens = [
        token.strip().lower()
        for token in re.split(r"[;,]", value or "")
        if token.strip()
    ]
    kept = [token for token in tokens if token in _IFRAME_ALLOW_TOKENS]
    return "; ".join(dict.fromkeys(kept))


# Inline-style properties that may stay. Poster sizing depends on inline
# styles, and article formatting uses them heavily, but positioning ones
# (position/z-index/inset/transform/opacity) would let a source overlay or
# hide reader UI, and custom properties could reach reader CSS variables.
_SANITISE_STYLE_PROPS = frozenset(
    {
        "color", "background", "background-color", "width", "height",
        "max-width", "min-width", "max-height", "min-height", "display",
        "border", "border-top", "border-right", "border-bottom",
        "border-left", "border-color", "border-style", "border-width",
        "border-radius", "border-collapse", "object-fit", "text-align",
        "font-weight", "font-style", "font-size", "font-family",
        "font-variant", "font-variant-numeric", "line-height", "padding",
        "padding-top", "padding-right", "padding-bottom", "padding-left",
        "margin", "margin-top", "margin-right", "margin-bottom",
        "margin-left", "clear", "float", "white-space", "tab-size",
        "-moz-tab-size", "-o-tab-size", "-webkit-tab-size", "flex-basis",
        "page-break-after", "page-break-before", "page-break-inside",
        "text-transform", "letter-spacing", "overflow", "aspect-ratio",
        "text-decoration", "text-shadow", "vertical-align", "list-style",
        "list-style-type", "list-style-position", "word-break",
        "overflow-wrap", "direction",
    }
)


def _style_declarations(value: str) -> list[tuple[str, str]]:
    declarations = []
    for part in (value or "").split(";"):
        decl = part.strip()
        if not decl or ":" not in decl:
            continue
        declarations.append((decl.split(":", 1)[0].strip().lower(), decl))
    return declarations


def _clean_style(value: str) -> str:
    """``value`` with only allowlisted, script-free declarations kept."""
    # CSS escapes (u\72l(...), expr\65ssion(...)) decode in the browser
    # but not in the literal marker check below, so any backslash in a
    # style value rejects the whole declaration block: legitimate poster
    # styles never need an escape.
    if "\\" in (value or ""):
        return ""
    lowered = re.sub(r"/\*.*?\*/", "", (value or "").lower(), flags=re.DOTALL)
    compact = re.sub(r"[\x00-\x20]+", "", lowered)
    if any(
        marker in compact
        for marker in (
            "expression(", "javascript:", "vbscript:", "url(",
            "behavior:", "-moz-binding",
            # External-load functions that need no url(): image-set() with
            # a bare string loads (and tracks) just as url() does.
            "image-set(", "cross-fade(", "element(", "paint(",
            # Reader CSS variables / environment must not be reachable.
            "var(", "env(", "attr(",
        )
    ):
        return ""
    kept = [
        decl
        for prop, decl in _style_declarations(value)
        if prop in _SANITISE_STYLE_PROPS
    ]
    return ";".join(kept) + (";" if kept else "")


def _style_allowed(value: str) -> bool:
    """True when every declaration in ``value`` may stay as written.

    Script-bearing CSS never stays, and neither does ``url(...)``: it is an
    external-load/tracking vector no poster style needs.
    """
    declarations = _style_declarations(value)
    if len(declarations) != len(
        [part for part in (value or "").split(";") if part.strip()]
    ):
        return False
    return bool(_clean_style(value)) == bool(declarations) and all(
        prop in _SANITISE_STYLE_PROPS for prop, _decl in declarations
    )


# --- bare CSS text ----------------------------------------------------------
# Some upstream feeds ship stylesheet text with no <style> element around
# it: Malwarebytes' Kadence blocks arrive as bare rules
# (``.kadence-column... > .kt-inside-inner-col{padding-top:20px;...}
# @media ...{...}``) at the top of content:encoded, so the drop-tag pass
# never sees them and the CSS renders as article text in every reader.
# The cleaner therefore also drops bare CSS-rule runs from text nodes
# (never inside <pre>/<code>, where CSS is legitimately quoted), and the
# trigger scan mirrors it so clean HTML still passes byte for byte.
# A run must look unmistakably like a stylesheet -- adjacent rules with
# class/id/at-rule selectors and known-property declarations -- so prose
# that merely mentions a rule inline is left alone.

_CSS_KNOWN_PROPS = _SANITISE_STYLE_PROPS | frozenset(
    {
        "align-content", "align-items", "align-self", "animation",
        "animation-delay", "animation-direction", "animation-duration",
        "animation-fill-mode", "animation-iteration-count",
        "animation-name", "animation-timing-function", "appearance",
        "backdrop-filter", "background-attachment", "background-clip",
        "background-image", "background-origin", "background-position",
        "background-repeat", "background-size", "border-bottom-color",
        "border-bottom-left-radius", "border-bottom-right-radius",
        "border-bottom-style", "border-bottom-width", "border-image",
        "border-left-color", "border-left-style", "border-left-width",
        "border-right-color", "border-right-style", "border-right-width",
        "border-spacing", "border-top-color", "border-top-left-radius",
        "border-top-right-radius", "border-top-style", "border-top-width",
        "bottom", "box-shadow", "box-sizing", "caption-side", "clip",
        "clip-path", "column-count", "column-gap", "column-rule",
        "column-width", "columns", "content", "counter-increment",
        "counter-reset", "cursor", "empty-cells", "filter", "flex",
        "flex-direction", "flex-flow", "flex-grow", "flex-shrink",
        "flex-wrap", "font", "font-display", "font-kerning",
        "font-stretch", "gap", "grid", "grid-area", "grid-auto-flow",
        "grid-column", "grid-column-end", "grid-column-start", "grid-gap",
        "grid-row", "grid-row-end", "grid-row-start", "grid-template",
        "grid-template-areas", "grid-template-columns",
        "grid-template-rows", "hyphens", "inset", "isolation",
        "justify-content", "justify-items", "justify-self", "left",
        "mask", "max-block-size", "min-block-size", "mix-blend-mode",
        "object-position", "opacity", "order", "outline", "outline-color",
        "outline-offset", "outline-style", "outline-width", "overflow-x",
        "overflow-y", "overscroll-behavior", "perspective",
        "place-content", "place-items", "pointer-events", "position",
        "quotes", "resize", "right", "row-gap", "scroll-behavior",
        "src", "table-layout", "text-indent", "text-overflow",
        "text-rendering", "top", "touch-action", "transform",
        "transform-origin", "transition", "transition-delay",
        "transition-duration", "transition-property",
        "transition-timing-function", "unicode-range", "user-select",
        "visibility", "will-change", "word-spacing", "writing-mode",
        "z-index", "zoom",
    }
)
_CSS_VENDOR_PREFIX_RE = re.compile(r"^-(?:webkit|moz|ms|o)-")
_CSS_DECL_RE = re.compile(r"^(--[\w-]+|-?[a-z][a-z-]*)\s*:\s*\S", re.IGNORECASE)
_CSS_AT_RULE_RE = re.compile(
    r"@(media|supports|font-face|keyframes|-webkit-keyframes|page|layer|"
    r"container|scope|charset|import|namespace)\b",
    re.IGNORECASE,
)
_CSS_NESTED_AT_RULES = frozenset(
    {"media", "supports", "layer", "container", "scope",
     "keyframes", "-webkit-keyframes"}
)
# One compound selector: optional element/universal/keyframe step, then
# class/id/attribute/pseudo suffixes. A full selector is compounds joined
# by combinators or commas.
_CSS_COMPOUND_RE = re.compile(
    r"(?:\*|[a-zA-Z][\w-]*|\d+(?:\.\d+)?%)?"
    r"(?:[.#]-?[a-zA-Z_][\w-]*|\[[^\[\]]+\]|::?[a-zA-Z][-\w]*(?:\([^()]*\))?)*"
)
_CSS_SELECTOR_RE = re.compile(
    r"^\s*" + _CSS_COMPOUND_RE.pattern +
    r"(?:\s*[>+~]\s*|\s+|,\s*)" + _CSS_COMPOUND_RE.pattern +
    r"(?:(?:\s*[>+~]\s*|\s+|,\s*)" + _CSS_COMPOUND_RE.pattern + r")*\s*$"
)
_CSS_SINGLE_SELECTOR_RE = re.compile(
    r"^\s*" + _CSS_COMPOUND_RE.pattern + r"\s*$"
)
_CSS_CLASS_ID_RE = re.compile(r"[.#]-?[a-zA-Z_][\w-]*|\[[^\[\]]+\]|::?[a-zA-Z]")
_CSS_CANDIDATE_RE = re.compile(r"[.#@*:[]|[a-zA-Z]")
# Element names a leaked stylesheet may select. Anything else leading a
# compound (``Use .foo {...}``, ``for errors, and .bar {...}``) is prose
# that happens to contain braces, not a selector.
_CSS_ELEMENTS = frozenset(
    {
        "a", "abbr", "address", "article", "aside", "audio", "b", "bdi",
        "bdo", "blockquote", "body", "button", "canvas", "caption",
        "cite", "code", "col", "colgroup", "data", "dd", "del",
        "details", "dfn", "dialog", "div", "dl", "dt", "em",
        "fieldset", "figcaption", "figure", "footer", "form", "from",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr",
        "html", "i", "iframe", "img", "input", "ins", "kbd", "label",
        "legend", "li", "main", "mark", "menu", "meter", "nav", "ol",
        "optgroup", "option", "output", "p", "picture", "pre",
        "progress", "q", "s", "samp", "search", "section", "select",
        "small", "span", "strong", "sub", "summary", "sup", "svg",
        "table", "tbody", "td", "template", "textarea", "tfoot", "th",
        "thead", "time", "to", "tr", "u", "ul", "var", "video", "wbr",
    }
)


def _css_selector_ok(prelude: str) -> bool:
    if not (
        _CSS_SELECTOR_RE.match(prelude)
        or _CSS_SINGLE_SELECTOR_RE.match(prelude)
    ):
        return False
    compounds = re.split(r"\s*[>+~]\s*|\s+|,\s*", prelude.strip())
    if not compounds or any(not compound for compound in compounds):
        return False
    for compound in compounds:
        element = re.match(r"[a-zA-Z][\w-]*", compound)
        if element and not (
            element.group(0) in _CSS_ELEMENTS or "-" in element.group(0)
        ):
            return False
    return True


def _css_block_end(text: str, open_brace: int) -> int | None:
    """Index just past the ``}`` matching ``text[open_brace]``, or None."""
    depth = 0
    quote = ""
    i = open_brace
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote and text[i - 1] != "\\":
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _css_declarations_ok(block: str) -> bool:
    """True when ``block`` is a declaration list of known CSS properties."""
    parts: list[str] = []
    depth = 0
    quote = ""
    start = 0
    for i, ch in enumerate(block):
        if quote:
            if ch == quote and block[i - 1] != "\\":
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == ";" and depth == 0:
            parts.append(block[start:i])
            start = i + 1
    parts.append(block[start:])
    declarations = [part.strip() for part in parts if part.strip()]
    if not declarations:
        return False
    for decl in declarations:
        match = _CSS_DECL_RE.match(decl)
        if not match or "{" in decl or "}" in decl:
            return False
        prop = _CSS_VENDOR_PREFIX_RE.sub("", match.group(1).lower())
        if not prop.startswith("--") and prop not in _CSS_KNOWN_PROPS:
            return False
    return True


def _parse_css_rule(text: str, pos: int) -> tuple[int, bool] | None:
    """Parse one CSS rule at ``pos``; return (end, is_at_rule) or None."""
    brace = text.find("{", pos, pos + 400)
    semi = text.find(";", pos, pos + 400)
    at_match = _CSS_AT_RULE_RE.match(text, pos)
    if at_match and at_match.group(1).lower() in (
        "charset", "import", "namespace",
    ):
        # Statement at-rules: ``@import url(...);`` with no block.
        if semi != -1 and (brace == -1 or semi < brace):
            return semi + 1, True
        return None
    if brace == -1 or (semi != -1 and semi < brace):
        return None
    prelude = text[pos:brace]
    if "<" in prelude or "!" in prelude or "?" in prelude:
        return None
    end = _css_block_end(text, brace)
    if end is None:
        return None
    block = text[brace + 1:end - 1]
    if at_match:
        if at_match.group(1).lower() in _CSS_NESTED_AT_RULES:
            # The block must itself be a run of rules, covering it all.
            inner = _css_rule_run(block, 0)
            if inner is None or block[inner[0]:].strip():
                return None
        elif not _css_declarations_ok(block):
            return None
        return end, True
    if not _css_selector_ok(prelude):
        return None
    if not _css_declarations_ok(block):
        return None
    return end, False


def _css_rule_run(text: str, pos: int) -> tuple[int, int, bool] | None:
    """Parse adjacent rules from ``pos``.

    Returns (end, rule_count, has_at_rule), or None when no rule parses.
    Rules may be separated only by whitespace/comments -- that adjacency
    is the stylesheet-leak signature; prose between rules ends the run.
    """
    end = pos
    count = 0
    has_at = False
    while True:
        probe = end
        while probe < len(text):
            if text[probe].isspace():
                probe += 1
            elif text.startswith("/*", probe):
                close = text.find("*/", probe + 2)
                if close == -1:
                    return (end, count, has_at) if count else None
                probe = close + 2
            else:
                break
        parsed = _parse_css_rule(text, probe) if probe < len(text) else None
        if parsed is None:
            break
        end, is_at = parsed
        count += 1
        has_at = has_at or is_at
    if not count:
        return None
    return end, count, has_at


def _bare_css_spans(text: str) -> list[tuple[int, int]]:
    """Spans of ``text`` that are leaked bare CSS, safe to delete.

    A run is deleted when it is unmistakably a stylesheet: the whole
    text node, a run of adjacent rules, an at-rule block, or a long
    rule opening the node. A single short rule mentioned in prose
    (``use .foo { color: red; } here``) is kept.
    """
    if "{" not in text and "@import" not in text and "@charset" not in text:
        return []
    spans: list[tuple[int, int]] = []
    pos = 0
    while pos < len(text):
        candidate = _CSS_CANDIDATE_RE.search(text, pos)
        if candidate is None:
            break
        start = candidate.start()
        # A candidate glued to a preceding word character is mid-word
        # prose (``example.com``), not a selector start.
        if start > 0 and (text[start - 1].isalnum() or text[start - 1] in "_-"):
            pos = start + 1
            continue
        if "{" not in text[start:start + 400] and not text.startswith(
            ("@import", "@charset", "@namespace"), start
        ):
            pos = start + 1
            continue
        run = _css_rule_run(text, start)
        if run is None:
            pos = start + 1
            continue
        end, count, has_at = run
        at_start = not text[:start].strip()
        whole_node = at_start and not text[end:].strip()
        run_text = text[start:end]
        strong = (
            whole_node
            or count >= 2
            or has_at
            or (at_start and len(run_text) >= 80)
            or len(run_text) >= 160
        )
        # Adjacent prose words before a lone element selector make it a
        # sentence fragment, not a leak: require a class/id/at signal
        # unless the run already qualified on count/whole-node grounds.
        if strong and not (whole_node or count >= 2 or has_at):
            strong = bool(_CSS_CLASS_ID_RE.search(run_text))
        if strong:
            spans.append((start, end))
            pos = end
        else:
            pos = end
    return spans


def _strip_bare_css(text: str) -> str:
    """``text`` with leaked bare-CSS runs removed."""
    spans = _bare_css_spans(text)
    if not spans:
        return text
    pieces: list[str] = []
    cursor = 0
    for start, end in spans:
        pieces.append(text[cursor:start])
        cursor = end
    pieces.append(text[cursor:])
    cleaned = "".join(pieces)
    # Removing a leading run leaves its separating whitespace behind.
    if spans and spans[0][0] == len(text) - len(text.lstrip()):
        cleaned = cleaned.lstrip()
    return cleaned


# --- trigger scan -----------------------------------------------------------
# The scan mirrors the cleaner's allowlist exactly -- every tag, attribute
# and attribute value the cleaner would remove or rewrite triggers the full
# pass -- because anything it lets through is returned byte for byte. An
# earlier scan that only looked for known-dangerous names let through
# whatever it had not thought of: a relative (same-origin) iframe src, an
# ``rel="opener"`` target=_blank link, ``tabindex``/``autofocus``, a named
# <img> for DOM clobbering, a <label for=...> naming a reader control.

_SANITISE_DANGEROUS_TAG_RE = re.compile(
    r"<\s*/?\s*(?:script|style|form|object|embed|applet|base|meta|link|"
    r"title|head|svg|math|template|noscript|frame|frameset|input|select|"
    r"textarea|button|keygen|isindex|xmp|noembed|noframes|portal)\b",
    re.IGNORECASE,
)
# An event handler inside a tag: whitespace or ``/`` before ``on...=``
# (``<img/src=x/onerror=...>`` is parsed as attributes by browsers).
_SANITISE_EVENT_ATTR_RE = re.compile(
    r"<[^>]*?[\s/]on[a-z]+\s*=", re.IGNORECASE
)
_SANITISE_DANGEROUS_ATTR_RE = re.compile(
    r"<[^>]*?[\s/](?:srcdoc|formaction|xlink:href|ping|background|manifest|"
    r"codebase|classid|archive|usemap|longdesc|dynsrc|lowsrc|autoplay|"
    r"contenteditable|accesskey)\s*(?:=|[\s/>])",
    re.IGNORECASE,
)
_SANITISE_TRIGGER_TAGS = _SANITISE_DROP_TAGS | {"button", "noscript"}
_SANITISE_DANGEROUS_ATTRS = frozenset(
    {"srcdoc", "formaction", "xlink:href", "ping", "background", "manifest",
     "codebase", "classid", "archive", "usemap", "longdesc", "dynsrc",
     "lowsrc", "autoplay", "contenteditable", "accesskey", "action", "data"}
)
_SANITISE_TAG_RE = re.compile(r"<[^>]*>")
_SANITISE_QUOTED_RE = re.compile(r'"[^"]*"|\'[^\']*\'')


def _blank_quoted_attr_values(html: str) -> str:
    """Blank quoted attribute values so the regex scans cannot match inside
    them -- a link to ``https://example.com/accesskey`` is not an
    ``accesskey`` attribute, and a title mentioning ``onclick=`` is prose."""
    return _SANITISE_TAG_RE.sub(
        lambda m: _SANITISE_QUOTED_RE.sub('""', m.group(0)), html
    )


class _SanitiseTriggerScan(HTMLParser):
    """Tokenise the fragment looking for anything the cleaner would remove.

    ``html.parser`` is not a browser, so this is paired with the regex scans
    above (which catch the ``<img/src=x/onerror=...>`` spelling the parser
    reads as one attribute value); foreign content, where the two parsers
    genuinely diverge, triggers on the <svg>/<math> tag itself and is
    dropped whole by the cleaner.
    """

    _VOID_TAGS = frozenset(
        {"area", "base", "br", "col", "embed", "hr", "img", "input",
         "link", "meta", "param", "source", "track", "wbr"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.dirty = False
        self._stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        self._check(tag, attrs)
        if tag.lower() not in self._VOID_TAGS:
            self._stack.append(tag.lower())

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self._check(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in self._stack:
            while self._stack and self._stack.pop() != name:
                pass

    def handle_data(self, data: str) -> None:
        # Bare leaked CSS (see _bare_css_spans): the cleaner drops it
        # from text nodes, so the scan must trigger on it -- except
        # inside <pre>/<code>, where quoted CSS is legitimate content
        # the cleaner keeps.
        if self.dirty or "pre" in self._stack or "code" in self._stack:
            return
        if _bare_css_spans(data):
            self.dirty = True

    def handle_comment(self, data: str) -> None:
        self.dirty = True  # the cleaner drops comments; scan must agree

    def handle_decl(self, decl: str) -> None:
        self.dirty = True

    def handle_pi(self, data: str) -> None:
        self.dirty = True

    def unknown_decl(self, data: str) -> None:
        self.dirty = True  # CDATA sections and friends

    def _check(self, tag: str, attrs: list) -> None:
        if self.dirty:
            return
        name_tag = tag.lower()
        if name_tag not in _SANITISE_ALLOWED_TAGS:
            # Drop-list, button/noscript, and every unknown/custom element:
            # the cleaner removes or unwraps all of them.
            self.dirty = True
            return
        allowed = _SANITISE_GLOBAL_ATTRS | _SANITISE_TAG_ATTRS.get(
            name_tag, frozenset()
        )
        seen: set[str] = set()
        values: dict[str, str] = {}
        for raw_name, value in attrs:
            name = raw_name.lower()
            value = value or ""
            values[name] = value
            if name in seen:
                # Duplicate attributes: browsers keep the first, other
                # parsers may keep the last, so the fragment is ambiguous
                # until the cleaner has normalised it.
                self.dirty = True
                return
            seen.add(name)
            if not (
                name in allowed
                or name.startswith("aria-")
                or name.startswith("data-")
            ):
                self.dirty = True
                return
            if name == "class" and value.strip() not in _GENERATED_CLASSES:
                self.dirty = True
                return
            if name == "style" and not _style_allowed(value):
                self.dirty = True
                return
            if name == "srcset" and not _srcset_allowed(value):
                self.dirty = True
                return
            if name in ("href", "cite"):
                if not _url_allowed(value, _LINK_SCHEMES):
                    self.dirty = True
                    return
            elif name in (
                "data-src", "data-lazy-src", "data-original",
                "data-url", "data-href",
            ):
                if not _url_allowed(
                    value, _LINK_SCHEMES, data_re=_DATA_IMAGE_RE
                ):
                    self.dirty = True
                    return
            elif name in ("src", "poster"):
                if name_tag == "iframe":
                    if not _iframe_src_allowed(value):
                        self.dirty = True
                        return
                elif not _url_allowed(
                    value, _MEDIA_SCHEMES, data_re=_DATA_IMAGE_RE
                ) and not _url_allowed(
                    value, _MEDIA_SCHEMES, data_re=_DATA_MEDIA_RE
                ):
                    self.dirty = True
                    return
        if name_tag == "a":
            target = values.get("target")
            rel = set((values.get("rel") or "").lower().split())
            if (
                (target is not None and target not in ("_blank", "_self"))
                or "opener" in rel
                or (
                    target == "_blank"
                    and not {"noopener", "noreferrer"} <= rel
                )
            ):
                self.dirty = True
        # The cleaner forces these iframe attributes; anything else is
        # rewritten, so it must trigger here or pass through byte for byte.
        if name_tag == "iframe" and (
            values.get("sandbox") != _IFRAME_SANDBOX
            or values.get("referrerpolicy") not in _IFRAME_REFERRER_POLICIES
            or (
                "allow" in values
                and values["allow"] != _iframe_allow_clean(values["allow"])
            )
        ):
            self.dirty = True


def _needs_sanitising(html: str) -> bool:
    blanked = _blank_quoted_attr_values(html)
    if (
        _SANITISE_DANGEROUS_TAG_RE.search(blanked)
        or _SANITISE_EVENT_ATTR_RE.search(blanked)
        or _SANITISE_DANGEROUS_ATTR_RE.search(blanked)
    ):
        return True
    scan = _SanitiseTriggerScan()
    try:
        scan.feed(html)
        scan.close()
    except Exception:
        # A fragment the tokeniser cannot even read is not provably clean.
        return True
    return scan.dirty


def sanitise_article_html(html: str) -> str:
    """Allowlist-sanitise third-party article HTML for the reader.

    Strips event handlers, ``javascript:``/``data:text/html`` URLs, ``srcdoc``,
    forms and other dangerous tags/attributes while preserving legitimate
    formatting, images, posters and links. Clean input -- including HTML a
    previous run already sanitised -- is returned unchanged, byte for byte,
    so re-running a stage over its own output is a no-op.
    """
    if not html:
        return html
    cleaned = strip_xml_illegal_chars(html)
    if not _needs_sanitising(cleaned):
        return cleaned

    soup = BeautifulSoup(cleaned, "html.parser")
    for node in soup.find_all(
        string=lambda s: isinstance(
            s, (Comment, CData, Doctype, ProcessingInstruction)
        )
    ):
        node.extract()

    for tag in list(soup.find_all(True)):
        if tag.parent is None:
            continue  # already decomposed with an ancestor
        name = tag.name.lower()
        if name == "noscript":
            # Mirror removal_modules: a noscript wrapping the real photo is
            # unwrapped, a text-only one (bot interstitial) is dropped.
            if tag.find(["img", "picture", "video", "iframe", "figure", "source"]):
                tag.unwrap()
            else:
                tag.decompose()
            continue
        if name in _SANITISE_DROP_TAGS:
            tag.decompose()
            continue
        if name not in _SANITISE_ALLOWED_TAGS:
            # Unknown/custom element (and <button>/<label>): the tag goes,
            # its text and children stay. A button's formaction and handlers
            # go with it.
            tag.unwrap()
            continue

        allowed = _SANITISE_GLOBAL_ATTRS | _SANITISE_TAG_ATTRS.get(name, frozenset())
        for attr, value in list(tag.attrs.items()):
            attr_name = attr.lower()
            if isinstance(value, list):
                value = " ".join(value)
            keep = (
                attr_name in allowed
                or attr_name.startswith("aria-")
                or attr_name.startswith("data-")
            )
            if keep and attr_name == "class":
                keep = value.strip() in _GENERATED_CLASSES
            if keep and attr_name == "style":
                value = _clean_style(value)
                keep = bool(value)
            if keep and attr_name in ("href", "cite"):
                keep = _url_allowed(value, _LINK_SCHEMES)
            if keep and attr_name in ("src", "poster"):
                if name == "iframe":
                    keep = _iframe_src_allowed(value)
                else:
                    keep = _url_allowed(
                        value, _MEDIA_SCHEMES, data_re=_DATA_IMAGE_RE
                    ) or _url_allowed(
                        value, _MEDIA_SCHEMES, data_re=_DATA_MEDIA_RE
                    )
            if keep and attr_name == "srcset":
                keep = _srcset_allowed(value)
            if keep and attr_name in (
                "data-src", "data-lazy-src", "data-original", "data-url", "data-href",
            ):
                keep = _url_allowed(
                    value, _LINK_SCHEMES, data_re=_DATA_IMAGE_RE
                )
            if keep and attr_name == "target" and value not in (
                "_blank", "_self",
            ):
                # _parent/_top/named targets let an article link navigate
                # the reader itself (or a named reader frame) on click.
                keep = False
            if keep and name == "iframe" and attr_name == "allow":
                value = _iframe_allow_clean(value)
                keep = bool(value)
            if keep:
                tag[attr_name] = value
                if attr_name != attr:
                    del tag.attrs[attr]
            else:
                del tag.attrs[attr]

        if name == "a":
            rel = {
                token.lower()
                for token in (tag.get("rel") or "").split()
            } - {"opener"}
            if tag.get("target") == "_blank":
                rel.update({"noopener", "noreferrer"})
            if rel:
                tag["rel"] = " ".join(sorted(rel))
            elif "rel" in tag.attrs:
                del tag.attrs["rel"]
        if name == "iframe":
            tag["sandbox"] = _IFRAME_SANDBOX
            if tag.get("referrerpolicy") not in _IFRAME_REFERRER_POLICIES:
                tag["referrerpolicy"] = "strict-origin-when-cross-origin"

    # Bare leaked CSS: stylesheet text that arrived with no <style>
    # element around it (Kadence blocks in Malwarebytes' feed). Drop it
    # from text nodes; <pre>/<code> quote CSS legitimately and keep it.
    for node in list(soup.find_all(string=True)):
        if not isinstance(node, NavigableString) or isinstance(
            node, (Comment, CData, Doctype, ProcessingInstruction)
        ):
            continue
        if node.find_parent(["pre", "code"]) is not None:
            continue
        cleaned_text = _strip_bare_css(str(node))
        if cleaned_text != str(node):
            if cleaned_text:
                node.replace_with(NavigableString(cleaned_text))
            else:
                node.extract()

    return strip_xml_illegal_chars(str(soup))


_ABSOLUTISE_ATTRS = ("href", "src", "poster", "cite", "data-src",
                     "data-lazy-src", "data-original")


def absolutise_html_urls(html: str, base_url: str | None) -> str:
    """Resolve relative href/src/srcset URLs against ``base_url``.

    A relative URL in a published body resolves against the *reader's*
    origin, so ``/wp-content/x.jpg`` 404s (or worse, names a reader
    path). Only http(s) bases and scheme-less values are rewritten;
    absolute, protocol-relative (given the base scheme), fragment,
    mailto/magnet/data values keep their meaning. Clean input with no
    relative URL is returned byte for byte.
    """
    if not html or not base_url:
        return html
    base = base_url.strip()
    if urlsplit(base).scheme not in ("http", "https"):
        return html
    if not re.search(r"""(?:href|src|poster|cite|data-src|data-lazy-src|data-original|srcset)\s*=""", html, re.I):
        return html
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    for tag in soup.find_all(True):
        for attr in _ABSOLUTISE_ATTRS:
            value = tag.get(attr)
            if not value or not isinstance(value, str):
                continue
            v = value.strip()
            if not v or v.startswith(("#", "mailto:", "tel:", "magnet:", "data:", "javascript:")):
                continue
            if _url_scheme(v) is not None:
                continue
            resolved = urljoin(base, v)
            if resolved != value:
                tag[attr] = resolved
                changed = True
        srcset = tag.get("srcset")
        if srcset and isinstance(srcset, str):
            parts = []
            for candidate in srcset.split(","):
                bits = candidate.strip().split()
                if not bits:
                    continue
                url = bits[0]
                if _url_scheme(url) is None and not url.startswith(("data:", "#")):
                    url = urljoin(base, url)
                parts.append(" ".join([url, *bits[1:]]))
            joined = ", ".join(parts)
            if joined != srcset:
                tag["srcset"] = joined
                changed = True
    return str(soup) if changed else html


# Downscale any TMDB poster path segment to a reader-friendly width.
TMDB_SIZE_PATTERN = re.compile(
    r"(https://image\.tmdb\.org/t/p/)(?:w\d+|original)(/)"
)
# Server-side resize parameter used by the orange.ro/cinemagia poster webservice.
CINEMAGIA_WIDTH_PATTERN = re.compile(
    r"(https://aplicatii\.orange\.ro/cinemagia_webservice/image\?[^\"<>\s]*?width=)(\d+)"
)

# TMDB offers fixed poster widths; pick the smallest that still renders crisply
# at the requested display width so readers don't download full-res originals.
def _tmdb_size_for(width: int) -> str:
    if width <= 220:
        return "w185"
    if width <= 420:
        return "w342"
    return "w500"


def _downscale_poster_srcs(text: str, width: int) -> str:
    text = TMDB_SIZE_PATTERN.sub(
        lambda m: m.group(1) + _tmdb_size_for(width) + m.group(2), text
    )
    text = CINEMAGIA_WIDTH_PATTERN.sub(
        lambda m: m.group(1) + str(width), text
    )
    return text


def downscale_image_src(src: str, width: int) -> str:
    """Whole-URL equivalent of _downscale_poster_srcs, for single <img> tags."""
    return _downscale_poster_srcs(src, width)

# Enforced on every feed item description (HTML scrapes, RSS/WordPress fallbacks).
# Sources deliver posters at 183..342 px wide; using ``max-width`` alone let the
# smaller ones render at native size, so posters looked bigger on some feeds
# than on others. Pin width to a fixed value (both as CSS and as the ``width``
# HTML attribute for readers that strip styles) so every card is the same size
# regardless of the source image resolution.
#
# Single source of truth: scripts/fix_feeds.py imports these constants when it
# re-normalizes descriptions, so change the size here only.
POSTER_IMG_WIDTH = 300
POSTER_IMG_MAX_HEIGHT = 450
POSTER_IMG_STYLE = (
    f"width:{POSTER_IMG_WIDTH}px;height:auto;"
    f"max-height:{POSTER_IMG_MAX_HEIGHT}px;"
    "object-fit:contain;display:block;border-radius:4px;"
)

def poster_style_for(width: int) -> str:
    """Poster <img> style for a given width, keeping the 2:3 max-height ratio."""
    return (
        f"width:{width}px;height:auto;"
        f"max-height:{round(width * 1.5)}px;"
        "object-fit:contain;display:block;border-radius:4px;"
    )


# Poster width is a profile property (core/profiles.py poster_width);
# generation receives it explicitly instead of re-reading the category.

# Generation no longer produces a placeholder feed -- a site that cannot be
# built has its feed file deleted (invariant 20). The suffix is still recognised
# so a feed left behind by an older deployment is labelled "Unavailable" on the
# index instead of being shown as a healthy feed.
FAILURE_TITLE_SUFFIX = " (unavailable)"
# Hint for aggregators (e.g. Inoreader ~hourly polls; min interval ~30 min per
# https://www.inoreader.com/feed-fetcher ). WebSub further reduces their polls.
FEED_TTL_MINUTES = 60
FEED_UPDATE_PERIOD = "hourly"
FEED_UPDATE_FREQUENCY = "1"
WEBSUB_HUB_URL = "https://pubsubhubbub.appspot.com/"
ATOM_NS = "http://www.w3.org/2005/Atom"
CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
SYNDICATION_NS = "http://purl.org/rss/1.0/modules/syndication/"
MEDIA_NS = "http://search.yahoo.com/mrss/"
DC_NS = "http://purl.org/dc/elements/1.1/"
# Body-cache stamp: one element per article item recording where its body
# came from, so the next run can carry an unchanged enriched body forward
# instead of refetching the article page every hour. The committed feed
# file is the only state that survives between CI runs (the same reason
# first-seen pubDate lives there), so the stamp lives in the item.
#   state="cached"  body was fetched/extracted at `fetched` from a source
#                   item whose fingerprint is `source`
#   state="reused"  generation carried the cached body forward unchanged;
#                   enrichment must not fetch (it flips back to "cached")
#   state="refresh" generation carried the cached body forward but it is
#                   past TTL or the source changed; enrichment fetches,
#                   and keeps the carried body if the fetch fails
#   state="fetch"   no usable cached body; enrichment fetches. Published
#                   as-is when the fetch fails, so the next run retries
#                   instead of mistaking the excerpt for a cached body.
BODY_CACHE_NS = "https://ibaciu6.github.io/rss-generator/ns/body-cache"
BODY_CACHE_TAG = f"{{{BODY_CACHE_NS}}}body"
# A cached body is refreshed after a week even when the source excerpt,
# title and date are unchanged, so edits deep in an article (which never
# touch the excerpt) still land eventually.
BODY_CACHE_TTL = timedelta(days=7)
# Per-item TTL jitter (GUID/link hash, 7d +/- 2d): bodies migrated in one
# run share a fetched stamp, so a flat TTL refreshes all of them in the
# same run a week later -- a thundering herd through the fetch chain.
BODY_CACHE_TTL_JITTER = timedelta(days=2)
# A short cached body is a frozen stub (extraction yielded a fragment);
# it earns a much shorter TTL so a better path (WP REST, selector fix)
# gets its chance within a day instead of a week.
BODY_CACHE_SHORT_VISIBLE = 1000
BODY_CACHE_SHORT_TTL = timedelta(days=1)
# Migration gate for bodies published before the stamp existed: only a
# body plainly longer than the excerpt it replaced is inferred enriched.
# A stub (fetch failed last run) must stay fetchable, not freeze for a TTL.
_BODY_CACHE_MIN_VISIBLE = 200
_BODY_CACHE_MIGRATION_MIN_VISIBLE = 800
_BODY_CACHE_MIGRATION_RATIO = 1.5

ET.register_namespace("atom", ATOM_NS)
ET.register_namespace("content", CONTENT_NS)
ET.register_namespace("sy", SYNDICATION_NS)
ET.register_namespace("media", MEDIA_NS)
ET.register_namespace("dc", DC_NS)
ET.register_namespace("rssgen", BODY_CACHE_NS)

# ---------------------------------------------------------------------------
# Item finalisation: summary vs body, media tags, poster affordances
# ---------------------------------------------------------------------------
# RSS convention is a short summary in <description> and the full HTML in
# <content:encoded>. This pipeline used to write the same HTML to both --
# ~6 MB an hour of duplication, and reader snippets that opened with the
# air-date line and link labels. Every stage that writes an item now ends
# with finalise_item(): content:encoded holds the body, description holds
# a plain-text summary derived from it, and the poster is also published
# as media:thumbnail/media:content so card views stop guessing from HTML.
# No <enclosure>: podcast clients treat enclosures as downloadable episodes.

_KNOWN_LINK_LABELS = frozenset(
    {"▶ play", "trailer", "imdb", "tmdb", "epguides", "magnet", "magnet download"}
)
_ANCHOR_HTML_RE = re.compile(r"<a\b[^>]*>.*?</a>", re.IGNORECASE | re.DOTALL)
_IMG_HTML_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_IMG_SRC_RE = re.compile(r"""\bsrc\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_FEED_DAY_HTML_RE = re.compile(
    r'<p\s+id="feed-day".*?</p>', re.IGNORECASE | re.DOTALL
)
_FEED_LINKS_HTML_RE = re.compile(
    r'<p\s+class="feed-links".*?</p>', re.IGNORECASE | re.DOTALL
)
_FEED_META_HTML_RE = re.compile(
    r'<p\s+class="feed-meta">(.*?)</p>', re.IGNORECASE | re.DOTALL
)
_FEED_SYNOPSIS_HTML_RE = re.compile(
    r'<p\s+class="feed-synopsis">(.*?)</p>', re.IGNORECASE | re.DOTALL
)
# Hard-coded link colours (#007bff blue, #6600cc purple, #01b4e4) clash with
# dark/Catppuccin reader themes; generated links inherit the reader's theme.
_LABEL_COLOUR_RE = re.compile(
    r'(<b)\s+style="color:#[0-9a-fA-F]{3,8};?"(\s*>)', re.IGNORECASE
)
_PLAYER_HREF_RE = re.compile(
    r'<a\b[^>]*href="([^"]*/player/\?[^"]*)"[^>]*>\s*<b[^>]*>\s*▶\s*Play\s*</b>',
    re.IGNORECASE,
)


def _html_to_text(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment or "")
    return re.sub(r"\s+", " ", _html_unescape(text)).strip()


def summary_from_html(body: str, limit: int = 320) -> str:
    """Plain-text item summary for ``<description>``.

    Streaming items lead with the metadata line and synopsis (the facts a
    list row wants); other items use their prose with the generated
    furniture -- air-date paragraph, link row, known link labels, images --
    removed, so snippets never open with "Air date: … ▶ Play Trailer …".
    """
    if not body:
        return ""
    parts: list[str] = []
    meta = _FEED_META_HTML_RE.search(body)
    if meta:
        # First line only: cast/director is body detail, not list material.
        parts.append(_html_to_text(meta.group(1).split("<br>")[0]))
    synopsis = _FEED_SYNOPSIS_HTML_RE.search(body)
    if synopsis:
        parts.append(_html_to_text(synopsis.group(1)))
    if not parts:
        text = _FEED_DAY_HTML_RE.sub(" ", body)
        text = _FEED_LINKS_HTML_RE.sub(" ", text)

        def _drop_known_anchor(match: re.Match) -> str:
            label = _html_to_text(match.group(0)).lower()
            return " " if label in _KNOWN_LINK_LABELS else match.group(0)

        text = _ANCHOR_HTML_RE.sub(_drop_known_anchor, text)
        text = _IMG_HTML_RE.sub(" ", text)
        parts.append(_html_to_text(text))
    summary = " — ".join(part for part in parts if part)
    if len(summary) > limit:
        cut = summary[:limit].rsplit(" ", 1)[0].rstrip(" ,;:")
        summary = (cut or summary[:limit]) + "…"
    return strip_xml_illegal_chars(summary)


def _is_tmdb_image(src: str) -> bool:
    parts = urlsplit(src)
    return parts.hostname == "image.tmdb.org" and parts.path.startswith("/t/p/")


def _media_url_variants(src: str) -> tuple[str, str]:
    """(thumbnail, content) URLs for a poster src, TMDb sizes when known."""
    if _is_tmdb_image(src):
        thumb = TMDB_SIZE_PATTERN.sub(r"\g<1>w342\g<2>", src)
        content = TMDB_SIZE_PATTERN.sub(r"\g<1>w500\g<2>", src)
        return thumb, content
    return src, src


def finalise_item(item: ET.Element, *, summary: str | None = None) -> bool:
    """Split summary/body and stamp media tags on one ``<item>``. Idempotent.

    The body is ``content:encoded`` when present, else ``description``;
    whichever stage ran last, the published shape is the same. Returns
    True when anything changed.
    """
    changed = False
    desc_el = item.find("description")
    encoded_el = item.find(f"{{{CONTENT_NS}}}encoded")
    body = ""
    if encoded_el is not None and encoded_el.text:
        body = encoded_el.text
    elif desc_el is not None and desc_el.text:
        body = desc_el.text
    if not body:
        return False

    # Theme-neutral generated links, wherever an older stage coloured them.
    cleaned = _LABEL_COLOUR_RE.sub(r"\1\2", body)

    title = (item.findtext("title") or "").strip()
    img_match = _IMG_HTML_RE.search(cleaned)
    poster_src = None
    if img_match:
        src_match = _IMG_SRC_RE.search(img_match.group(0))
        if src_match:
            candidate = _html_unescape(src_match.group(1)).strip()
            if candidate.lower().startswith(("http://", "https://")):
                poster_src = candidate
        # Alt text on the lead image; readers and screen readers both use it.
        if title and not re.search(r"\balt\s*=", img_match.group(0), re.IGNORECASE):
            alt = title.replace('"', "&quot;")
            tag = img_match.group(0)
            # Alt goes right after src: the poster-style pass strips and
            # re-appends style/width/loading at the end of the tag, so an
            # alt appended last would move one position on the next run
            # and the item would take two runs to settle.
            src_end = _IMG_SRC_RE.search(tag)
            if src_end:
                new_tag = tag[: src_end.end()] + f' alt="{alt} poster"' + tag[src_end.end():]
            else:
                new_tag = tag[:-1].rstrip("/ ").rstrip() + f' alt="{alt} poster">'
            cleaned = cleaned[: img_match.start()] + new_tag + cleaned[img_match.end():]
            img_match = _IMG_HTML_RE.search(cleaned)

    # The poster is the natural click target: wrap it in the player link
    # when the item has one and it is not already wrapped.
    player = _PLAYER_HREF_RE.search(cleaned)
    if player and img_match:
        before = cleaned[: img_match.start()].rstrip()
        if not re.search(r'<a\b[^>]*href="[^"]*/player/\?[^"]*"[^>]*>$', before, re.IGNORECASE):
            href = player.group(1)
            cleaned = (
                cleaned[: img_match.start()]
                + f'<a href="{href}" target="_blank" rel="noopener noreferrer">'
                + cleaned[img_match.start(): img_match.end()]
                + "</a>"
                + cleaned[img_match.end():]
            )

    if encoded_el is None:
        encoded_el = ET.SubElement(item, f"{{{CONTENT_NS}}}encoded")
        changed = True
    if encoded_el.text != cleaned:
        encoded_el.text = cleaned
        changed = True
    if desc_el is None:
        desc_el = ET.SubElement(item, "description")
        changed = True
    new_summary = summary if summary is not None else summary_from_html(cleaned)
    if new_summary and desc_el.text != new_summary:
        desc_el.text = new_summary
        changed = True

    if poster_src:
        thumb_url, content_url = _media_url_variants(poster_src)
        for tag, url, extra in (
            ("thumbnail", thumb_url, {"width": "342", "height": "513"}),
            ("content", content_url, {"medium": "image", "type": "image/jpeg"}),
        ):
            el = item.find(f"{{{MEDIA_NS}}}{tag}")
            if el is None:
                el = ET.SubElement(item, f"{{{MEDIA_NS}}}{tag}")
                changed = True
            # TMDb posters are 2:3; a non-TMDb lead image keeps no invented
            # dimensions.
            attrs = {"url": url, **(extra if _is_tmdb_image(url) else {})}
            if tag == "content":
                attrs = {"url": url, "medium": "image"}
                if url.lower().split("?")[0].endswith((".jpg", ".jpeg")):
                    attrs["type"] = "image/jpeg"
                elif url.lower().split("?")[0].endswith(".png"):
                    attrs["type"] = "image/png"
                elif url.lower().split("?")[0].endswith(".webp"):
                    attrs["type"] = "image/webp"
            if dict(el.attrib) != attrs:
                el.attrib.clear()
                el.attrib.update(attrs)
                changed = True
    return changed


def _feed_self_link_href(output_path: Path) -> str:
    """
    RSS/Atom self link. Relative filename works locally; set RSS_FEED_PUBLIC_BASE
    in CI (e.g. GitHub Pages root) so readers like Inoreader get an absolute URI.
    """
    base = os.environ.get("RSS_FEED_PUBLIC_BASE", "").strip().rstrip("/")
    if not base:
        return output_path.name
    try:
        resolved_out = output_path.resolve()
        resolved_cwd = Path.cwd().resolve()
        rel = resolved_out.relative_to(resolved_cwd)
    except ValueError:
        rel = Path(output_path.name)
    return f"{base}/{rel.as_posix()}"


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _normalize_description_html(description: str, poster_width: int | None = None) -> str:
    """
    Apply TMDB downsizing, then force poster <img> bounds so readers never get
    full-resolution posters (matches config/sites.yaml intent for all sources).
    """
    width = poster_width if poster_width is not None else POSTER_IMG_WIDTH
    # Descriptions are third-party HTML the reader renders with innerHTML,
    # and third-party text that may carry XML-illegal characters; both are
    # cleaned before the poster pass stamps its own (safe) style/width on.
    text = _downscale_poster_srcs(sanitise_article_html(description), width)
    if "<img" not in text.lower():
        return text
    soup = BeautifulSoup(f"<div>{text}</div>", "html.parser")
    wrapper = soup.find("div")
    if wrapper is None:
        return text
    for img in wrapper.find_all("img"):
        # Drop any height carried over from the source markup so the fixed
        # width + aspect ratio decide the rendered height. Keep (or set) an
        # explicit ``width`` attribute so RSS readers that strip CSS still
        # render every poster at the same column width.
        img.attrs.pop("height", None)
        img["width"] = str(width)
        img["style"] = poster_style_for(width)
    return wrapper.decode_contents()


def _previous_pub_dates(output_path: Path) -> dict[str, datetime]:
    """guid/link -> pubDate from the feed currently published at output_path.

    The committed feed file is the only record that survives between CI
    runs, so it is also the first-seen store: an item that was published
    last hour keeps that pubDate this hour instead of being stamped "now"
    again (which would make it perpetually unread in every reader).
    """
    dates: dict[str, datetime] = {}
    try:
        root = ET.parse(output_path).getroot()
    except (OSError, ET.ParseError):
        return dates
    channel = root.find("channel")
    if channel is None:
        return dates
    for item in channel.findall("item"):
        raw = item.findtext("pubDate")
        if not raw:
            continue
        try:
            parsed = parsedate_to_datetime(raw.strip())
        except (TypeError, ValueError):
            continue
        if parsed is None:
            continue
        parsed = _ensure_timezone(parsed)
        for key in (item.findtext("guid"), item.findtext("link")):
            if key and key.strip():
                dates.setdefault(key.strip(), parsed)
    return dates


def source_fingerprint(
    title: str, pub_date: datetime | None, description: str | None
) -> str:
    """Fingerprint of a source item as generation saw it.

    Title + date + excerpt text: the three things that move when an
    article is edited in a way the feed can see. Stored in the body-cache
    stamp so the next run can tell "unchanged, reuse the body" from
    "changed, refetch" without keeping the excerpt itself.
    """
    parts = [
        _WS_NORMALISE_RE.sub(" ", title or "").strip().lower(),
        pub_date.astimezone(UTC).isoformat() if pub_date else "",
        _html_to_text(description or "").lower(),
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:32]


_WS_NORMALISE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class _PreviousItem:
    title: str
    pub_date: datetime | None
    body: str
    author: str | None
    stamp_state: str | None
    stamp_fetched: datetime | None
    stamp_source: str | None


def _previous_items(output_path: Path) -> dict[str, _PreviousItem]:
    """guid/link -> item from the feed currently published at output_path."""
    previous: dict[str, _PreviousItem] = {}
    try:
        root = ET.parse(output_path).getroot()
    except (OSError, ET.ParseError):
        return previous
    channel = root.find("channel")
    if channel is None:
        return previous
    for item in channel.findall("item"):
        # The body is content:encoded, never the summary (gotcha 39): a
        # carry-forward that read description would republish the 320-char
        # summary as the article and mark it cached.
        body = item.findtext(f"{{{CONTENT_NS}}}encoded") or ""
        stamp = item.find(BODY_CACHE_TAG)
        fetched = None
        if stamp is not None and stamp.get("fetched"):
            try:
                fetched = datetime.fromisoformat(stamp.get("fetched") or "")
            except ValueError:
                fetched = None
            if fetched is not None:
                fetched = _ensure_timezone(fetched)
        pub_date = None
        raw_date = item.findtext("pubDate")
        if raw_date:
            try:
                pub_date = parsedate_to_datetime(raw_date.strip())
            except (TypeError, ValueError):
                pub_date = None
            if pub_date is not None:
                pub_date = _ensure_timezone(pub_date)
        entry = _PreviousItem(
            title=(item.findtext("title") or "").strip(),
            pub_date=pub_date,
            body=body,
            author=(item.findtext(f"{{{DC_NS}}}creator") or "").strip() or None,
            stamp_state=stamp.get("state") if stamp is not None else None,
            stamp_fetched=fetched,
            stamp_source=stamp.get("source") if stamp is not None else None,
        )
        for key in (item.findtext("guid"), item.findtext("link")):
            if key and key.strip():
                previous.setdefault(key.strip(), entry)
    return previous


def body_cache_ttl(key: str, body_visible_len: int) -> timedelta:
    """TTL for one cached body: jittered, short for stubs.

    Deterministic in ``key`` (the item GUID/link) so every run agrees
    when this item refreshes, while different items spread across
    5-9 days instead of expiring together.
    """
    if body_visible_len < BODY_CACHE_SHORT_VISIBLE:
        return BODY_CACHE_SHORT_TTL
    digest = hashlib.sha256((key or "").encode("utf-8")).digest()
    span = int(BODY_CACHE_TTL_JITTER.total_seconds() * 2)
    offset = int.from_bytes(digest[:4], "big") % (span + 1) - span // 2
    return BODY_CACHE_TTL + timedelta(seconds=offset)


def _body_cache_decision(
    previous: _PreviousItem | None,
    *,
    title: str,
    pub_date: datetime | None,
    description: str | None,
    fingerprint: str,
    now: datetime,
    key: str = "",
) -> tuple[str, datetime | None, str]:
    """(state, fetched, reason) for this item: reused / refresh / fetch.

    ``reused`` carries the previous body and skips the article fetch;
    ``refresh`` carries it as a fallback while enrichment refetches;
    ``fetch`` publishes the source excerpt and enrichment fetches.
    ``reason`` names why a refresh happens (changed/ttl/short/future)
    so enrichment can count refresh causes in feed-stats.
    """
    if previous is None or len(_html_to_text(previous.body)) < _BODY_CACHE_MIN_VISIBLE:
        return "fetch", None, "new"
    if previous.stamp_state in ("cached", "reused", "refresh"):
        fetched = previous.stamp_fetched
        # A future stamp (clock skew, hand-edited feed) would otherwise
        # be reused until real time catches up with it. Clamp it to now:
        # the body is trusted once, then ages normally from here.
        future = fetched is not None and fetched > now
        if future:
            fetched = now
        unchanged = (
            previous.stamp_source == fingerprint
            if previous.stamp_source
            else _looks_unchanged(previous, title, pub_date, description)
        )
        body_len = len(_html_to_text(previous.body))
        ttl = body_cache_ttl(key, body_len)
        if unchanged and fetched is not None and now - fetched < ttl:
            return "reused", fetched, "future-clamped" if future else ""
        # Changed or past TTL: refetch, but keep the old body as the
        # fallback so a failed refresh never downgrades a full article
        # to the excerpt.
        if not unchanged:
            reason = "changed"
        elif body_len < BODY_CACHE_SHORT_VISIBLE:
            reason = "short"
        else:
            reason = "ttl"
        return "refresh", fetched, reason
    if previous.stamp_state == "fetch":
        # Last run could not fetch this item; the published body is the
        # excerpt, not a cached article. Retry the fetch.
        return "fetch", None, "retry"
    # No stamp: a body published before the cache existed. Infer "this was
    # enriched" only when it is plainly more than the excerpt, and start
    # its TTL now.
    if _looks_unchanged(previous, title, pub_date, description) and _inferred_enriched(
        previous, description
    ):
        return "reused", now, "migrated"
    return "fetch", None, "new"


def _looks_unchanged(
    previous: _PreviousItem,
    title: str,
    pub_date: datetime | None,
    description: str | None,
) -> bool:
    """Title/date/excerpt agreement between source item and previous item."""
    if _WS_NORMALISE_RE.sub(" ", title).strip().lower() != _WS_NORMALISE_RE.sub(
        " ", previous.title
    ).strip().lower():
        return False
    if (
        pub_date is not None
        and previous.pub_date is not None
        and abs((pub_date - previous.pub_date).total_seconds()) > 60
    ):
        return False
    excerpt = _html_to_text(description or "").lower()
    if len(excerpt) < 40:
        return True
    body_text = _html_to_text(previous.body).lower()
    # The excerpt is normally the article's opening; an edit at the top
    # breaks the overlap and forces a refetch.
    return excerpt[:80] in body_text or body_text[:80] in excerpt


def _inferred_enriched(previous: _PreviousItem, description: str | None) -> bool:
    body_len = len(_html_to_text(previous.body))
    excerpt_len = len(_html_to_text(description or ""))
    if body_len < _BODY_CACHE_MIGRATION_MIN_VISIBLE:
        return False
    return excerpt_len == 0 or body_len >= _BODY_CACHE_MIGRATION_RATIO * excerpt_len


def generate_rss(
    items: Iterable[ParsedItem],
    site_name: str,
    site_url: str,
    category: str | None,
    output_path: Path,
    source_url: str | None = None,
    content_modules: tuple[str, ...] | None = None,
    language: str = "en",
    pub_date_policy: str = "source",
    body_mode: str | None = None,
    poster_width: int = POSTER_IMG_WIDTH,
    first_seen: FirstSeenStore | None = None,
) -> None:
    """
    Generate RSS 2.0 feed into `feeds/`.

    Relative item links are resolved against site_url so readers get absolute URLs.
    The channel <link> (and therefore the reader's "open website" target) is
    source_url when given, else site_url, so a feed fetched from an endpoint can
    still advertise the real source site.

    ``content_modules`` is the feed's resolved module list. The air date is only
    written when the ``air-date`` module is enabled; ``None`` (a direct caller
    that predates the registry) keeps the old behaviour and writes it. The
    streaming enricher then places the paragraph above the poster, where the
    item's identity is.

    ``pub_date_policy``: ``"source"`` trusts the scraped date as the publish
    date (articles); ``"first-seen"`` treats the scraped date as the
    air/release date -- kept as the body line and ``dc:date`` -- and stamps
    ``pubDate`` with when the item first appeared in this feed, persisted
    through the previously published file. Either way every item gets a
    pubDate: dateless items are stamped by fetch time in readers, which
    breaks ordering, Today and expiry.

    ``body_mode`` is the site's resolved body mode for article feeds
    (``"article"`` / ``"syndicated"`` / ``"excerpt"``; ``None`` for
    streaming and direct callers). For ``"article"`` the previously
    published enriched body is carried forward by GUID/link when the
    source item is unchanged and within ``BODY_CACHE_TTL``, stamped
    ``reused`` so enrichment fetches only new/changed items; a changed
    or expired body is carried as a ``refresh`` fallback. Syndicated and
    excerpt feeds always publish the fresh source body -- carrying the
    old one would freeze publisher edits. The previous ``dc:creator``
    is carried for every article mode when the source states no author
    and the title is unchanged, so switching a feed to syndicated does
    not regress its bylines.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    generated_at = _now_utc()
    # First-seen tombstones (core/first_seen.py): the previous feed file
    # only remembers items it still contains, so an item that fell out
    # and returned was re-stamped "now". The engine passes one shared
    # store per run and saves it once; a direct caller gets a store
    # loaded from (and saved back to) the output directory.
    own_store = first_seen is None
    store = first_seen or FirstSeenStore.load(output_path.parent)
    # Every scraped string is stripped of XML-illegal characters on the way
    # in; write_feed_tree strips again and validates before replacing the
    # previous file, so no single missed field can publish invalid XML.
    site_name = strip_xml_illegal_chars(site_name)
    site_url = strip_xml_illegal_chars(site_url)
    link_href = strip_xml_illegal_chars(source_url or site_url)
    category = strip_xml_illegal_chars(category) if category else category

    fg = _build_feed(
        feed_title=site_name,
        site_url=site_url,
        link_href=link_href,
        output_path=output_path,
        description=f"Feed generated for {site_name}",
        generated_at=generated_at,
        language=language,
    )
    previous_dates = _previous_pub_dates(output_path)
    previous_items = _previous_items(output_path) if body_mode else {}
    release_dates: dict[str, str] = {}
    authors: dict[str, str] = {}
    body_stamps: dict[str, dict[str, str]] = {}

    for item in items:
        item_link = strip_xml_illegal_chars(item.link or "")
        # Preserve magnet links as‑is; urljoin would incorrectly resolve them and may produce malformed URLs.
        absolute_link = (
            item_link
            if item_link.lower().startswith("magnet:")
            else urljoin(site_url, item_link)
        )
        # A declared GUID (PreDB dedupe-key hash) outlives link churn;
        # everything else keeps GUID == link.
        item_guid = strip_xml_illegal_chars(item.guid or "").strip() or absolute_link
        fe = fg.add_entry()
        fe.id(item_guid)
        fe.title(strip_xml_illegal_chars(item.title or ""))
        fe.link(href=absolute_link)
        # Body cache: decide before the source description is written, so
        # a reused/refresh body replaces the excerpt generation would
        # otherwise publish (and enrichment then refetch over).
        carried_body: str | None = None
        # A byline the source states is always published; article modes
        # additionally carry the previous byline when the source is silent.
        author = strip_xml_illegal_chars(item.author or "").strip() or None
        if author:
            authors[item_guid] = author
        if body_mode:
            previous_item = (
                previous_items.get(item_guid) or previous_items.get(absolute_link)
            )
            scraped_for_fp = _ensure_timezone(item.pub_date) if item.pub_date else None
            fingerprint = source_fingerprint(
                item.title or "", scraped_for_fp, item.description
            )
            if (
                author is None
                and previous_item is not None
                and previous_item.author
                and _looks_unchanged(
                    previous_item, item.title or "", scraped_for_fp, item.description
                )
            ):
                authors[item_guid] = previous_item.author
            if body_mode == "article":
                state, fetched, reason = _body_cache_decision(
                    previous_item,
                    title=item.title or "",
                    pub_date=scraped_for_fp,
                    description=item.description,
                    fingerprint=fingerprint,
                    now=generated_at,
                    key=item_guid,
                )
                stamp = {"state": state, "source": fingerprint}
                if reason:
                    stamp["reason"] = reason
                if fetched is not None:
                    stamp["fetched"] = fetched.astimezone(UTC).isoformat(
                        timespec="seconds"
                    )
                body_stamps[item_guid] = stamp
                if state in ("reused", "refresh") and previous_item is not None:
                    # Sanitise, but do not re-normalise: the carried body
                    # already went through enrich+fix, and poster-width
                    # normalisation would re-pin article illustrations
                    # the fix stage deliberately un-pinned.
                    carried_body = absolutise_html_urls(
                        sanitise_article_html(previous_item.body), absolute_link
                    )
        if carried_body:
            fe.description(
                summary_from_html(carried_body)
                or strip_xml_illegal_chars(item.title or "")
            )
            fe.content(carried_body, type="html")
        elif item.description:
            desc = _normalize_description_html(
                absolutise_html_urls(item.description, absolute_link), poster_width
            )
            # Append air date as a new line inside the description body, so feeds
            # that surface the date in <pubDate> also surface it in the item body.
            # Only when the feed's air-date module is enabled: a news feed has no
            # air date, and the module is the switch that says so.
            if item.pub_date and (
                content_modules is None or "air-date" in content_modules
            ):
                date_line = (
                    f'<br><p id="feed-day">'
                    f"<strong>Air date:</strong> "
                    f"{item.pub_date.strftime('%Y-%m-%d')}</p>"
                )
                soup = BeautifulSoup(f"<div>{desc}</div>", "html.parser")
                wrapper = soup.find("div")
                if wrapper is not None:
                    wrapper.append(BeautifulSoup(date_line, "html.parser"))
                    desc = wrapper.decode_contents()
            # Summary in description, full HTML only in content:encoded.
            fe.description(summary_from_html(desc) or strip_xml_illegal_chars(item.title or ""))
            fe.content(desc, type="html")
        scraped = _ensure_timezone(item.pub_date) if item.pub_date else None
        previous = previous_dates.get(item_guid) or previous_dates.get(absolute_link)
        # A previous pubDate in the future is a release date an older build
        # published as pubDate, not a first-seen stamp; it must not pin the
        # item to that future date forever.
        if previous is not None and previous > generated_at:
            previous = None
        # Tombstone: the item may have aged out of the previous file and
        # come back; its original first-seen stamp still applies.
        tombstone = store.lookup(output_path.name, item_guid, absolute_link)
        if tombstone is not None and tombstone > generated_at:
            tombstone = None
        known = min(
            (stamp for stamp in (previous, tombstone) if stamp is not None),
            default=None,
        )
        if pub_date_policy == "first-seen":
            published_at = known or generated_at
            if scraped is not None:
                release_dates[item_guid] = scraped.date().isoformat()
            store.record(
                output_path.name, [item_guid, absolute_link],
                published_at, now=generated_at,
            )
        elif scraped is not None and scraped <= generated_at:
            published_at = scraped
        else:
            # Dateless (or future-dated) source item: pubDate is a
            # first-seen stamp, so it gets tombstone treatment too.
            published_at = known or generated_at
            store.record(
                output_path.name, [item_guid, absolute_link],
                published_at, now=generated_at,
            )
        fe.pubDate(published_at)
        fe.updated(published_at)
        seen_categories: set[str] = set()
        for term in [category, *(item.categories or [])]:
            term = strip_xml_illegal_chars(str(term)).strip() if term else ""
            if term and term.lower() not in seen_categories:
                seen_categories.add(term.lower())
                fe.category(term=term)

    _write_feed(
        fg,
        output_path,
        site_name,
        link_href=link_href,
        generated_at=generated_at,
        failure=False,
        release_dates=release_dates,
        authors=authors,
        body_stamps=body_stamps,
    )
    if own_store:
        # Best-effort: a store write failure must not fail a feed that
        # already published; the previous-file lookup still covers the
        # next run.
        try:
            store.save(now=generated_at)
        except OSError as exc:
            logger.warning(
                "feed.first_seen_save_failed",
                feed=output_path.name,
                error=str(exc)[:160],
            )


def is_failure_feed_title(title: str | None) -> bool:
    return bool(title and title.endswith(FAILURE_TITLE_SUFFIX))


def _build_feed(
    feed_title: str,
    site_url: str,
    link_href: str,
    output_path: Path,
    description: str,
    generated_at: datetime,
    language: str = "en",
) -> FeedGenerator:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    fg = FeedGenerator()
    fg.id(strip_xml_illegal_chars(site_url))
    fg.title(strip_xml_illegal_chars(feed_title))
    fg.link(href=strip_xml_illegal_chars(link_href), rel="alternate")
    fg.link(href=_feed_self_link_href(output_path), rel="self")
    fg.description(strip_xml_illegal_chars(description))
    fg.language(strip_xml_illegal_chars(language) or "en")
    fg.pubDate(generated_at)
    fg.updated(generated_at)
    fg.ttl(str(FEED_TTL_MINUTES))
    return fg


def _write_feed(
    fg: FeedGenerator,
    output_path: Path,
    site_name: str,
    link_href: str,
    generated_at: datetime,
    failure: bool,
    release_dates: dict[str, str] | None = None,
    authors: dict[str, str] | None = None,
    body_stamps: dict[str, dict[str, str]] | None = None,
) -> None:
    # Build beside the target, never on top of it: if the generated document
    # does not parse, the previous feed stays published (keep-last-good) and
    # the failure surfaces to the engine as a transient site failure instead
    # of replacing a healthy feed with one no reader can open.
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=output_path.parent, prefix=output_path.name + ".", suffix=".tmp"
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        fg.rss_file(tmp_path, pretty=True)
        _decorate_rss_file(
            tmp_path,
            link_href=link_href,
            generated_at=generated_at,
            release_dates=release_dates,
            authors=authors,
            body_stamps=body_stamps,
        )
        error = feed_xml_error(tmp_path)
        if error is not None:
            raise ValueError(
                f"generated feed for {site_name} is not valid XML: {error}"
            )
        os.replace(tmp_path, output_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    logger_method = logger.warning if failure else logger.info
    event = "feed.failure_generated" if failure else "feed.generated"
    logger_method(
        event,
        site=site_name,
        rss=str(output_path),
    )


def _ensure_timezone(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _decorate_rss_file(
    output_path: Path,
    link_href: str,
    generated_at: datetime,
    release_dates: dict[str, str] | None = None,
    authors: dict[str, str] | None = None,
    body_stamps: dict[str, dict[str, str]] | None = None,
) -> None:
    tree = ET.parse(output_path)
    root = tree.getroot()
    channel = root.find("channel")
    if channel is None:  # pragma: no cover - defensive
        return

    _upsert_child_text(channel, "link", link_href)
    _upsert_child_text(channel, "pubDate", format_datetime(generated_at))
    _upsert_child_text(channel, "ttl", str(FEED_TTL_MINUTES))
    _upsert_child_text(
        channel,
        f"{{{SYNDICATION_NS}}}updatePeriod",
        FEED_UPDATE_PERIOD,
    )
    _upsert_child_text(
        channel,
        f"{{{SYNDICATION_NS}}}updateFrequency",
        FEED_UPDATE_FREQUENCY,
    )

    _ensure_hub_link(channel)

    for item in channel.findall("item"):
        finalise_item(item)
        guid = (item.findtext("guid") or "").strip()
        release = (release_dates or {}).get(guid)
        if release:
            dc_date = item.find(f"{{{DC_NS}}}date")
            if dc_date is None:
                dc_date = ET.SubElement(item, f"{{{DC_NS}}}date")
            dc_date.text = release
        author = (authors or {}).get(guid)
        if author:
            creator = item.find(f"{{{DC_NS}}}creator")
            if creator is None:
                creator = ET.SubElement(item, f"{{{DC_NS}}}creator")
            creator.text = author
        stamp = (body_stamps or {}).get(guid)
        if stamp:
            element = item.find(BODY_CACHE_TAG)
            if element is None:
                element = ET.SubElement(item, BODY_CACHE_TAG)
            element.attrib.clear()
            element.attrib.update(stamp)

    write_feed_tree(tree, output_path)


def _ensure_hub_link(channel: ET.Element) -> None:
    """Add WebSub hub link for real-time updates if not already present."""
    hub_tag = f"{{{ATOM_NS}}}link"
    for link in channel.findall(hub_tag):
        if link.attrib.get("rel") == "hub":
            return
    hub_link = ET.SubElement(channel, hub_tag)
    hub_link.set("href", WEBSUB_HUB_URL)
    hub_link.set("rel", "hub")


def _upsert_child_text(parent: ET.Element, tag: str, text: str) -> None:
    child = parent.find(tag)
    if child is None:
        child = ET.SubElement(parent, tag)
    child.text = text
