#!/usr/bin/env python3
"""Regenerate the player page's server registry from the Python source.

``scripts/enrichers/player_servers.py`` is the single source of truth
for embed servers (ids, labels, URL templates, ``needs_imdb``) and for
the player page's default server row. ``player/index.html`` carries a
generated copy between markers; run this after editing the registry:

    python scripts/generate_player.py           # rewrite in place
    python scripts/generate_player.py --check   # fail if drifted

The drift test in ``tests/test_phase_d_features.py`` runs the check, so
the two copies cannot silently diverge again (the pre-Phase-D drift
published phantom ``tt<tmdb>`` links for IMDb-only servers).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAYER_PAGE = REPO_ROOT / "player" / "index.html"

BEGIN = "        /* GENERATED:BEGIN player-servers (scripts/generate_player.py) */"
END = "        /* GENERATED:END player-servers */"


def _js_key(server_id: str) -> str:
    """Bare identifier when legal (``vidfast:``), quoted otherwise (``"2embed":``)."""
    return server_id if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", server_id) else json.dumps(server_id)


def render_registry() -> str:
    """The generated JS block: PLAYER_SERVERS + DEFAULT_SERVERS."""
    # Import here so --help works without the package on sys.path games;
    # the script is run from the repo root like its siblings.
    sys.path.insert(0, str(REPO_ROOT))
    from scripts.enrichers.player_servers import PLAYER_DEFAULT_SERVERS, PLAYER_SERVERS

    lines = [
        BEGIN,
        "        // Generated from scripts/enrichers/player_servers.py --",
        "        // edit there and run scripts/generate_player.py.",
        "        const PLAYER_SERVERS = {",
    ]
    entries = list(PLAYER_SERVERS.items())
    for index, (server_id, server) in enumerate(entries):
        fields: list[tuple[str, object]] = [("label", server.label)]
        if server.movie_url:
            fields.append(("movie_url", server.movie_url))
        if server.tv_url:
            fields.append(("tv_url", server.tv_url))
        if server.tv_series_url:
            fields.append(("tv_series_url", server.tv_series_url))
        fields.append(("id_type", server.id_type))
        if server.needs_imdb:
            fields.append(("needs_imdb", True))
        if server.is_external:
            fields.append(("is_external", True))
        lines.append(f"            {_js_key(server_id)}: {{")
        for field_index, (name, value) in enumerate(fields):
            rendered = json.dumps(value) if isinstance(value, str) else "true"
            comma = "," if field_index < len(fields) - 1 else ""
            lines.append(f"                {name}: {rendered}{comma}")
        lines.append("            }" + ("," if index < len(entries) - 1 else ""))
    lines.append("        };")
    lines.append("")
    lines.append(
        "        const DEFAULT_SERVERS = "
        + json.dumps(list(PLAYER_DEFAULT_SERVERS))
        + ";"
    )
    lines.append(END)
    return "\n".join(lines)


def regenerate(page_text: str) -> str:
    """Replace the marked block (or the legacy hand-written one) in the page."""
    block = render_registry()
    if BEGIN in page_text and END in page_text:
        pattern = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.S)
        return pattern.sub(lambda _m: block, page_text, count=1)
    # First adoption: replace the hand-written registry + default row,
    # from `const PLAYER_SERVERS = {` through the DEFAULT_SERVERS line.
    pattern = re.compile(
        r"        const PLAYER_SERVERS = \{.*?\n        const DEFAULT_SERVERS = \[[^\]]*\];",
        re.S,
    )
    if not pattern.search(page_text):
        raise ValueError("player registry block not found in player/index.html")
    return pattern.sub(lambda _m: block, page_text, count=1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true",
        help="exit 1 when player/index.html has drifted from the registry",
    )
    args = parser.parse_args(argv)
    current = PLAYER_PAGE.read_text(encoding="utf-8")
    updated = regenerate(current)
    if args.check:
        if updated != current:
            print(
                "player/index.html registry has drifted from "
                "scripts/enrichers/player_servers.py; run "
                "scripts/generate_player.py",
                file=sys.stderr,
            )
            return 1
        print("player registry in sync")
        return 0
    if updated != current:
        PLAYER_PAGE.write_text(updated, encoding="utf-8")
        print(f"Regenerated registry in {PLAYER_PAGE}")
    else:
        print("player registry already in sync")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
