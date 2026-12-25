from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "e2e_release_gate.py"
DEPLOY = ROOT / "scripts" / "immutable_deploy.sh"
WINDOWS = ROOT / ".github" / "workflows" / "live-messenger-e2e.yml"
MOBILE = ROOT / ".github" / "workflows" / "mobile-device-live-e2e.yml"
BROWSER = ROOT / "tools" / "live-e2e" / "tests" / "messenger-live.spec.mjs"
MOBILE_JOURNEY = ROOT / "scripts" / "mobile_live_journey.py"
SHA = "a" * 40


def _module():
    spec = importlib.util.spec_from_file_location("e2e_gate_contract", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture_fetch(module, *, changed_sha: bool = False, skipped: bool = False,
                   pending: bool = False, absent: bool = False):
    def fetch(path: str):
        workflows = {"live-messenger-e2e.yml": 97, "mobile-device-live-e2e.yml": 98,
                     **{wf: i for i, wf in enumerate(module.QUALITY_WORKFLOWS, 200)}}
        workflow, run_id = next((wf, rid) for wf, rid in workflows.items()
                                if f"workflows/{wf}/" in path or f"/runs/{rid}/" in path)
        if "/actions/workflows/" in path:
            return {"workflow_runs": [{
                "id": run_id, "head_sha": "b" * 40 if changed_sha else SHA,
                "head_branch": "main", "head_repository": {"full_name": module.REPO},
                "path": f".github/workflows/{workflow}", "event": "push",
                "created_at": "2026-11-20T07:00:00Z", "run_attempt": 1,
                "status": "in_progress" if pending else "completed",
                "conclusion": None if pending else "success",
            }]}
        required = module.REQUIRED.get(workflow)
        cases = required.items() if required else ((name, frozenset()) for name in module.QUALITY_JOBS[workflow])
        jobs = [
            {"name": name, "status": "completed", "conclusion": "skipped" if skipped else "success",
             "run_id": run_id, "head_sha": SHA, "runner_id": i + 21, "runner_name": f"test-device-{i}",
             "labels": list(labels),
             "steps": [{"name": step, "status": "completed", "conclusion": "success", "number": j}
                       for j, step in enumerate(module._required_steps(workflow, name) if required else (), start=1)]}
            for i, (name, labels) in enumerate(cases)
        ]
        return {"jobs": jobs[1:] if absent else jobs}
    return fetch


def test_exact_sha_real_browser_and_mobile_jobs_succeed() -> None:
    module = _module()
    evidence = module.evaluate(SHA, fetch=_fixture_fetch(module))
    assert evidence == ["live / Windows 10 x64 / Telegram VK MAX",
                        "required live / Android Phone / Telegram VK MAX"]


def test_mobile_gate_requires_successful_android_platform_tool_resolution() -> None:
    module = _module()
    fixture = _fixture_fetch(module)

    def fetch(path):
        result = fixture(path)
        if "/runs/98/" in path and "jobs" in result:
            for job in result["jobs"]:
                job["steps"] = [step for step in job["steps"]
                                if step["name"] != "Resolve installed Android platform tools"]
        return result

    with pytest.raises(module.LiveReleaseBlocked):
        module.evaluate(SHA, fetch=fetch)


@pytest.mark.parametrize("change", ("changed_sha", "skipped", "pending", "absent"))
def test_gate_fails_closed_without_exact_live_proof(change: str) -> None:
    module = _module()
    with pytest.raises(module.LiveReleaseBlocked):
        module.evaluate(SHA, fetch=_fixture_fetch(module, **{change: True}))


@pytest.mark.parametrize(
    ("target", "field", "value"),
    [
        ("run", "head_branch", "same-commit-not-main"),
        ("run", "head_repository", {"full_name": "elsewhere/same-repo"}),
        ("run", "path", ".github/workflows/another-suite.yml"),
        ("job", "run_id", 99),
        ("job", "head_sha", "b" * 40),
        ("job", "runner_id", 0),
        ("job", "runner_name", ""),
        ("job", "labels", ["self-hosted", "Windows", "X64", "different-runner"]),
        ("job", "labels", ["self-hosted", "Linux", "X64", "metrotherapy-win10-live"]),
    ],
)
def test_green_label_is_not_proof_without_main_and_device_binding(target, field, value) -> None:
    module = _module()
    fixture = _fixture_fetch(module)

    def fetch(path):
        result = fixture(path)
        key = "workflow_runs" if target == "run" else "jobs"
        if key in result:
            result[key][0][field] = value
        return result

    with pytest.raises(module.LiveReleaseBlocked):
        module.evaluate(SHA, fetch=fetch)


@pytest.mark.parametrize("sha", ("", "x" * 40, "0" * 40, "a" * 39))
def test_gate_rejects_invalid_release_identity(sha: str) -> None:
    module = _module()
    with pytest.raises(module.LiveReleaseBlocked, match="invalid_release_sha"):
        module.evaluate(sha, fetch=_fixture_fetch(module))


def test_mandatory_gate_is_before_release_build_and_switch() -> None:
    source = DEPLOY.read_text(encoding="utf-8")
    assert "scripts/e2e_release_gate.py" in source
    gate = source.index('"$SYSTEM_PYTHON" "$SOURCE_DIR/scripts/e2e_release_gate.py"')
    build = source.index('build_release "$NEW_SHA"', gate)
    switch = source.index('"$RELEASE_MANAGER" switch', build)
    assert gate < build < switch
    assert 'if [ "$NEW_SHA" != "$OLD_RUNTIME_SHA" ]; then' in source


def test_real_messenger_workflows_have_no_silent_opt_out() -> None:
    browser = WINDOWS.read_text(encoding="utf-8")
    mobile = MOBILE.read_text(encoding="utf-8")
    for content, marker, disabled in (
        (browser, "METRO_LIVE_EXERCISE_AUDIO: '1'", "LIVE_MESSENGER_E2E_ENABLED"),
        (mobile, "METRO_MOBILE_EXERCISE_AUDIO: '1'", "LIVE_REQUIRED_MOBILE_E2E_ENABLED"),
    ):
        assert "if: github.ref == 'refs/heads/main'" in content
        assert marker in content
        assert disabled not in content
        assert "persist-credentials: false" in content


@pytest.mark.parametrize(
    ("workflow", "group"),
    [(WINDOWS, "live-messenger-candidate-v1"), (MOBILE, "mobile-device-candidate-v1")],
)
def test_device_workflows_keep_waiting_release_runs_without_overlapping_devices(
    workflow: Path, group: str,
) -> None:
    import yaml

    config = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    triggers = config["on"]
    # Per GitHub's push diff filtering, ** includes every changed path but
    # has no match against a tree-identical deployment audit commit.
    assert triggers["push"] == {"branches": ["main"], "paths": ["**"]}
    assert "workflow_dispatch" in triggers
    assert "schedule" not in triggers
    # All triggers share the same group (and authenticated test profiles).
    # GitHub's default single pending slot silently replaces the prior run.
    assert config["concurrency"] == {
        "group": group,
        "queue": "max",
        "cancel-in-progress": "false",
    }


def test_runner_proof_matches_the_device_matrix_configuration() -> None:
    import yaml

    module = _module()
    for path, job_key in ((WINDOWS, "real-client-journeys"), (MOBILE, "required-mobile")):
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"][job_key]
        matrix = data["strategy"]["matrix"]["include"]
        expected = {}
        for case in matrix:
            name = data["name"].replace("${{ matrix.os_caption }}", case.get("os_caption", ""))
            name = name.replace("${{ matrix.display_name }}", case.get("display_name", ""))
            expanded_steps = tuple(
                step["name"].replace("${{ matrix.os_caption }}", case.get("os_caption", ""))
                for step in data["steps"]
                if "if" not in step
            )
            assert module._required_steps(path.name, name) == expanded_steps
            expected[name] = frozenset(
                label.replace("${{ matrix.runner_label }}", case["runner_label"]).casefold()
                for label in data["runs-on"]
            )
        assert module.REQUIRED[path.name] == expected
        assert data["env"]["METRO_LIVE_EXPECTED_SHA"] == "${{ github.sha }}"
        assert len(matrix) == 1
        assert "-candidate-live" in matrix[0]["runner_label"]
        assert "Run exact candidate Telegram VK MAX" in expanded_steps[-1]
    compatibility = yaml.load((ROOT / ".github" / "workflows" / "extended-live-device-e2e.yml").read_text(), Loader=yaml.BaseLoader)
    assert set(compatibility["on"]) == {"workflow_dispatch"}
    assert "push" not in compatibility["on"]
    assert "windows11" in compatibility["on"]["workflow_dispatch"]["inputs"]["target"]["options"]
    assert "ipados-ipad" in compatibility["on"]["workflow_dispatch"]["inputs"]["target"]["options"]


def test_audio_evidence_requires_attachment_not_text_only() -> None:
    browser = BROWSER.read_text(encoding="utf-8")
    mobile = MOBILE_JOURNEY.read_text(encoding="utf-8")
    browser_player = (ROOT / "tools/live-e2e/playback-evidence.mjs").read_text(encoding="utf-8")
    assert "LIVE_AUDIO_ATTACHMENT_NOT_DELIVERED" in browser_player
    assert "LIVE_AUDIO_SELECTOR_MISSING" in browser
    assert "current.length > previous.length" in browser_player
    assert "LIVE_AUDIO_NEW_ATTACHMENT_AMBIGUOUS" in browser_player
    assert "LIVE_AUDIO_PLAYBACK_PROGRESS_NOT_PROVEN" in browser_player
    assert browser.index("await proveAudioPlayback(attachment") < browser.index("await confirmDone(page, platform)")
    assert "LIVE_AUDIO_ATTACHMENT_NOT_DELIVERED" in mobile
    assert "len(current) > len(previous)" in mobile
    assert "LIVE_AUDIO_PLAYBACK_PROGRESS_NOT_PROVEN" in mobile
    assert mobile.index("_prove_audio_playback(driver, messenger, attachment)") < mobile.index('if not _click_labels(driver, ("✅ Прослушал", "Прослушал"))')


@pytest.mark.parametrize(
    ("status", "conclusion", "reason"),
    [
        ("queued", None, "workflow_pending"),
        ("completed", "cancelled", "workflow_cancelled"),
        ("completed", "failure", "workflow_not_green"),
        ("provider-secret-status", "provider-secret-conclusion", "workflow_not_green"),
    ],
)
def test_messenger_gate_distinguishes_queue_from_cancellation_without_echoing_api(
    status, conclusion, reason
) -> None:
    module = _module()
    fixture = _fixture_fetch(module)

    def fetch(path):
        result = fixture(path)
        if "live-messenger-e2e.yml" in path:
            result["workflow_runs"][0].update(status=status, conclusion=conclusion)
        return result

    with pytest.raises(module.LiveReleaseBlocked) as exc:
        module.evaluate(SHA, fetch=fetch)
    assert str(exc.value) == f"{reason}:live-messenger-e2e.yml"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["/usr/bin/git", "-C", str(repo), *args], text=True, timeout=10,
    ).strip()


