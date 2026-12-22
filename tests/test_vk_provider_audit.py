from __future__ import annotations

import subprocess
from pathlib import Path

from scripts import vk_provider_audit


ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "scripts" / "run_deploy_worker.sh"


def _configure(monkeypatch) -> None:
    monkeypatch.setenv("VK_GROUP_TOKEN", "vk-secret-token")
    monkeypatch.setenv("VK_GROUP_ID", "238191212")
    monkeypatch.setenv("VK_SECRET", "callback-secret")
    monkeypatch.setenv("VK_CONFIRMATION_TOKEN", "confirmation-code")
    monkeypatch.setenv("VK_API_VERSION", "5.199")
    monkeypatch.setenv("MESSENGER_PUBLIC_BASE_URL", "https://bot.example.test")


def _success_call(_token: str, _version: str, method: str, params: dict):
    assert _token == "vk-secret-token"
    assert _version == "5.199"
    assert params["group_id"] == 238191212
    if method == "groups.getById":
        return {"response": {"groups": [{"id": 238191212, "name": "Metrotherapy"}]}}, 200
    if method == "groups.getCallbackConfirmationCode":
        return {"response": {"code": "confirmation-code"}}, 200
    if method == "groups.getCallbackServers":
        return {
            "response": {
                "count": 1,
                "items": [
                    {
                        "id": 77,
                        "title": "Metrotherapy",
                        "url": "https://bot.example.test/webhooks/vk",
                        "secret_key": "callback-secret",
                        "status": "ok",
                    }
                ],
            }
        }, 200
    if method == "groups.getCallbackSettings":
        assert params["server_id"] == 77
        return {
            "response": {
                "api_version": "5.199",
                "events": {"message_new": 1, "message_event": 1},
            }
        }, 200
    raise AssertionError(f"unexpected method: {method}")


def test_vk_provider_audit_confirms_callback_server_and_events(monkeypatch) -> None:
    _configure(monkeypatch)
    monkeypatch.setattr(vk_provider_audit, "_api_call", _success_call)

    message, code = vk_provider_audit.run()

    assert code == 0
    assert message == (
        "status=ok stage=callback_settings group=238191212 code=200 error=NONE "
        "api=5.199 webhook=present server=ok secret=match confirmation=match "
        "message_new=1 message_event=1"
    )
    assert "vk-secret-token" not in message
    assert "callback-secret" not in message
    assert "confirmation-code" not in message


def test_vk_provider_audit_fails_when_message_event_is_disabled(monkeypatch) -> None:
    _configure(monkeypatch)

    def fake_call(token: str, version: str, method: str, params: dict):
        payload, code = _success_call(token, version, method, params)
        if method == "groups.getCallbackSettings":
            payload = {
                "response": {
                    "api_version": "5.199",
                    "events": {"message_new": 1, "message_event": 0},
                }
            }
        return payload, code

    monkeypatch.setattr(vk_provider_audit, "_api_call", fake_call)

    message, code = vk_provider_audit.run()

    assert code == 12
    assert "EVENTS_DISABLED" in message
    assert "message_new=1 message_event=0" in message


def test_vk_provider_audit_fails_when_callback_belongs_to_wrong_secret(monkeypatch) -> None:
    _configure(monkeypatch)

    def fake_call(token: str, version: str, method: str, params: dict):
        payload, code = _success_call(token, version, method, params)
        if method == "groups.getCallbackServers":
            payload["response"]["items"][0]["secret_key"] = "wrong-secret"
        return payload, code

    monkeypatch.setattr(vk_provider_audit, "_api_call", fake_call)

    message, code = vk_provider_audit.run()

    assert code == 9
    assert "SECRET_MISMATCH" in message
    assert "wrong-secret" not in message
    assert "callback-secret" not in message


def test_vk_provider_audit_sanitizes_vk_api_errors(monkeypatch) -> None:
    _configure(monkeypatch)

    def fake_call(_token: str, _version: str, _method: str, _params: dict):
        return {
            "error": {
                "error_code": 5,
                "error_msg": "User authorization failed: vk-secret-token",
            }
        }, 5

    monkeypatch.setattr(vk_provider_audit, "_api_call", fake_call)

    message, code = vk_provider_audit.run()

    assert code == 1
    assert "VK_ERROR_5" in message
    assert "vk-secret-token" not in message


