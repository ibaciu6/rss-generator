"""Structural assertions on .github/workflows/*.yml.

These pin the CI invariants from the 2026-12-17 audit (H2/M4/M5/L6) that
are otherwise only visible when a workflow runs: PR test gate, Dependabot
auto-merge restricted to patch/minor after checks pass, least-privilege
permissions, Chromium installed before pytest, the feed validity gate
before publish, and no `sed` key substitution.
"""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML (YAML 1.1) parses the `on:` key as boolean True.
    return workflow.get("on") or workflow.get(True) or {}


def _steps(workflow: dict, job: str) -> list[dict]:
    return workflow["jobs"][job]["steps"]


def _step_names(workflow: dict, job: str) -> list[str]:
    return [step.get("name", "") for step in _steps(workflow, job)]


def test_all_workflows_least_privilege_top_level():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert workflow.get("permissions") == {}, path.name
        for job_name, job in workflow["jobs"].items():
            assert "permissions" in job, f"{path.name}:{job_name} has no job permissions"


def test_action_versions_aligned():
    """One version per shared action, whether tag- or SHA-pinned.

    The workflow patch SHA-pins every action with a `# vX.Y.Z`
    comment (Dependabot maintains both); before it lands the refs
    are major tags. Either way every use of an action must agree,
    and a SHA pin without its version comment is unreviewable.
    """
    import re

    expected = {"checkout": "v6", "setup-python": "v7", "cache": "v6"}
    seen: dict[str, set[str]] = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            match = re.match(
                r"uses: actions/(checkout|setup-python|cache)@"
                r"(\S+)(?:\s+#\s*(v\d+\.\d+\.\d+))?$",
                stripped,
            )
            if not match:
                continue
            action, ref, comment = match.groups()
            if re.fullmatch(r"[0-9a-f]{40}", ref):
                assert comment, f"{path.name}: SHA pin without version comment"
                version = comment.split(".")[0]
            else:
                version = ref
            seen.setdefault(action, set()).add(version)
    for action, major in expected.items():
        assert seen[action] == {major}, (action, seen[action])



def test_tests_workflow_gates_pull_requests_and_pushes():
    workflow = _load("tests.yml")
    triggers = _triggers(workflow)
    assert "pull_request" in triggers
    assert triggers["push"]["branches"] == ["main"]

    job = workflow["jobs"]["pytest"]
    assert job["permissions"] == {"contents": "read"}
    steps = _steps(workflow, "pytest")
    setup = next(step for step in steps if step.get("uses", "").startswith("actions/setup-python@"))
    assert str(setup["with"]["python-version"]) == "3.11"

    names = _step_names(workflow, "pytest")
    # Chromium before pytest, or browser tests skip silently on cold cache.
    assert names.index("Install Playwright browser") < names.index("Run tests")
    run_tests = steps[names.index("Run tests")]["run"]
    assert "pytest" in run_tests
    assert "for attempt" not in run_tests  # merge gate: no retry masking


def test_dependabot_auto_merge_patch_minor_only_after_checks():
    workflow = _load("auto-merge.yml")
    # pull_request, never pull_request_target: GitHub blocks the latter by
    # default in public repositories since 2026-12-02 (startup_failure,
    # zero jobs). The job-level write permissions elevate the
    # Dependabot-triggered token, so pull_request is sufficient.
    triggers = _triggers(workflow)
    assert "pull_request" in triggers
    assert "pull_request_target" not in triggers
    steps = _steps(workflow, "auto-merge-dependabot")
    by_name = {step["name"]: step for step in steps}

    for name in (
        "Wait for PR checks (pytest, ruff, gitleaks)",
        "Auto-approve Dependabot PR",
        "Enable auto-merge for Dependabot PR",
    ):
        condition = by_name[name]["if"]
        assert "version-update:semver-patch" in condition, name
        assert "version-update:semver-minor" in condition, name
        assert "semver-major" not in condition, name

    # The wait step's required check names must match the actual job names
    # of the PR workflows, or it would wait forever (fail safe, but stuck).
    wait_run = by_name["Wait for PR checks (pytest, ruff, gitleaks)"]["run"]
    for workflow_file, job_id in (("tests.yml", "pytest"), ("lint.yml", "ruff"), ("secret-scan.yml", "gitleaks")):
        job_name = _load(workflow_file)["jobs"][job_id].get("name", job_id)
        assert f'"{job_name}"' in wait_run, workflow_file

    permissions = workflow["jobs"]["auto-merge-dependabot"]["permissions"]
    assert permissions == {"contents": "write", "pull-requests": "write", "checks": "read"}


