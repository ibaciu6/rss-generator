#!/usr/bin/env python3
"""CI-only feed-health helpers for ``.github/workflows/update.yml``.

Three small jobs, all offline and unit-tested in
``tests/test_ci_feed_summary.py``:

``quarantine``
    Validate every ``feeds/*.xml`` as XML *before* the publish step. An
    invalid feed must never reach ``main``/Pages: restore the last published
    copy from ``HEAD`` when that copy is itself valid (keep-last-good, the
    same semantics the engine uses for transient source failures), otherwise
    remove the file so the next successful generation re-adds it. Actions are
    recorded to a JSON report the summary step reads back.

``summary``
    Render the per-run feed-health summary (``$GITHUB_STEP_SUMMARY``) and the
    body of the single deduped feed-health issue from the configured sites,
    the feed files present, ``logs/failed_feeds.txt`` and the quarantine
    report. Pure rendering: the workflow owns the ``gh`` calls.

``fail-if-frozen``
    Failsafe gate for a separate workflow job: exit 1 when any feed in
    ``feed-stats.json`` carries a ``frozen`` alert (streaming feed at
    cap in a <24h window with newest item >2d old -- the PreDB
    episodes freeze of 2026-12-24, where generation succeeded for
    days on an unchanged set). Runs after publish in its own job so
    the run goes red without blocking feeds or the Pages deploy.

``inject-player-key``
    Substitute the player TMDb key placeholder in the staged Pages copy.
    A plain Python ``str.replace`` (not ``sed``), so a key containing ``/``
    or ``&`` cannot corrupt the substitution. The key is read from the
    environment and never printed.

Issue threshold: any failed feed (``site.error`` lines only -- transient
failures never reach ``failed_feeds.txt``), any configured-but-missing feed,
any invalid/quarantined feed, a generation crash, or a per-feed quality
regression from ``feeds/feed-stats.json`` (body-median collapse, author or
image coverage drop vs the previous run) opens/updates the issue.
Staleness (newest item older than ``--stale-days``) is reported in the
summary only: quiet-but-healthy feeds legitimately go weeks between items,
and a permanently-open issue would mask new failures. Two exceptions:
``stale-critical`` (newest item > 30d, from feed-stats) DOES open the
issue -- a month of silence needs a human decision -- while
``omission-risk`` (at cap with a <24h window) stays summary-only as a
standing reminder. When ``RSS_HEARTBEAT_URL`` is set, the summary command
also sends the dead-man's-switch ping (scripts/heartbeat.py).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

ISSUE_TITLE = "Feed health: failures need attention"
PLAYER_KEY_PLACEHOLDER = "__PLAYER_TMDB_API_KEY__"
DEFAULT_STALE_DAYS = 14
_MAX_LISTED = 25
# Quality-alert kinds that never open the issue on their own. Everything
# else (body-collapse, author/img drop/loss, stale-critical) does.
# "failover" is summary-only too: a mirror feed served by its backup
# is the failover working, visible in the summary without opening an
# issue every hour the primary is down. Both sources failing lands in
# failed_feeds and does open it.
SUMMARY_ONLY_ALERT_KINDS = frozenset({"stale", "omission-risk", "failover"})


@dataclass
class FeedHealth:
    """One run's feed health, as rendered into the summary / issue body."""

    configured: list[str] = field(default_factory=list)  # enabled feed files
    present: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)  # "site: error" lines
    invalid: list[dict] = field(default_factory=list)  # {file, error, action}
    stale: list[dict] = field(default_factory=list)  # {file, age_days, newest}
    # Per-feed quality regressions from feeds/feed-stats.json:
    # {file, kind, detail}. Stale-kind alerts are summary-only (below).
    quality_alerts: list[dict] = field(default_factory=list)
    # Fleet fetch totals from the same stats file, when present.
    fetch_totals: dict = field(default_factory=dict)
    stale_days: int = DEFAULT_STALE_DAYS
    audit_outcome: str = ""
    generate_outcome: str = ""
    enrich_outcome: str = ""
    fix_outcome: str = ""
    run_url: str = ""

    @property
    def needs_issue(self) -> bool:
        if self.failed or self.missing or self.invalid:
            return True
        if any(alert.get("kind") not in SUMMARY_ONLY_ALERT_KINDS for alert in self.quality_alerts):
            return True
        return any(
            outcome not in ("", "success", "skipped")
            for outcome in (self.generate_outcome, self.enrich_outcome, self.fix_outcome)
        )

    def problem_lines(self) -> list[str]:
        """Stable, sorted problem identifiers -- the issue fingerprint input."""
        # Fingerprint on site + kind only: the error detail can vary run
        # to run and would otherwise comment on the issue every hour.
        lines = [f"failed: {line.split(':', 1)[0].strip()}" for line in self.failed]
        lines += [f"missing: {name}" for name in self.missing]
        lines += [f"invalid: {entry['file']}" for entry in self.invalid]
        lines += [
            f"quality: {alert['file']}:{alert.get('kind')}"
            for alert in self.quality_alerts
            if alert.get("kind") not in SUMMARY_ONLY_ALERT_KINDS
        ]
        for label, outcome in (
            ("generate", self.generate_outcome),
            ("enrich", self.enrich_outcome),
            ("fix", self.fix_outcome),
        ):
            if outcome not in ("", "success", "skipped"):
                lines.append(f"{label}: {outcome}")
        return sorted(lines)

    @property
    def fingerprint(self) -> str:
        digest = hashlib.sha256("\n".join(self.problem_lines()).encode()).hexdigest()
        return digest[:16]


