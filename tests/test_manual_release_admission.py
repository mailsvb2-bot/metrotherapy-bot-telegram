from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("manual_release_gate", ROOT / "scripts/e2e_release_gate.py")
assert SPEC and SPEC.loader
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux operator lock and file contract")
SHA, TIP = "a" * 40, "b" * 40
ID, NOW = "c" * 32, 1800000000


def approval(**changes):
    return {
        "version": 1,
        "approval_id": ID,
        "owner_decision_ref": "Sentinel_owner_test",
        "release_sha": SHA,
        "main_tip": TIP,
        "issued_at": NOW - 10,
        "expires_at": NOW + 600,
        "decision": gate.MANUAL_DECISION,
        **changes,
    }


def fetch_fixture(path):
    if path.endswith("/git/ref/heads/main"):
        return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": TIP}}
    for rid, (workflow, required) in enumerate(gate.QUALITY_JOBS.items(), 200):
        if f"/workflows/{workflow}/" in path:
            return {
                "workflow_runs": [
                    {
                        "id": rid,
                        "head_sha": SHA,
                        "head_branch": "main",
                        "event": "push",
                        "path": f".github/workflows/{workflow}",
                        "head_repository": {"full_name": gate.REPO},
                        "status": "completed",
                        "conclusion": "success",
                        "run_attempt": 1,
                        "created_at": "2026-12-24T11:00:00Z",
                    }
                ]
            }
        if f"/runs/{rid}/" in path:
            return {
                "jobs": [
                    {"name": name, "head_sha": SHA, "run_id": rid, "status": "completed", "conclusion": "success"}
                    for name in required
                ]
            }
    return {"workflow_runs": []}


def test_default_and_automatic_still_require_physical_evidence():
    assert gate.evaluate_quality(SHA, fetch_fixture) == 6
    with pytest.raises(gate.LiveReleaseBlocked, match="no_exact_sha_live_run"):
        gate.evaluate(SHA, fetch_fixture)
    assert gate.automatic_recovery_wait_reason(SHA, SHA, TIP, fetch_fixture).startswith("no_exact_sha_live_run")


@pytest.fixture()
def manual(tmp_path, monkeypatch):
    # Disk operations remain real. Simulate root file owner in the non-root CI
    # fixture only, and the Linux process/lock binding through its own seam.
    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps(approval()), encoding="utf-8")
    pending.chmod(0o600)
    monkeypatch.setattr(gate, "_operator_binding", lambda *_: "boot:42:123")
    monkeypatch.setattr(gate, "_private_directory", lambda _: os.open(tmp_path, os.O_RDONLY))
    monkeypatch.setattr(gate.time, "time", lambda: NOW)
    monkeypatch.setattr(gate, "_git_output", lambda *_: TIP)
    monkeypatch.setattr(gate, "resolve_release_sha", lambda *_: SHA)
    original = os.fstat

    def owned(fd):
        info = original(fd)
        return SimpleNamespace(st_uid=0, st_mode=info.st_mode, st_nlink=info.st_nlink, st_size=info.st_size)

    # Scope the owner simulation to the gate calls, not other test machinery.
    def run(receipt=None, fetch=fetch_fixture):
        with patch.object(gate.os, "fstat", owned):
            return gate.manual_release_admission(
                SHA, TIP, Path("/root/metrotherapy"), 42, receipt_id=receipt, fetch=fetch
            )

    return pending, run


def test_owner_receipt_consumed_once_and_bound_to_same_live_operator(manual, monkeypatch, capsys):
    pending, run = manual
    assert run() == ID
    assert not pending.exists()
    receipt = pending.parent / f"consumed-{ID}.json"
    assert stat.S_IMODE(receipt.stat().st_mode) == 0o600
    assert run(ID) == ID
    captured = capsys.readouterr()
    assert "physical_device_evidence=NOT_PROVEN" in captured.err
    assert "MANDATORY_LIVE_E2E_OK" not in captured.err
    monkeypatch.setattr(gate, "_operator_binding", lambda *_: "other-boot:42:123")
    with pytest.raises(gate.LiveReleaseBlocked, match="receipt_operator_mismatch"):
        run(ID)
    monkeypatch.setattr(gate, "_operator_binding", lambda *_: "boot:42:123")
    pending.write_text(json.dumps(approval()), encoding="utf-8")
    pending.chmod(0o600)
    with pytest.raises(gate.LiveReleaseBlocked, match="already_consumed"):
        run()


@pytest.mark.parametrize(
    "changes",
    [
        {"release_sha": "d" * 40},
        {"main_tip": "d" * 40},
        {"issued_at": NOW + 1},
        {"expires_at": NOW},
        {"expires_at": NOW + 2000},
        {"owner_decision_ref": ""},
        {"decision": "skip"},
        {"issued_at": True},
        {"version": True},
        {"unexpected": "field"},
    ],
)
def test_bad_approval_never_consumed(manual, changes):
    pending, run = manual
    pending.write_text(json.dumps(approval(**changes)), encoding="utf-8")
    with pytest.raises(gate.LiveReleaseBlocked):
        run()
    assert pending.exists()
    assert not list(pending.parent.glob("consumed-*"))


