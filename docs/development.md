## Development Guide

### Requirements

- Python 3.11+
- Playwright (Chromium browsers)

Install dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements.txt
python -m playwright install chromium
```

### Running locally

```bash
python -m core.cli generate
# or
python scripts/generate_feeds.py
```

Feeds are written to `feeds/`.

### Dependencies

Direct dependencies are declared in `requirements.in` (runtime),
`requirements-dev.in` (runtime + pytest/ruff/coverage) and
`requirements-lint.in` (ruff, pinned exactly), each with a floor and
a next-major ceiling. The compiled, hash-pinned locks are
`requirements-runtime.txt` (production/Docker: no test tooling),
`requirements.txt` (runtime+dev: what CI installs, since the publish
job runs the test suite in the same environment) and
`requirements-lint.txt`. Never edit a lock by hand; after changing a
`.in` file, regenerate and commit both:

```bash
pip install uv   # once
scripts/compile_requirements.sh
```

Dependabot proposes lock updates weekly (grouped minor/patch,
auto-merged when the checks pass; majors wait for a human). A test
asserts the three locks agree, so a bump that only touches one lock
fails its PR instead of drifting.

### Running tests

```bash
pytest
# Coverage is report-only (no fail-under gate); CI uploads
# coverage.xml as an artifact and prints skip reasons (-rs).
pytest --cov --cov-report=term -rs
```

### Docker

Build and run:

The Dockerfile lives in `docker/` but copies the whole tree, so the
build context is the repository root:

```bash
docker build -t rss-generator -f docker/Dockerfile .
docker run --rm -v "$PWD/feeds:/app/feeds" rss-generator
```

### Coding style

- Python 3.11+
- Type hints and docstrings where appropriate.
- Modular architecture and small, testable functions.