def configured_feed_files(config_path: Path) -> list[str]:
    """Enabled sites' feed files from ``config/sites.yaml`` (read-only).

    Mirrors ``core.config`` defaults (``enabled: true``,
    ``feed_file: <site>.xml``) without importing the pipeline, so this
    script stays usable even when pipeline imports are broken.
    """
    import yaml  # PyYAML is a pipeline dependency, installed before CI runs this.

    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    sites = data.get("sites") or {}
    files = []
    for name, cfg in sites.items():
        cfg = cfg or {}
        if cfg.get("enabled", True):
            files.append(str(cfg.get("feed_file") or f"{name}.xml"))
    return sorted(files)


def parse_failed_feeds(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _parse_date(text: str) -> datetime | None:
    text = text.strip()
    try:
        parsed = parsedate_to_datetime(text)  # RSS pubDate (RFC 822)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))  # Atom
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def newest_item_date(root: ET.Element) -> datetime | None:
    """Newest *item* date; channel/feed-level dates are build stamps.

    feedgen stamps the channel pubDate with build time, so scanning every
    date element made every feed look fresh and stale detection dead.
    """
    dates = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1] not in ("item", "entry"):
            continue
        for element in item.iter():
            local = element.tag.rsplit("}", 1)[-1]
            if local in ("pubDate", "updated", "published", "date") and element.text:
                parsed = _parse_date(element.text)
                if parsed is not None:
                    dates.append(parsed)
    return max(dates) if dates else None


def validate_feed_bytes(data: bytes) -> str | None:
    """Return an error string when ``data`` is not well-formed XML, else None."""
    if not data.strip():
        return "empty file"
    try:
        ET.fromstring(data)
    except ET.ParseError as exc:
        return str(exc)
    return None


def _read_quality_stats(
    stats_path: Path, *, now: datetime
) -> tuple[list[dict], dict]:
    """Quality alerts + fetch totals from feeds/feed-stats.json.

    The stats file is rewritten by the enrich step of the same run; a
    copy older than three hours belongs to a previous run (enrich was
    skipped or crashed) and its alerts must not reopen the issue.
    """
    try:
        document = json.loads(stats_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], {}
    if not isinstance(document, dict):
        return [], {}
    generated = _parse_date(str(document.get("generated_at") or ""))
    if generated is None or now - generated > timedelta(hours=3):
        return [], {}
    feeds = document.get("feeds")
    if not isinstance(feeds, dict):
        return [], {}
    alerts: list[dict] = []
    totals = {
        "fetch_attempts": 0, "reused": 0, "syndicated_skipped": 0,
        "refresh_ttl": 0, "refresh_changed": 0, "refresh_short": 0,
        "wp_rest_attempts": 0, "wp_rest_success": 0,
        "tmdb_calls": 0, "tmdb_429": 0, "tmdb_miss": 0,
    }
    for filename in sorted(feeds):
        entry = feeds[filename]
        if not isinstance(entry, dict):
            continue
        for key in totals:
            value = entry.get(key)
            if isinstance(value, int):
                totals[key] += value
        for alert in entry.get("alerts") or []:
            if isinstance(alert, dict) and alert.get("kind"):
                alerts.append(
                    {
                        "file": filename,
                        "kind": alert["kind"],
                        "detail": str(alert.get("detail") or ""),
                    }
                )
    return alerts, totals