def test_symlink_hardlink_or_open_permission_denied(manual):
    pending, run = manual
    pending.chmod(0o644)
    with pytest.raises(gate.LiveReleaseBlocked, match="file_not_private"):
        run()
    pending.chmod(0o600)
    other = pending.parent / "other.json"
    os.link(pending, other)
    with pytest.raises(gate.LiveReleaseBlocked, match="file_not_private"):
        run()
    pending.unlink()
    pending.symlink_to(other)
    with pytest.raises(gate.LiveReleaseBlocked):
        run()


def test_wrong_owner_and_duplicate_fields_denied(manual):
    pending, run = manual
    pending.write_text('{"version":1,"version":1}', encoding="utf-8")
    with pytest.raises(gate.LiveReleaseBlocked, match="duplicate_key"):
        run()
    # Actual non-root rejection independent of the consume fixture.
    with patch.object(gate.os, "getuid", lambda: 1000):
        with pytest.raises(gate.LiveReleaseBlocked, match="local_root_operator_required"):
            gate_original_binding(Path("/root/metrotherapy"), 42)


gate_original_binding = gate._operator_binding


@pytest.mark.parametrize(
    "defect", ["quality_red", "quality_missing", "quality_newer_red", "main_changed", "local_tip_changed"]
)
def test_quality_or_identity_failure_does_not_consume(manual, defect, monkeypatch):
    pending, run = manual
    if defect == "local_tip_changed":
        monkeypatch.setattr(gate, "_git_output", lambda *_: "d" * 40)

    def fetch(path):
        result = fetch_fixture(path)
        if defect == "main_changed" and path.endswith("/git/ref/heads/main"):
            result["object"]["sha"] = "d" * 40
        if "/runs/200/" in path:
            if defect == "quality_red":
                result["jobs"][0]["conclusion"] = "failure"
            if defect == "quality_missing":
                result["jobs"] = []
        if defect == "quality_newer_red" and "/workflows/ci.yml/" in path:
            result["workflow_runs"].append(
                {**result["workflow_runs"][0], "id": 999, "conclusion": "failure", "created_at": "2026-12-24T12:00:00Z"}
            )
        return result

    with pytest.raises(gate.LiveReleaseBlocked):
        run(fetch=fetch)
    assert pending.exists()


def test_manual_policy_order_and_default_paths_unchanged():
    wrapper = (ROOT / "deploy.sh").read_text()
    inner = (ROOT / "scripts/immutable_deploy.sh").read_text()
    assert wrapper.index("--manual-consume") < wrapper.index("stage=payment_guard")
    assert "require_candidate_admission_before_recovery" in wrapper
    assert inner.index("verify_manual_release_receipt\nfi") < inner.index("migrate_privacy_export_environment\nmkdir")
    assert inner.index(
        'verify_manual_release_receipt\nfi\nif [ "$NEW_SHA" != "$OLD_RUNTIME_SHA" ]; then\n  "$SYSTEM_PYTHON" "$RELEASE_MANAGER" switch'
    ) > inner.index('verify_previous_release_on_expanded_schema "$CURRENT_RELEASE_DIR"')
    assert "mandatory production backup, restore and readiness gate" in inner
    assert inner.index("OWNER_APPROVED_MANUAL_RELEASE_COMPLETED") > inner.index(
        'record_successful_deployed_sha "$NEW_SHA"'
    )


def test_wrong_file_owner_rejected_without_using_root_privileges(tmp_path):
    pending = tmp_path / "pending.json"
    pending.write_text(json.dumps(approval()), encoding="utf-8")
    pending.chmod(0o600)
    directory = os.open(tmp_path, os.O_RDONLY)
    real = os.fstat

    def wrong_owner(fd):
        info = real(fd)
        return SimpleNamespace(st_uid=1000, st_mode=info.st_mode, st_nlink=info.st_nlink, st_size=info.st_size)

    try:
        with patch.object(gate.os, "fstat", wrong_owner):
            with pytest.raises(gate.LiveReleaseBlocked, match="file_not_private"):
                gate._private_json(directory, "pending.json")
    finally:
        os.close(directory)


def test_manual_deployment_proof_remains_not_proven_on_ordinary_restart(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("manual_release_manager", ROOT / "scripts/immutable_release.py")
    assert spec and spec.loader
    manager = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, manager)
    spec.loader.exec_module(manager)
    current = SimpleNamespace(
        sha=SHA,
        path="/candidate",
        python="/candidate/.venv/bin/python",
        lock_file="requirements.txt",
        lock_sha256="lock",
        tree_sha256="tree",
        audio_asset_dir="/audio",
        audio_asset_sha256="audio",
        audio_asset_file_count=7,
    )
    monkeypatch.setattr(manager, "resolve_link", lambda *args, **kw: current if kw.get("required") else None)
    proof = tmp_path / "proof.json"
    args = dict(
        proof_file=proof,
        current_link="/current",
        previous_link="/previous",
        production_gate="PRODUCTION_GATE_OK",
        health_url="http://localhost/health",
        readiness_url="http://localhost/ready",
    )
    manual = manager.write_deployment_proof(**args, release_admission="owner_approved_manual", manual_approval_id=ID)
    assert manual["physical_device_evidence"] == "NOT_PROVEN"
    repeated = manager.write_deployment_proof(**args, release_admission="unchanged")
    assert repeated["release_admission"] == "owner_approved_manual"
    assert repeated["manual_approval_id"] == ID
    assert repeated["physical_device_evidence"] == "NOT_PROVEN"
    with pytest.raises(ValueError):
        manager.write_deployment_proof(**args, release_admission="physical_device_verified", manual_approval_id=ID)
