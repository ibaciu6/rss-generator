# Repository Guidelines

## Orientation

Read [`docs/agent-guide.md`](docs/agent-guide.md) first. It is the authoritative
description of what the project does, how the four pipeline stages work
internally, and the invariants that silently corrupt output when violated
(enrichment idempotency, `kind` vs `category` routing, the aggressive ad-selector
constraint, the reader gutter sign). `PROJECT.md` is the site-authoring handbook.

## Project Structure & Module Organization

This is a Python 3.11+ RSS/Atom generator for streaming sites. Keep site-specific behavior declarative in `config/sites.yaml`, the repository’s source of truth. Core orchestration and models live in `core/`; HTTP/browser fetching and XPath parsing live in `scraper/`; executable maintenance and generation scripts live in `scripts/`. Tests mirror those areas in `tests/`. Generated feed XML is written under `feeds/`; `index.html` and `feeds.opml` are derived artifacts.

## Build, Test, and Development Commands

Create a virtual environment, install dependencies, then install the Playwright browser:

```bash
python -m venv .venv
pip install --require-hashes -r requirements.txt
python -m playwright install chromium
```

Run the generator with `PYTHONPATH=. python scripts/generate_feeds.py` (or `python -m core.cli generate`, optionally `--site <name>` to regenerate a single feed). Run the complete local pipeline with `generate_feeds.py`, `enrich_feeds.py`, `fix_feeds.py`, then `generate_index.py`. Start the static preview with `./scripts/serve.sh`; use `./scripts/start_reader.sh` to review generated feeds locally.

## Coding Style & Naming Conventions

Use four-space indentation, Python type annotations, and docstrings where they clarify public behavior. Prefer small, testable functions and preserve the existing modular split between `core` and `scraper`. Use `snake_case` for modules, functions, variables, and YAML keys; use `PascalCase` for classes (for example, `SiteConfig`). Do not hardcode site lists in Python—extend `config/sites.yaml` following existing entries. Ruff is configured in `pyproject.toml` and enforced by `lint.yml`; run `.venv/bin/python -m ruff check .` and match nearby code.

## Code Review (mandatory before every push)

Review the exact commits you are about to push (`git diff origin/main...HEAD`)
before pushing them. The review skill is vendored at
`.agents/skills/talos-code-reviewer/SKILL.md` (`.claude/skills/talos-code-reviewer`
symlinks to it). Its five checks, mapped to this repository:

1. **Architecture** — site behavior stays declarative in `config/sites.yaml`;
   no hardcoded site lists in Python, no new absolute paths, no cross-module
   reach-ins.
2. **Security** — no secrets in the diff; any string that comes from outside
   (a scraped URL, an item's `<link>`) is escaped before it is interpolated into
   generated HTML; no unsafe defaults. The pages password: `.pages_pass.txt` is
   gitignored and must never be committed; only the public PBKDF2 verifier in
   `config/pages-gate.json` may be.
3. **Idiomaticity** — `.venv/bin/python -m ruff check .` is clean and the change
   reads like the module around it.
4. **Testing** — the behavior is covered, with a negative case for
   security-relevant logic, and `PYTHONPATH=. .venv/bin/python -m pytest tests/`
   is green. Check the change against the invariants in
   `docs/agent-guide.md` §13 that it touches — especially idempotency for a
   stage that rewrites generated HTML.
5. **Documentation** — user-visible behavior, schema and workflow changes are
   documented, and no claim left in the docs contradicts the code.

Fix what the review finds, then record it: every pushed commit carries a
`Reviewed-by: talos-code-reviewer <date>` trailer. `.githooks/pre-push` is the
backstop — it requires that trailer before the push leaves the machine. Enable it once per clone:

```bash
git config core.hooksPath .githooks
```

Bypass it only deliberately, with `SKIP_CODE_REVIEW=1`.

## Git Workflow

- **Review before you push** — see [Code Review](#code-review-mandatory-before-every-push)
  above; a push without a review is a bug in the process.
- **Work on a branch and open a pull request.** This is the process the
  repository actually runs (PRs with the `tests.yml`/`lint.yml`/
  `secret-scan.yml` gates, merged when green; delete the branch after
  merge). Do not push directly to `main`: that bypasses the test gate.
  The only direct-to-`main` writer is the `update.yml` bot publishing
  generated feeds.
- `main` also receives the hourly `chore(feeds)` commits, so it can move under
  you: `git fetch origin` and rebase your branch onto `origin/main` before
  pushing. Those commits touch only `feeds/`, so the rebase is normally clean.
- **ALWAYS monitor GitHub Actions after pushing/merging.** A PR triggers
  `tests.yml`, `lint.yml` (ruff) and `secret-scan.yml` (gitleaks); a merge
  to `main` additionally triggers CodeQL and the long `update.yml`
  generate/enrich/publish run, whose internal test step is a second gate.
  Check the latest runs (`gh run list --limit 5`) and follow up on any
  failure. Never leave failing CI unattended, and distinguish merged,
  checks-green and published/live when reporting.
- **Watch the CodeQL comments and fix what they find.** CodeQL alerts that are
  genuinely test-only can be dismissed as `used in tests` with a reason; do not
  contort a test to satisfy the rule. A failing CodeQL check may reflect an
  alert already on `main`, not one you introduced — GitHub counts any alert in
  a file the change touches — so check the alert's `most_recent_instance.ref`
  before re-fixing code that is already fixed.
- **Fix a finding by removing the construct, not by proving it safe.** The
  reader's `?feed=` handler built a path from the query string and then proved
  containment; the fix was an allowlist, because a name that is not one of the
  files in `feeds/` cannot name a file outside it.

## Testing Guidelines

Tests use pytest and are discovered from `tests/`. Name files `test_<area>.py` and tests `test_<behavior>`. Run the suite before submitting:

```bash
PYTHONPATH=. python -m pytest tests/
```

Add focused coverage for parser, fetcher, config, or feed behavior you change. Avoid tests that depend on live streaming sites unless explicitly needed.

## Commit Guidelines

Follow the repository’s conventional, scoped commit style: `feat(index): ...`, `fix(fetcher): ...`, or `refactor(opml): ...`; keep the subject imperative and concise. Keep each commit focused, describe the user-visible effect, link an issue when applicable, and update documentation for schema or workflow changes. For site changes, update `config/sites.yaml` and confirm the test suite passes; do not commit generated output — the `update.yml` workflow produces and commits the published feeds, `index.html` and `feeds.opml`. Do not commit secrets; put local credentials such as `TMDB_API_KEY` in the ignored `.env` file.