def collect_health(
    *,
    config_path: Path,
    feeds_dir: Path,
    failed_file: Path | None,
    invalid_report: Path | None = None,
    stats_file: Path | None = None,
    stale_days: int = DEFAULT_STALE_DAYS,
    now: datetime | None = None,
    audit_outcome: str = "",
    generate_outcome: str = "",
    enrich_outcome: str = "",
    fix_outcome: str = "",
    run_url: str = "",
) -> FeedHealth:
    now = now or datetime.now(UTC)
    configured = configured_feed_files(config_path) if config_path.exists() else []
    present_paths = sorted(feeds_dir.glob("*.xml")) if feeds_dir.is_dir() else []
    present = [path.name for path in present_paths]
    failed = (
        parse_failed_feeds(failed_file.read_text(encoding="utf-8", errors="replace"))
        if failed_file is not None and failed_file.exists()
        else []
    )

    invalid: dict[str, dict] = {}
    if invalid_report is not None and invalid_report.exists():
        try:
            for entry in json.loads(invalid_report.read_text(encoding="utf-8")):
                invalid[entry["file"]] = entry
        except (ValueError, KeyError, TypeError):
            pass  # a corrupt report must not break the summary; live scan below still runs

    stale = []
    for path in present_paths:
        data = path.read_bytes()
        error = validate_feed_bytes(data)
        if error is not None:
            invalid.setdefault(path.name, {"file": path.name, "error": error, "action": "still present"})
            continue
        newest = newest_item_date(ET.fromstring(data))
        if newest is not None and now - newest > timedelta(days=stale_days):
            stale.append(
                {"file": path.name, "age_days": (now - newest).days, "newest": newest.date().isoformat()}
            )

    quality_alerts, fetch_totals = _read_quality_stats(
        stats_file or (feeds_dir / "feed-stats.json"), now=now
    )
    return FeedHealth(
        configured=configured,
        present=present,
        missing=[name for name in configured if name not in present],
        failed=failed,
        invalid=[invalid[name] for name in sorted(invalid)],
        stale=sorted(stale, key=lambda entry: -entry["age_days"]),
        quality_alerts=quality_alerts,
        fetch_totals=fetch_totals,
        stale_days=stale_days,
        audit_outcome=audit_outcome,
        generate_outcome=generate_outcome,
        enrich_outcome=enrich_outcome,
        fix_outcome=fix_outcome,
        run_url=run_url,
    )


def _bullets(lines: list[str]) -> list[str]:
    # Code-span quoted (mentions/HTML inside stay inert) and length-capped:
    # a failed-feed line carries a third-party error string, and 25 uncapped
    # ones could push the issue body past GitHub's size limit, which would
    # make the health issue itself fail to open.
    shown = [
        f"- `{line[:300].replace('`', chr(39))}`" for line in lines[:_MAX_LISTED]
    ]
    if len(lines) > _MAX_LISTED:
        shown.append(f"- …and {len(lines) - _MAX_LISTED} more")
    return shown