def test_update_workflow_chromium_before_tests_and_one_retry():
    workflow = _load("update.yml")
    names = _step_names(workflow, "generate-and-publish")
    assert names.index("Install Playwright browser") < names.index("Run tests")
    steps = _steps(workflow, "generate-and-publish")
    run_tests = steps[names.index("Run tests")]["run"]
    assert "for attempt in 1 2" in run_tests
    assert "1 2 3" not in run_tests


def test_update_workflow_playwright_cache_keyed_on_version_not_requirements():
    text = (WORKFLOWS / "update.yml").read_text(encoding="utf-8")
    assert "hashFiles('requirements.txt')" not in text
    assert "steps.playwright-version.outputs.version" in text
    tests_text = (WORKFLOWS / "tests.yml").read_text(encoding="utf-8")
    assert "hashFiles" not in tests_text


def test_update_workflow_validity_gate_before_publish():
    workflow = _load("update.yml")
    names = _step_names(workflow, "generate-and-publish")
    assert names.index("Audit feeds") < names.index("Publish feeds to the raw branch")
    assert names.index("Quarantine invalid feeds") < names.index("Publish feeds to the raw branch")
    assert names.index("Quarantine invalid feeds") < names.index("Generate index")

    steps = {step["name"]: step for step in _steps(workflow, "generate-and-publish")}
    assert "scripts/audit_feeds.py" in steps["Audit feeds"]["run"]
    assert steps["Audit feeds"]["continue-on-error"] is True
    # Quarantine is the hard gate: it must NOT be continue-on-error.
    assert "continue-on-error" not in steps["Quarantine invalid feeds"]
    assert "ci_feed_summary.py quarantine" in steps["Quarantine invalid feeds"]["run"]


def test_update_workflow_feed_health_summary_and_deduped_issue():
    workflow = _load("update.yml")
    job = workflow["jobs"]["generate-and-publish"]
    assert job["permissions"] == {"contents": "write", "issues": "write"}

    steps = {step["name"]: step for step in _steps(workflow, "generate-and-publish")}
    summary = steps["Feed health summary"]
    assert "ci_feed_summary.py summary" in summary["run"]
    assert "GITHUB_STEP_SUMMARY" in summary["run"]
    assert summary["continue-on-error"] is True  # reporting never blocks deploy

    issue = steps["Open or update feed health issue"]
    assert "needs_issue == 'true'" in issue["if"]
    assert "gh issue list" in issue["run"] and "gh issue create" in issue["run"]
    assert "gh issue edit" in issue["run"]
    recovery = steps["Close feed health issue on recovery"]
    assert "needs_issue == 'false'" in recovery["if"]
    assert "gh issue close" in recovery["run"]


def test_update_workflow_player_key_python_replace_with_dedicated_secret():
    text = (WORKFLOWS / "update.yml").read_text(encoding="utf-8")
    assert "sed -i" not in text
    assert "secrets.PLAYER_TMDB_API_KEY" in text
    assert "ci_feed_summary.py inject-player-key" in text


def test_update_workflow_never_cancels_mid_publish():
    workflow = _load("update.yml")
    assert workflow["concurrency"]["group"] == "pages"
    assert workflow["concurrency"]["cancel-in-progress"] is False


def test_auto_merge_no_script_injection_and_head_pinned():
    workflow = _load("auto-merge.yml")
    job = workflow["jobs"]["auto-merge-dependabot"]
    # Fork heads never reach the write-token steps.
    assert "head.repo.full_name == github.repository" in job["if"]
    steps = {step["name"]: step for step in _steps(workflow, "auto-merge-dependabot")}
    note = steps["Note major/unknown update left for a human"]
    # PR-derived value via env, never interpolated into the shell script.
    assert "${{" not in note["run"]
    assert "UPDATE_TYPE" in note["env"]
    # The merge is pinned to the head whose checks were waited on, and the
    # check-run poll asks for the latest run per check explicitly.
    merge = steps["Enable auto-merge for Dependabot PR"]
    assert "--match-head-commit" in merge["run"]
    wait = steps["Wait for PR checks (pytest, ruff, gitleaks)"]
    assert "filter=latest" in wait["run"]


def test_update_fix_stage_failure_does_not_block_publish():
    workflow = _load("update.yml")
    steps = {step["name"]: step for step in _steps(workflow, "generate-and-publish")}
    fix = steps["Post-process feeds (year format, link fixes, poster styling)"]
    # One unrepairable feed exits fix_feeds with 1; quarantine is the
    # per-feed gate, so the stage must not stop the publish.
    assert fix["continue-on-error"] is True
    assert fix["id"] == "fix_feeds"
    summary = steps["Feed health summary"]
    assert "--fix-outcome" in summary["run"]
    for name in ("Open or update feed health issue", "Close feed health issue on recovery"):
        # Default gh list limit is 30: past that the dedupe search could
        # miss the existing issue and open a duplicate every run.
        assert "--limit 100" in steps[name]["run"], name
