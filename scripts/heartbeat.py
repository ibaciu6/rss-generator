#!/usr/bin/env python3
"""Dead-man's-switch heartbeat ping (healthchecks.io style).

The pipeline's failure mode that matters most is silence: if the
schedule stops firing or the test step starts failing every run, no
feed updates and nothing says so. A heartbeat inverts that -- an
external monitor expects a ping every period and alerts when one does
not arrive.

Configuration is one environment variable, ``RSS_HEARTBEAT_URL``: the
ping URL a monitor such as healthchecks.io issues for a check. The
convention (healthchecks.io, and compatible services) is:

- ``GET <url>``        -- success
- ``GET <url>/fail``   -- explicit failure
- ``GET <url>/start``  -- run started (optional; enables duration alerts)

Unset means disabled: every function here is a no-op, so local runs and
CI without the secret behave exactly as before. The URL is a capability
(anyone holding it can ping the check), so it is never printed -- log
lines name only the host and the outcome. A ping failure never fails
the pipeline; it is reported and swallowed.

Wiring: ``scripts/ci_feed_summary.py summary`` pings success/failure at
the end of the publish job when the variable is set. The workflow must
pass it through from a secret (see docs/operations.md); until then this
module is inert in CI and usable from any external trigger script:

    RSS_HEARTBEAT_URL=https://hc-ping.com/<uuid> \
        python scripts/heartbeat.py success
"""
from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import urlsplit

import httpx

HEARTBEAT_ENV = "RSS_HEARTBEAT_URL"
_SUFFIXES = {"success": "", "fail": "/fail", "start": "/start"}


def heartbeat_url(status: str = "success", environ: dict | None = None) -> str:
    """Ping URL for ``status``, or "" when heartbeat is not configured.

    Only https URLs are honoured (http on loopback, for tests): the URL
    is a capability and must not travel in cleartext.
    """
    env = os.environ if environ is None else environ
    base = (env.get(HEARTBEAT_ENV) or "").strip().rstrip("/")
    if not base or status not in _SUFFIXES:
        return ""
    parts = urlsplit(base)
    if parts.scheme == "https" and parts.netloc:
        return base + _SUFFIXES[status]
    if parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1"):
        return base + _SUFFIXES[status]
    return ""


def ping(status: str = "success", *, environ: dict | None = None,
         client: httpx.Client | None = None) -> bool:
    """Send one heartbeat ping. True when sent (or disabled), never raises."""
    url = heartbeat_url(status, environ)
    if not url:
        return True  # disabled is not a failure
    host = urlsplit(url).netloc
    try:
        if client is not None:
            response = client.get(url, timeout=10.0)
        else:
            response = httpx.get(url, timeout=10.0, trust_env=False)
    except httpx.HTTPError as exc:
        print(f"WARN  heartbeat ping ({status}) to {host} failed: "
              f"{type(exc).__name__}")
        return False
    if response.status_code >= 400:
        print(f"WARN  heartbeat ping ({status}) to {host} answered "
              f"HTTP {response.status_code}")
        return False
    print(f"Heartbeat ping ({status}) sent to {host}.")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "status", nargs="?", default="success",
        choices=sorted(_SUFFIXES),
        help="ping kind (default: success)",
    )
    args = parser.parse_args(argv)
    # Exit 0 even when the ping fails: a monitor outage must not turn a
    # healthy publish red. The warning line is the signal.
    ping(args.status)
    return 0


if __name__ == "__main__":
    sys.exit(main())