def render_health_markdown(health: FeedHealth, *, heading: str) -> str:
    lines = [
        heading,
        "",
        "| Metric | Count |",
        "|---|---|",
        f"| Configured (enabled) feeds | {len(health.configured)} |",
        f"| Feed files present | {len(health.present)} |",
        f"| Failed this run | {len(health.failed)} |",
        f"| Missing (configured, no file) | {len(health.missing)} |",
        f"| Invalid XML (quarantined) | {len(health.invalid)} |",
        f"| Stale (newest item > {health.stale_days}d) | {len(health.stale)} |",
        f"| Quality regressions (vs previous run) | "
        f"{sum(1 for a in health.quality_alerts if a.get('kind') not in SUMMARY_ONLY_ALERT_KINDS)} |",
        "",
    ]
    if health.fetch_totals:
        totals = health.fetch_totals
        lines.append(
            f"- Article fetches this run: {totals.get('fetch_attempts', 0)}"
            f" | bodies reused from cache: {totals.get('reused', 0)}"
            f" | syndicated (no fetch): {totals.get('syndicated_skipped', 0)}"
            f" | refreshes (ttl/changed/short): {totals.get('refresh_ttl', 0)}"
            f"/{totals.get('refresh_changed', 0)}/{totals.get('refresh_short', 0)}"
        )
        if totals.get("wp_rest_attempts") or totals.get("tmdb_calls"):
            lines.append(
                f"- WP REST bodies: {totals.get('wp_rest_success', 0)}"
                f"/{totals.get('wp_rest_attempts', 0)} attempts"
                f" | TMDb calls: {totals.get('tmdb_calls', 0)}"
                f" (429s: {totals.get('tmdb_429', 0)},"
                f" unmatched items: {totals.get('tmdb_miss', 0)})"
            )
    if health.generate_outcome:
        lines.append(f"- Generate step outcome: `{health.generate_outcome}`")
    if health.fix_outcome:
        lines.append(f"- Post-process (fix) step outcome: `{health.fix_outcome}`")
    if health.audit_outcome:
        lines.append(
            f"- `scripts/audit_feeds.py` outcome: `{health.audit_outcome}` "
            "(see the run log / `audit_feeds.log`; audit failures alone do not "
            "open the health issue -- invalid XML, failures and missing feeds do)"
        )
    if health.run_url:
        lines.append(f"- Run: {health.run_url}")
    if lines[-1] != "":
        lines.append("")

    if health.failed:
        lines += ["### Failed feeds", *_bullets(health.failed), ""]
    if health.missing:
        lines += ["### Missing feeds (configured but no file published)", *_bullets(health.missing), ""]
    if health.invalid:
        lines += [
            "### Invalid feeds",
            *_bullets(
                [f"{e['file']}: {e['error']} -> {e.get('action', 'quarantined')}" for e in health.invalid]
            ),
            "",
        ]
    regressions = [
        a for a in health.quality_alerts
        if a.get("kind") not in SUMMARY_ONLY_ALERT_KINDS
    ]
    if regressions:
        lines += [
            "### Quality regressions (vs previous run)",
            *_bullets(
                [f"{a['file']}: {a.get('kind')} -- {a.get('detail')}" for a in regressions]
            ),
            "",
        ]
    failovers = [a for a in health.quality_alerts if a.get("kind") == "failover"]
    if failovers:
        lines += [
            "### Mirror failovers (summary only, no issue)",
            *_bullets(
                [f"{a['file']}: {a.get('detail')}" for a in failovers]
            ),
            "",
        ]
    omission = [a for a in health.quality_alerts if a.get("kind") == "omission-risk"]
    if omission:
        lines += [
            "### Omission-risk windows (summary only, no issue)",
            *_bullets(
                [f"{a['file']}: {a.get('detail')}" for a in omission]
            ),
            "",
        ]
    if health.stale:
        lines += [
            "### Stale feeds (summary only, no issue)",
            *_bullets([f"{e['file']}: newest item {e['newest']} ({e['age_days']}d ago)" for e in health.stale]),
            "",
        ]
    if not health.needs_issue:
        lines += ["No failed, missing, invalid or regressed feeds this run. ✅", ""]
    return "\n".join(lines)


def render_issue_body(health: FeedHealth) -> str:
    body = render_health_markdown(health, heading="## Feed health")
    return (
        f"<!-- feed-health-fingerprint: {health.fingerprint} -->\n"
        "Opened/updated automatically by `update.yml` when a run has failed, "
        "missing or invalid feeds. This single issue is updated in place "
        "(no new issue per run) and closed automatically on the first clean "
        "run.\n\n" + body
    )


def quarantine_invalid_feeds(feeds_dir: Path, *, restore) -> list[dict]:
    """Remove/restore every invalid feed in ``feeds_dir``; return the report.

    ``restore(name) -> bytes | None`` supplies the last published copy.
    """
    report = []
    if not feeds_dir.is_dir():
        return report
    for path in sorted(feeds_dir.glob("*.xml")):
        error = validate_feed_bytes(path.read_bytes())
        if error is None:
            continue
        previous = restore(path.name)
        if previous is not None and validate_feed_bytes(previous) is None:
            path.write_bytes(previous)
            action = "restored last published copy"
        else:
            path.unlink()
            action = "removed (no valid published copy; regenerated next run)"
        report.append({"file": path.name, "error": error, "action": action})
    return report