def _commit(repo: Path, message: str, *, data: str | None = None) -> str:
    if data is not None:
        (repo / "app.txt").write_text(data, encoding="utf-8")
        _git(repo, "add", "app.txt")
    _git(repo, "-c", "user.name=Release Test", "-c", "user.email=release@example.test",
         "commit", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_audit_tail_does_not_change_sha_used_for_exact_device_proof(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-b", "main")
    release = _commit(tmp_path, "VK fixed", data="vk")
    _commit(tmp_path, "[deploy-failure-result] first")
    audit = _commit(tmp_path, "[ops-live-proof-result] second")

    module = _module()
    selected = module.resolve_release_sha(audit, tmp_path)
    assert selected == release
    assert _git(tmp_path, "rev-parse", "HEAD") == audit
    assert _git(tmp_path, "rev-parse", selected + "^{tree}") == _git(
        tmp_path, "rev-parse", audit + "^{tree}",
    )
    fixture = _fixture_fetch(module)

    def fetch(path: str):
        result = fixture(path)
        if "workflow_runs" in result:
            assert f"head_sha={release}" in path
            result["workflow_runs"][0]["head_sha"] = release
        if "jobs" in result:
            for job in result["jobs"]:
                job["head_sha"] = release
        return result

    assert len(module.evaluate(selected, fetch=fetch)) == 2
    with pytest.raises(module.LiveReleaseBlocked, match="no_exact_sha_live_run"):
        module.evaluate(audit, fetch=lambda _path: {"workflow_runs": []})


@pytest.mark.parametrize(
    ("subject", "changed"),
    [("ordinary empty commit", False), ("[deploy-failure-result] changes files", True)],
)
def test_audit_resolution_never_substitutes_another_commit_for_new_source(
    tmp_path: Path, subject: str, changed: bool,
) -> None:
    _git(tmp_path, "init", "-b", "main")
    _commit(tmp_path, "prior release", data="old")
    new = _commit(tmp_path, subject, data="new" if changed else None)
    audit = _commit(tmp_path, "[deploy-success-result] later")
    assert _module().resolve_release_sha(audit, tmp_path) == new


def test_audit_resolution_fails_closed_when_parent_is_not_available(tmp_path: Path) -> None:
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _commit(repo, "fixed", data="vk")
    audit = _commit(repo, "[deploy-failure-result] pending")
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "--quiet", "--depth=1", repo.as_uri(), str(shallow))
    module = _module()
    with pytest.raises(module.LiveReleaseBlocked, match="audit_history_unavailable"):
        module.resolve_release_sha(audit, shallow)


def test_candidate_preparation_uses_checked_identity_without_moving_main(tmp_path: Path) -> None:
    import os
    import shutil
    import sys

    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    release = _commit(repo, "VK fixed", data="vk")
    audit = _commit(repo, "[deploy-failure-result] missing device proof")
    scripts = repo / "scripts"
    scripts.mkdir()
    shutil.copyfile(SCRIPT, scripts / SCRIPT.name)
    shutil.copyfile(ROOT / "scripts" / "immutable_release.py", scripts / "immutable_release.py")
    releases = tmp_path / "releases"
    releases.mkdir()
    env = os.environ | {"METRO_RUNTIME_ROOT": str(tmp_path), "SYSTEM_PYTHON": sys.executable}
    output = subprocess.check_output(
        ["/usr/bin/bash", str(ROOT / "scripts" / "prepare_immutable_candidate.sh"), str(repo)],
        text=True, timeout=10, env=env,
    )
    assert f"IMMUTABLE_CANDIDATE_SLOT_EMPTY sha={release} path={releases / release}" in output
    assert _git(repo, "rev-parse", "HEAD") == audit
    assert not list(releases.iterdir())


@pytest.mark.parametrize("run_id", (97, 98))
@pytest.mark.parametrize("defect", ("missing", "skipped", "duplicate", "out_of_order", "running", "missing_preflight"))
def test_green_job_still_requires_completed_device_journey(run_id: int, defect: str) -> None:
    module = _module()
    fixture = _fixture_fetch(module)

    def fetch(path):
        result = fixture(path)
        if f"/runs/{run_id}/jobs" in path:
            steps = result["jobs"][-1]["steps"]
            if defect == "missing":
                steps.pop()
            elif defect == "skipped":
                steps[-1]["conclusion"] = "skipped"
            elif defect == "duplicate":
                steps.append({**steps[-1], "number": 10})
            elif defect == "out_of_order":
                steps[-1]["number"] = 1
            elif defect == "running":
                steps[-1]["status"] = "in_progress"
            else:
                steps.pop(1)
        return result

    with pytest.raises(module.LiveReleaseBlocked, match="workflow_not_green"):
        module.evaluate(SHA, fetch=fetch)


@pytest.mark.parametrize(
    "mode", ("ready", "wrong_release", "wrong_checkout", "pending_windows", "pending_mobile",
             "skipped_mobile", "main_advanced", "auto_ready", "auto_pending_windows",
             "auto_pending_mobile", "auto_skipped_mobile", "auto_stale", "auto_already_queued",
             "auto_main_advanced", "auto_invalid_status", "auto_missing_live", "auto_bad_event_sha",
             "auto_quality_pending", "auto_quality_red", "auto_quality_missing", "auto_quality_newer_red", "auto_quality_same_second_red"),
)
def test_recovery_retry_uses_the_same_green_material_release_without_new_commit(tmp_path: Path, mode: str) -> None:
    import hashlib
    import hmac
    import json
    import os
    import sys

    import yaml

    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    release = _commit(repo, "VK fixed", data="vk")
    audit = _commit(repo, "[deploy-failure-result] waiting for devices")
    workflow = yaml.load(
        (ROOT / ".github" / "workflows" / "production-deploy-recovery.yml").read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    assert workflow["on"]["workflow_dispatch"]["inputs"]["expected_release_sha"]["required"] == "true"
    job = workflow["jobs"]["recover"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    assert job["steps"][0]["with"]["fetch-depth"] == "0"
    assert job["steps"][0]["with"]["persist-credentials"] == "false"
    select, queue = job["steps"][1:3]
    assert select["id"] == "release" and queue["id"] == "recover"
    assert queue["env"]["TRIGGER_SHA"] == "${{ steps.release.outputs.sha }}"
    assert queue["if"] == "steps.release.outputs.ready == 'true'"
    assert workflow["on"]["workflow_run"]["types"] == ["completed"]
    assert workflow["on"]["workflow_run"]["branches"] == ["main"]
    assert set(workflow["on"]["workflow_run"]["workflows"]) == {"Live Messenger E2E", "Mobile Device Live E2E",
        "CI", "Pre-deploy Release Gate", "Critical Static Surface", "User Scenario Matrix"}
    for guard in ("workflow_run.event == 'push'", "head_branch == 'main'",
                  "head_repository.full_name == github.repository", "conclusion == 'success'"):
        assert guard in job["if"]
    assert job["concurrency"]["cancel-in-progress"] == "false"
    maintenance_guard = workflow["jobs"]["unblock-audit-queue"]["if"]
    for guard in ("github.event_name != 'workflow_run'", "workflow_run.event == 'push'", "head_branch == 'main'",
                  "head_repository.full_name == github.repository", "conclusion == 'success'",
                  "Pre-deploy Release Gate", "User Scenario Matrix"):
        assert guard in maintenance_guard
    auto = mode.startswith("auto_")
    scenario = mode.removeprefix("auto_")

    # Execute the real workflow selection shell and real gate CLI. Replace only
    # the GitHub HTTP transport with exact, independent-run fixtures.
    module = _module()
    fixture = _fixture_fetch(module)
    responses = {}
    for workflow_name, run_id in (("live-messenger-e2e.yml", 97), ("mobile-device-live-e2e.yml", 98)):
        path = f"/repos/{module.REPO}/actions/workflows/{workflow_name}/runs"
        record = fixture(path)
        record["workflow_runs"][0]["head_sha"] = release
        if ((scenario == "pending_mobile" and run_id == 98)
                or (scenario == "pending_windows" and run_id == 97)):
            record["workflow_runs"][0].update(status="queued", conclusion=None)
        if scenario == "missing_live" and run_id == 98:
            record["workflow_runs"] = []
        responses[path] = record
        path = f"/repos/{module.REPO}/actions/runs/{run_id}/jobs"
        record = fixture(path)
        for row in record["jobs"]:
            row["head_sha"] = release
        if scenario == "skipped_mobile" and run_id == 98:
            record["jobs"][-1]["conclusion"] = "skipped"
        responses[path] = record
    for i, workflow_name in enumerate(module.QUALITY_WORKFLOWS, 200):
        path = f"/repos/{module.REPO}/actions/workflows/{workflow_name}/runs"
        record = {"id": i, "head_sha": release, "event": "push", "head_branch": "main",
                  "head_repository": {"full_name": module.REPO},
                  "path": f".github/workflows/{workflow_name}", "created_at": "2026-12-20T12:00:00Z",
                  "run_attempt": 1, "status": "completed", "conclusion": "success"}
        runs = [record]
        if workflow_name == "ci.yml":
            if scenario == "quality_pending":
                record.update(status="queued", conclusion=None)
            elif scenario == "quality_red":
                record["conclusion"] = "failure"
            elif scenario == "quality_missing":
                runs = []
            elif scenario == "quality_newer_red":
                runs.append(dict(record, id=299, run_attempt=2, conclusion="failure"))
            elif scenario == "quality_same_second_red":
                record["run_attempt"] = 3
                runs.append(dict(record, id=299, run_attempt=1, conclusion="failure"))
        responses[path] = {"workflow_runs": runs}
        responses[f"/repos/{module.REPO}/actions/runs/{i}/jobs"] = {
            "jobs": [{"name": name, "run_id": i, "head_sha": release,
                      "status": "completed", "conclusion": "success"} for name in module.QUALITY_JOBS[workflow_name]]
        }
    responses[f"/repos/{module.REPO}/git/ref/heads/main"] = {
        "ref": "refs/heads/main",
        "object": {"type": "commit", "sha": "c" * 40 if scenario == "main_advanced" else audit},
    }

    responses[f"/repos/{module.REPO}/commits/{release}/status"] = {
        "sha": audit if scenario == "invalid_status" else release,
        "statuses": [{"context": "ops/production-deploy-recovery", "state": "success"}]
        if scenario == "already_queued" else [],
    }

    (repo / "scripts").mkdir()
    (repo / "scripts" / "e2e_release_gate.py").write_text(
        "import io, json, os, runpy, urllib.parse, urllib.request\n"
        "def mock(request, timeout):\n"
        "    url = urllib.parse.urlsplit(request.full_url)\n"
        "    assert url.netloc == 'api.github.com'\n"
        "    if '/actions/workflows/' in url.path:\n"
        "        assert urllib.parse.parse_qs(url.query)['head_sha'] == [os.environ['FIXTURE_RELEASE']]\n"
        "    return io.BytesIO(json.dumps(json.loads(os.environ['FIXTURE_RESPONSES'])[url.path]).encode())\n"
        "urllib.request.urlopen = mock\n"
        f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    output = tmp_path / "gh-output"
    env = os.environ | {
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        "GITHUB_EVENT_NAME": "workflow_run" if auto else "workflow_dispatch",
        "COMPLETED_SHA": "untrusted" if scenario == "bad_event_sha" else audit if scenario == "stale" else release,
        "GITHUB_OUTPUT": str(output),
        "MAIN_TIP": "d" * 40 if mode == "wrong_checkout" else audit,
        "EXPECTED_RELEASE_SHA": audit if mode == "wrong_release" else release,
        "FIXTURE_RESPONSES": json.dumps(responses),
        "FIXTURE_RELEASE": release,
    }
    selected = subprocess.run(
        ["/usr/bin/bash", "-c", select["run"]], cwd=repo, env=env,
        text=True, capture_output=True, check=False, timeout=15,
    )
    if auto and scenario in {"pending_windows", "pending_mobile", "stale", "already_queued", "main_advanced", "missing_live", "quality_pending", "quality_missing"}:
        assert selected.returncode == 0
        assert output.read_text(encoding="utf-8") == f"sha={release}\n", "deferred workflow must never set ready"
        reason = {
            "pending_windows": "workflow_pending:live-messenger-e2e.yml",
            "pending_mobile": "workflow_pending:mobile-device-live-e2e.yml",
            "stale": "superseded_or_audit_sha",
            "already_queued": "already_queued",
            "main_advanced": "recovery_main_advanced",
            "missing_live": "no_exact_sha_live_run:mobile-device-live-e2e.yml",
            "quality_pending": "workflow_pending:ci.yml",
            "quality_missing": "no_exact_sha_quality_run:ci.yml",
        }[scenario]
        assert f"MANDATORY_LIVE_E2E_DEFERRED reason={reason}" in selected.stdout
        return
    if scenario != "ready":
        assert selected.returncode != 0
        assert not output.exists() or "ready=true" not in output.read_text(encoding="utf-8")
        if scenario == "pending_mobile":
            assert "workflow_pending:mobile-device-live-e2e.yml" in selected.stderr
        elif scenario == "pending_windows":
            assert "workflow_pending:live-messenger-e2e.yml" in selected.stderr
        elif scenario == "skipped_mobile":
            assert "real_job_not_green:mobile-device-live-e2e.yml" in selected.stderr
        elif scenario == "main_advanced":
            assert "recovery_main_advanced" in selected.stderr
        elif scenario == "invalid_status":
            assert "invalid_recovery_status" in selected.stderr
        elif scenario == "bad_event_sha":
            assert "invalid_release_sha" in selected.stderr
        elif scenario in {"quality_red", "quality_newer_red", "quality_same_second_red"}:
            assert "workflow_not_green:ci.yml" in selected.stderr
        return

    assert selected.returncode == 0, selected.stderr
    assert output.read_text(encoding="utf-8") == f"sha={release}\nready=true\n"
    assert f"MANDATORY_LIVE_E2E_OK sha={release} verified_real_jobs=2" in selected.stdout
    # Execute the actual signed queue step with a local curl recording stub:
    # no external connection or production state change.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "curl.json"
    stub = bin_dir / "curl"
    stub.write_text(
        f"#!/usr/bin/env python\nimport json,sys\n"
        f"with open({str(log)!r}, 'w') as f: json.dump(sys.argv[1:],f)\n"
        "print('deploy queued')\n", encoding="utf-8",
    )
    stub.chmod(0o755)
    post = subprocess.run(
        ["/usr/bin/bash", "-c", queue["run"]], cwd=repo,
        env=env | {"PATH": str(bin_dir) + os.pathsep + env["PATH"],
                   "TRIGGER_SHA": release, "DEPLOY_WEBHOOK_SECRET": "local-test-secret",
                   "DEPLOY_ENDPOINT": "https://example.test/no-network"},
        check=False, capture_output=True, text=True, timeout=15,
    )
    assert post.returncode == 0, post.stderr
    args = json.loads(log.read_text(encoding="utf-8"))
    payload = args[args.index("--data") + 1]
    assert json.loads(payload) == {"ref": "refs/heads/main", "after": release}
    signature = hmac.new(b"local-test-secret", payload.encode(), hashlib.sha256).hexdigest()
    assert f"X-Hub-Signature-256: sha256={signature}" in args
    assert _git(repo, "rev-parse", "HEAD") == audit


def test_main_material_ci_runs_cannot_be_cancelled_by_an_unrelated_audit_sha():
    import yaml
    suffix = "-${{ github.event_name == 'push' && github.ref == 'refs/heads/main' && github.sha || 'branch' }}"
    for name in ("ci.yml", "critical-static.yml", "release-gate.yml", "user-scenario-matrix.yml"):
        workflow = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
        # Preserve PR coalescing; on main each exact push gets independent
        # validation even if a subsequent audit commit has identical files.
        assert workflow["concurrency"]["group"].endswith(suffix), name
        assert workflow["concurrency"]["cancel-in-progress"] is True, name


@pytest.mark.parametrize("reason", ("wrong_sha", "wrong_run", "skipped", "missing", "duplicate"))
def test_all_software_jobs_are_mandatory_even_after_both_exact_candidate_devices(reason) -> None:
    module = _module()
    fixture = _fixture_fetch(module)

    def fetch(path):
        result = fixture(path)
        if "/runs/200/jobs" in path:
            jobs = result["jobs"]
            if reason == "wrong_sha":
                jobs[0]["head_sha"] = "b" * 40
            elif reason == "wrong_run":
                jobs[0]["run_id"] = 777
            elif reason == "skipped":
                jobs[0]["conclusion"] = "skipped"
            elif reason == "missing":
                jobs.pop()
            else:
                jobs.append(dict(jobs[0]))
        return result

    with pytest.raises(module.LiveReleaseBlocked, match="quality_job_not_green:ci.yml"):
        module.evaluate(SHA, fetch=fetch)


@pytest.mark.parametrize("old_label", ("metrotherapy-win10-live", "metrotherapy-win11-live"))
def test_an_old_unbound_or_extended_browser_run_is_not_candidate_evidence(old_label) -> None:
    module = _module()
    fixture = _fixture_fetch(module)

    def fetch(path):
        result = fixture(path)
        if "/runs/97/jobs" in path:
            result["jobs"][0]["labels"] = ["self-hosted", "Windows", "X64", old_label]
        return result

    with pytest.raises(module.LiveReleaseBlocked):
        module.evaluate(SHA, fetch=fetch)