def test_vk_deploy_worker_shell_and_audit_markers_are_valid() -> None:
    result = subprocess.run(
        ["bash", "-n", str(WORKER)],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr

    source = WORKER.read_text(encoding="utf-8")
    assert "vk-callback-runtime-v1.applied" in source
    assert "VK_CALLBACK_SNACKBAR_ENABLED" in source
    assert "VK_AUDIO_UPLOAD_RETRIES" in source
    assert "[vk-provider-audit-request]" in source
    assert "[vk-provider-audit-result]" in source
    assert "vk_provider_audit.py" in source


def test_deploy_workers_wait_instead_of_dropping_provider_audits() -> None:
    source = WORKER.read_text(encoding="utf-8")

    assert 'LOCK_WAIT_SECONDS="${DEPLOY_LOCK_WAIT_SECONDS:-900}"' in source
    assert '"$FLOCK_BIN" -w "$LOCK_WAIT_SECONDS" 9' in source
    assert '"$FLOCK_BIN" -n 9' not in source
    assert "deploy lock wait timed out" in source
    assert "deploy skipped: another worker holds flock" not in source


def test_provider_workers_are_bound_to_the_authenticated_push_sha() -> None:
    source = WORKER.read_text(encoding="utf-8")

    assert 'TRIGGER_SHA="${DEPLOY_TRIGGER_SHA:-}"' in source
    assert 'git -C "$APP_DIR" show -s --format=%B "$TRIGGER_SHA"' in source
    assert 'request_message="$TRIGGER_MESSAGE"' in source
    assert "deploy skipped after published provider result trigger=" in source
    assert 'trigger=${TRIGGER_SHA:0:12}' in source
    assert 'LATEST_MESSAGE="$(git -C "$APP_DIR" log -1' not in source


def test_provider_audit_results_publish_without_moving_production_checkout() -> None:
    source = WORKER.read_text(encoding="utf-8")

    assert "publish_result_commit()" in source
    assert "commit-tree" in source
    assert 'git -C "$APP_DIR" push origin "$result_sha:refs/heads/main"' in source
    assert "for attempt in 1 2 3" in source
    remote_tip_check = source.index('log -1 --format=%B origin/main')
    commit_tree = source.index("commit-tree")
    assert remote_tip_check < commit_tree
    assert "audit result already published at remote tip" in source
    assert "audit result push raced with main" in source
    assert "git -C \"$APP_DIR\" merge --ff-only origin/main" not in source
    assert "git -C \"$APP_DIR\" rebase --keep-empty origin/main" not in source
    assert "commit --allow-empty" not in source
    assert 'publish_result_commit "$audit_message"' in source


def test_old_failed_callback_and_stale_confirmation_reported_together_without_secrets(monkeypatch):
    _configure(monkeypatch)
    calls = []

    def fake_call(token, version, method, params):
        calls.append(method)
        payload, code = _success_call(token, version, method, params)
        if method == "groups.getCallbackConfirmationCode":
            payload = {"response": {"code": "provider-new-confirmation"}}
        elif method == "groups.getCallbackServers":
            server = payload["response"]["items"][0]
            server.update(url="https://old.example.test/webhooks/vk", status="failed")
            payload["response"]["items"].append({"id": 88, "url": "", "status": "unconfigured"})
        return payload, code

    monkeypatch.setattr(vk_provider_audit, "_api_call", fake_call)
    message, code = vk_provider_audit.run()
    assert code == 7 and "WEBHOOK_NOT_REGISTERED" in message
    for proof in ("server_id=77", "server=failed", "confirmation=mismatch", "secret=match", "message_new=1", "message_event=1"):
        assert proof in message
    assert calls[-1] == "groups.getCallbackSettings"
    for private in ("old.example.test", "provider-new-confirmation", "callback-secret", "vk-secret-token"):
        assert private not in message


def test_vk_audit_never_selects_one_of_two_matching_servers(monkeypatch):
    _configure(monkeypatch)
    calls = []
    def fake_call(token, version, method, params):
        calls.append(method)
        payload, code = _success_call(token, version, method, params)
        if method == "groups.getCallbackServers":
            payload["response"]["items"].append({**payload["response"]["items"][0], "id":88})
        return payload, code
    monkeypatch.setattr(vk_provider_audit, "_api_call", fake_call)
    message, code = vk_provider_audit.run()
    assert code == 7 and "MULTIPLE_MATCHING_SERVERS" in message
    assert "groups.getCallbackSettings" not in calls


def test_vk_audit_external_error_and_unrecognized_status_are_not_printed(monkeypatch):
    _configure(monkeypatch)
    assert vk_provider_audit._safe_error({"error": "callback-secret"}) == "VK_API_ERROR"
    def fake_call(token, version, method, params):
        payload, code = _success_call(token, version, method, params)
        if method == "groups.getCallbackServers":
            payload["response"]["items"][0]["status"] = "vk-secret-token"
        return payload, code
    monkeypatch.setattr(vk_provider_audit, "_api_call", fake_call)
    message, code = vk_provider_audit.run()
    assert code == 8 and "SERVER_UNKNOWN" in message
    assert "vk-secret-token" not in message