def _restore_from_head(feeds_dir: Path):
    # ``git show HEAD:<path>`` needs a repository-relative path. The
    # workflow passes ``feeds``, but ``./feeds`` or an absolute path (a
    # local run, a future workflow edit) would make every restore miss and
    # quarantine would delete feeds it could have restored.
    try:
        rel_dir = feeds_dir.resolve().relative_to(Path.cwd().resolve())
    except ValueError:
        rel_dir = feeds_dir
    prefix = "" if rel_dir == Path(".") else f"{rel_dir.as_posix()}/"

    def restore(name: str) -> bytes | None:
        if Path(name).name != name:  # never let a feed name escape feeds/
            return None
        result = subprocess.run(
            ["git", "show", f"HEAD:{prefix}{name}"],
            capture_output=True,
            check=False,
        )
        return result.stdout if result.returncode == 0 else None

    return restore


def inject_player_key(path: Path, key: str) -> bool:
    """Replace the placeholder with ``key``; return False when no key/placeholder.

    The placeholder sits in a single-quoted JS string inside an inline
    ``<script>`` block, so escaping must cover both contexts: ``\\`` and
    ``'`` for the string, and ``<``/``>``/``&`` (as ``\\uXXXX``) for the
    script block -- a key containing ``</script>`` would otherwise close
    the element and inject markup, quote escaping notwithstanding.
    Control characters and the JS line separators U+2028/U+2029 are
    escaped the same way. ``/`` needs no escaping (that was the ``sed``
    failure mode this replaces).
    """
    if not key:
        return False
    text = path.read_text(encoding="utf-8")
    if PLAYER_KEY_PLACEHOLDER not in text:
        return False
    escaped = "".join(
        "\\\\" if char == "\\"
        else "\\'" if char == "'"
        else f"\\u{ord(char):04x}"
        if char in "<>&" or ord(char) < 0x20 or ord(char) in (0x2028, 0x2029)
        else char
        for char in key
    )
    path.write_text(text.replace(PLAYER_KEY_PLACEHOLDER, escaped), encoding="utf-8")
    return True


def _cmd_quarantine(args: argparse.Namespace) -> int:
    report = quarantine_invalid_feeds(args.feeds_dir, restore=_restore_from_head(args.feeds_dir))
    args.report_file.parent.mkdir(parents=True, exist_ok=True)
    args.report_file.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for entry in report:
        print(f"::error::Invalid feed {entry['file']}: {entry['error']} -> {entry['action']}")
    print(f"Feed XML validation: {len(report)} invalid feed(s) quarantined.")
    return 0


def _cmd_summary(args: argparse.Namespace) -> int:
    health = collect_health(
        config_path=args.config,
        feeds_dir=args.feeds_dir,
        failed_file=args.failed_file,
        invalid_report=args.invalid_report,
        stats_file=args.stats_file,
        stale_days=args.stale_days,
        audit_outcome=args.audit_outcome,
        generate_outcome=args.generate_outcome,
        enrich_outcome=args.enrich_outcome,
        fix_outcome=args.fix_outcome,
        run_url=args.run_url,
    )
    summary = render_health_markdown(health, heading="## Feed health")
    if args.summary_file:
        with args.summary_file.open("a", encoding="utf-8") as handle:
            handle.write(summary + "\n")
    else:
        print(summary)
    if args.issue_body_file:
        args.issue_body_file.parent.mkdir(parents=True, exist_ok=True)
        args.issue_body_file.write_text(render_issue_body(health), encoding="utf-8")
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"needs_issue={'true' if health.needs_issue else 'false'}\n")
            frozen = any(a.get("kind") == "frozen" for a in health.quality_alerts)
            handle.write(f"frozen={'true' if frozen else 'false'}\n")
            handle.write(f"fingerprint={health.fingerprint}\n")
    for line in health.failed:
        print(f"::warning::Failed feed: {line}")
    for name in health.missing:
        print(f"::warning::Configured feed missing: {name}")
    # Dead-man's switch: this step runs at the end of the publish job,
    # so a ping here means generation ran and published. A generation
    # crash pings /fail explicitly; a schedule that stops firing pings
    # nothing, which is what the monitor alerts on. No-op (and no
    # network) until RSS_HEARTBEAT_URL is passed through from a secret.
    try:
        from scripts.heartbeat import ping as _heartbeat_ping
    except ImportError:  # direct script execution without the package
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from scripts.heartbeat import ping as _heartbeat_ping
    _heartbeat_ping(
        "fail" if health.generate_outcome not in ("", "success", "skipped")
        else "success"
    )
    return 0


