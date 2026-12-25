from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from handlers.admin_inline_common import AdminCtx
from handlers.admin_reports import growth_autopilot as ui
from services import growth_provider_readiness as readiness
from services import growth_yandex_campaigns as direct
from services import growth_yandex_metrika as metrika


@pytest.fixture
def provider(monkeypatch, tmp_path):
    import json
    from services import growth_yandex_oauth as oauth
    path = tmp_path / "readonly-oauth.json"
    path.write_text(json.dumps({"access_token": "fixture-secret", "refresh_token": "fixture-refresh",
                                "token_type": "bearer", "scope": "direct:api metrika:read",
                                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=90)).isoformat()}))
    path.chmod(0o600)
    monkeypatch.setenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", str(path))
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "fixture-account")
    monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "17")
    monkeypatch.setenv("GROWTH_METRIKA_ENABLED", "true")
    monkeypatch.setenv("GROWTH_METRIKA_COUNTER_ID", "45")
    monkeypatch.setattr("services.growth_apply_gateway.verified_managed_campaign_ids", lambda _: frozenset())
    monkeypatch.setattr(readiness, "_require_provider_report", lambda uid: uid == 1)
    credential = path.read_bytes()
    calls = []

    def fixture(url, *, json, **kwargs):
        assert json["method"] == "get" and not kwargs["allow_redirects"]
        calls.append(url)
        if url.endswith("/clients"):
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Clients": [
                {"Login": "fixture-account", "ClientId": 2}]}})
        assert url.endswith("/campaigns")
        return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": [
            {"Id": 17, "Name": "secret-campaign", "State": "OFF", "Currency": "RUB",
             "Type": "UNIFIED_CAMPAIGN", "Status": "ACCEPTED", "StatusPayment": "ALLOWED"}]}})

    def mfixture(url, **kwargs):
        calls.append(url)
        assert not kwargs["allow_redirects"]
        return SimpleNamespace(status_code=200, json=lambda: (
            {"goals": []} if url.endswith("/goals") else {"counter": {"id": 45, "status": "Active", "permission": "own"}}))

    monkeypatch.setattr(direct.requests, "post", fixture)
    monkeypatch.setattr(metrika.requests, "get", mfixture)
    assert oauth.load_yandex_oauth(refresh_if_expiring=False).access_token == "fixture-secret"
    yield calls, path, credential
    assert path.read_bytes() == credential


def test_readiness_only_explicit_owner_probe_no_refresh(provider):
    calls, _, _ = provider
    snapshot = readiness.build_provider_readiness_snapshot(1)
    assert calls == [] and snapshot["direct"]["campaigns_total"] is None
    assert not snapshot["writes_authorized"]
    with pytest.raises(PermissionError):
        readiness.build_provider_readiness_snapshot(2, "yandex_direct")
    assert calls == []
    result = readiness.build_provider_readiness_snapshot(1, "yandex_direct")
    assert len(calls) == 2 and result["direct"]["provider_verified"]
    assert result["direct"]["campaigns_total"] == 1 and result["direct"]["managed_total"] == 1
    mt = readiness.build_provider_readiness_snapshot(1, "yandex_metrika")
    assert len(calls) == 4 and mt["metrika"]["goals"] == {"verified": 0, "missing": 6, "conflict": 0}
    assert mt["metrika"]["owner_permission_verified"]
    rendered = readiness.format_provider_readiness(result) + readiness.format_provider_readiness(mt)
    for value in ("fixture-secret", "fixture-account", "fixture-refresh", "secret-campaign"):
        assert value not in rendered


def test_foreign_account_cannot_read_inventory(provider, monkeypatch):
    calls, _, _ = provider

    def foreign(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(status_code=200, json=lambda: {"result": {"Clients": [
            {"Login": "foreign", "ClientId": 2}]}})

    monkeypatch.setattr(direct.requests, "post", foreign)
    snapshot = readiness.build_provider_readiness_snapshot(1, "yandex_direct")
    assert snapshot["direct"]["state"] == "ACCOUNT_UNVERIFIED"
    assert snapshot["direct"]["campaigns_total"] is None and len(calls) == 1


def test_role_drift_stops_metrika_before_second_request(provider, monkeypatch):
    calls, _, _ = provider
    active = True

    def owner(uid):
        return active and uid == 1

    def counter(url, **kwargs):
        nonlocal active
        calls.append(url)
        active = False
        return SimpleNamespace(status_code=200, json=lambda: {"counter": {"id": 45, "status": "Active", "permission": "own"}})

    monkeypatch.setattr(readiness, "_require_provider_report", owner)
    monkeypatch.setattr(metrika.requests, "get", counter)
    with pytest.raises(PermissionError):
        readiness.build_provider_readiness_snapshot(1, "yandex_metrika")
    assert len(calls) == 1


def test_missing_direct_scope_blocks_write(monkeypatch):
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", raising=False)
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN", "fixture")
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN_EXPIRES_AT", "2099-01-01T00:00:00+00:00")
    monkeypatch.delenv("GROWTH_YANDEX_TOKEN_SCOPE", raising=False)
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "fixture-account")
    monkeypatch.setattr("services.growth_apply_gateway.verified_managed_campaign_ids", lambda _: frozenset())
    post = Mock()
    monkeypatch.setattr(direct.requests, "post", post)
    adapter = direct.YandexCampaigns.from_env(refresh_if_expiring=False)
    with pytest.raises(direct.CampaignBlocked):
        adapter._call("suspend", {"SelectionCriteria": {"Ids": [17]}})
    post.assert_not_called()


@pytest.mark.asyncio
async def test_private_ui_owner_only_actual_readiness(provider, monkeypatch):
    calls, _, _ = provider
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(ui, "safe_answer_callback", answer)

    def cb(data, private):
        return SimpleNamespace(data=data, message=SimpleNamespace(chat=SimpleNamespace(type="private" if private else "group")))

    ctx = AdminCtx(uid=1, roles={"admin"}, staff_kb=None, is_superadmin=True, allowed_perms=set())
    prefix = "admin:growth:autopilot:connect:"
    assert await ui.run(cb(prefix + "setup", True), None, ctx, None)
    assert calls == []
    assert "Подключения" in edit.await_args.args[1]
    assert all(len(b.callback_data.encode()) <= 64 for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row)
    await ui.run(cb(prefix + "direct", False), None, ctx, None)
    assert calls == [] and answer.await_count == 1
    assert await ui.run(cb(prefix + "direct", True), None, ctx, None)
    assert len(calls) == 2