def _cmd_fail_if_frozen(args: argparse.Namespace) -> int:
    stats_path = args.stats_file or (args.feeds_dir / "feed-stats.json")
    try:
        doc = json.loads(stats_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"::error::cannot read {stats_path}: {exc}")
        return 1
    frozen = [
        (name, alert.get("detail", ""))
        for name, entry in sorted((doc.get("feeds") or {}).items())
        for alert in entry.get("alerts") or []
        if alert.get("kind") == "frozen"
    ]
    for name, detail in frozen:
        print(f"::error::frozen feed {name}: {detail}")
    if frozen:
        print(f"Failsafe: {len(frozen)} frozen feed(s) -- failing the run.")
        return 1
    print("Failsafe: no frozen feeds.")
    return 0


def _cmd_inject_player_key(args: argparse.Namespace) -> int:
    # Dedicated player-only key when set, pipeline key as fallback. The
    # value is never printed -- only whether substitution happened.
    key = os.environ.get("PLAYER_TMDB_API_KEY") or os.environ.get("TMDB_API_KEY") or ""
    if inject_player_key(args.path, key):
        source = "PLAYER_TMDB_API_KEY" if os.environ.get("PLAYER_TMDB_API_KEY") else "TMDB_API_KEY"
        print(f"Player TMDb key injected from {source}.")
    elif not key:
        print("::warning::PLAYER_TMDB_API_KEY/TMDB_API_KEY unset - the player keeps the title fallback")
    else:
        print("::warning::Player key placeholder not found - nothing substituted")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    quarantine = sub.add_parser("quarantine", help="quarantine invalid feed XML before publish")
    quarantine.add_argument("--feeds-dir", type=Path, default=Path("feeds"))
    quarantine.add_argument("--report-file", type=Path, default=Path("logs/invalid_feeds.json"))
    quarantine.set_defaults(func=_cmd_quarantine)

    summary = sub.add_parser("summary", help="render step summary + issue body")
    summary.add_argument("--config", type=Path, default=Path("config/sites.yaml"))
    summary.add_argument("--feeds-dir", type=Path, default=Path("feeds"))
    summary.add_argument("--failed-file", type=Path, default=Path("logs/failed_feeds.txt"))
    summary.add_argument("--invalid-report", type=Path, default=Path("logs/invalid_feeds.json"))
    summary.add_argument("--stats-file", type=Path, default=None,
                         help="feed-stats.json (default: <feeds-dir>/feed-stats.json)")
    summary.add_argument("--stale-days", type=int, default=DEFAULT_STALE_DAYS)
    summary.add_argument("--audit-outcome", default="")
    summary.add_argument("--generate-outcome", default="")
    summary.add_argument("--enrich-outcome", default="")
    summary.add_argument("--fix-outcome", default="")
    summary.add_argument("--run-url", default="")
    summary.add_argument("--summary-file", type=Path, default=None)
    summary.add_argument("--issue-body-file", type=Path, default=None)
    summary.add_argument("--github-output", type=Path, default=None)
    summary.set_defaults(func=_cmd_summary)

    frozen = sub.add_parser("fail-if-frozen", help="exit 1 if any feed is frozen")
    frozen.add_argument("--feeds-dir", type=Path, default=Path("feeds"))
    frozen.add_argument("--stats-file", type=Path, default=None)
    frozen.set_defaults(func=_cmd_fail_if_frozen)

    inject = sub.add_parser("inject-player-key", help="substitute the player TMDb key placeholder")
    inject.add_argument("--path", type=Path, required=True)
    inject.set_defaults(func=_cmd_inject_player_key)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
