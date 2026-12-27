"""Protected shared OAuth owner contract; no actual provider calls."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from services import growth_yandex_campaigns as direct
from services import growth_yandex_metrika as metrika
from services import growth_yandex_oauth as oauth


@pytest.fixture
def token_file(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("protected OAuth files use POSIX ownership and descriptor traversal")
    path = tmp_path / "oauth.json"
    monkeypatch.setenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", str(path))
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN", "fallback-must-not-be-used")
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_CLIENT_SECRET_FILE", raising=False)

    def store(**overrides):
        path.write_text(json.dumps({"access_token": "fixture-access", "refresh_token": "fixture-refresh",
                                   "expires_in": 3600, "token_type": "bearer", **overrides}))
        path.chmod(0o600)
        return path

    return store


def _client(path, monkeypatch):
    secret = path.with_name("client-secret")
    secret.write_text("fixture-client-secret\n")
    secret.chmod(0o600)
    monkeypatch.setenv("GROWTH_YANDEX_OAUTH_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("GROWTH_YANDEX_OAUTH_CLIENT_SECRET_FILE", str(secret))
    return secret


def _success(**kwargs):
    return SimpleNamespace(status_code=200, json=lambda: {"access_token": "new-access",
                           "refresh_token": "new-refresh", "expires_in": 3600, "token_type": "bearer", **kwargs})


def test_unknown_expiry_never_inferred_from_mtime_or_expires_in(token_file, monkeypatch):
    path = token_file()
    _client(path, monkeypatch)
    transport = Mock()
    os.utime(path, (1000, 1000))
    credential = oauth.load_yandex_oauth(transport=transport)
    assert credential.read_allowed and not credential.write_lifecycle_ready
    assert credential.expires_at is None and credential.safe_status()["state"] == "READ_ONLY"
    assert credential.safe_status()["reason"] == "expiry_unknown"
    assert "fixture-access" not in repr(credential) + repr(credential.safe_status())
    os.utime(path, None)
    assert oauth.load_yandex_oauth(transport=transport).expires_at is None
    transport.assert_not_called()


@pytest.mark.parametrize("kind", ["wide", "symlink", "hardlink", "duplicate", "malformed"])
def test_protected_file_failure_never_falls_back_to_env(token_file, kind):
    path = token_file()
    if kind == "wide":
        path.chmod(0o644)
    elif kind == "symlink":
        real = path.with_suffix(".original")
        path.rename(real)
        path.symlink_to(real)
    elif kind == "hardlink":
        os.link(path, path.with_suffix(".another"))
    else:
        path.write_text('{"access_token":"a","access_token":"b"}' if kind == "duplicate" else "{!")
    with pytest.raises(oauth.OAuthBlocked):
        oauth.load_yandex_oauth()


def test_expiring_refresh_serialized_and_persisted(token_file, monkeypatch):
    path = token_file(expires_at=(datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat())
    _client(path, monkeypatch)
    transport = Mock(return_value=_success())
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: oauth.load_yandex_oauth(transport=transport), range(2)))
    transport.assert_called_once()
    url, = transport.call_args.args
    payload = transport.call_args.kwargs
    assert url == "https://oauth.yandex.ru/token"
    assert payload["allow_redirects"] is False
    assert payload["data"] == {"grant_type": "refresh_token", "refresh_token": "fixture-refresh",
                               "client_id": "fixture-client", "client_secret": "fixture-client-secret"}
    assert all(c.access_token == "new-access" and c.write_lifecycle_ready for c in results)
    assert path.stat().st_mode & 0o777 == 0o600
    assert not path.with_name(path.name + ".refresh").exists()
    assert "fixture-client-secret" not in path.read_text()
    assert oauth.load_yandex_oauth(refresh_if_expiring=False) == results[0]


@pytest.mark.parametrize("lost", [False, True])
def test_refresh_caller_observing_inflight_marker_waits_for_exact_outcome(token_file, monkeypatch, lost):
    path = token_file(expires_at=(datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat())
    _client(path, monkeypatch)
    dispatched, released, second_lock = Event(), Event(), Event()
    original_lock = oauth._lock

    @contextmanager
    def observe_lock(directory, name):
        if dispatched.is_set():
            second_lock.set()
        with original_lock(directory, name):
            yield

    def request(*args, **kwargs):
        dispatched.set()
        assert released.wait(8)
        if lost:
            raise requests.Timeout("fixture-response-lost")
        return _success()

    monkeypatch.setattr(oauth, "_lock", observe_lock)
    transport = Mock(side_effect=request)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(oauth.load_yandex_oauth, transport=transport)
        try:
            assert dispatched.wait(8) and path.with_name(path.name + ".refresh").exists()
            # Passive inspection is intentionally nonblocking and cannot authorize writes.
            passive = oauth.load_yandex_oauth(refresh_if_expiring=False)
            assert passive.pending_reason == "refresh_outcome_ambiguous" and not passive.write_lifecycle_ready
            second = pool.submit(oauth.load_yandex_oauth, transport=transport)
            assert second_lock.wait(5), "active refresh caller returned a transient marker without joining its lock"
            assert not second.done()
        finally:
            released.set()
        a, b = first.result(timeout=8), second.result(timeout=8)
    transport.assert_called_once()
    assert a == b
    if lost:
        assert a.pending_reason == "refresh_outcome_ambiguous" and not a.write_lifecycle_ready
        assert path.with_name(path.name + ".refresh").exists()
    else:
        assert a.access_token == "new-access" and a.write_lifecycle_ready
        assert not path.with_name(path.name + ".refresh").exists()


def test_refresh_configuration_rechecked_inside_lock(token_file, monkeypatch):
    path = token_file(expires_at=(datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat())
    _client(path, monkeypatch)
    original_lock = oauth._lock

    @contextmanager
    def changed_client(directory, name):
        with original_lock(directory, name):
            monkeypatch.setenv("GROWTH_YANDEX_OAUTH_CLIENT_ID", "invalid.client")
            yield

    monkeypatch.setattr(oauth, "_lock", changed_client)
    transport = Mock()
    credential = oauth.load_yandex_oauth(transport=transport)
    assert credential.pending_reason == "refresh_configuration_invalid"
    assert not credential.write_lifecycle_ready
    assert not path.with_name(path.name + ".refresh").exists()
    transport.assert_not_called()


@pytest.mark.parametrize("failure", ["lost_response", "invalid_grant", "malformed_success", "atomic_commit_failed"])
def test_ambiguous_or_rejected_refresh_never_repeats(token_file, monkeypatch, failure):
    path = token_file(expires_at=(datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat())
    _client(path, monkeypatch)
    transport = Mock(return_value=_success())
    if failure == "lost_response":
        transport.side_effect = requests.Timeout("fixture-private-value")
    elif failure == "invalid_grant":
        transport.return_value = SimpleNamespace(status_code=400, json=lambda: {"error": "invalid_grant"})
    elif failure == "malformed_success":
        transport.return_value = _success(expires_in=0)
    elif failure == "atomic_commit_failed":
        original = oauth._atomic_json

        def fail_commit(directory, name, value):
            if name == path.name:
                raise OSError("fixture-private-value")
            original(directory, name, value)
        monkeypatch.setattr(oauth, "_atomic_json", fail_commit)
    first = oauth.load_yandex_oauth(transport=transport)
    second = oauth.load_yandex_oauth(transport=transport)
    transport.assert_called_once()
    assert first.pending_reason == second.pending_reason
    assert first.pending_reason == ("reauthorization_required" if failure == "invalid_grant" else "refresh_outcome_ambiguous")
    assert first.read_allowed and not first.write_lifecycle_ready
    assert second.access_token == "fixture-access"
    assert "fixture-private-value" not in repr(first.safe_status())


def test_unknown_expiry_refresh_only_explicit_owner_choice(token_file, monkeypatch):
    path = token_file()
    _client(path, monkeypatch)
    transport = Mock(return_value=_success())
    assert not oauth.load_yandex_oauth(transport=transport).write_lifecycle_ready
    transport.assert_not_called()
    assert oauth.load_yandex_oauth(transport=transport, refresh_unknown=True).write_lifecycle_ready
    transport.assert_called_once()


def test_invalid_client_secret_no_egress(token_file, monkeypatch):
    path = token_file(expires_at=(datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat())
    secret = _client(path, monkeypatch)
    secret.chmod(0o644)
    transport = Mock()
    result = oauth.load_yandex_oauth(transport=transport)
    assert result.pending_reason == "refresh_configuration_invalid" and result.read_allowed
    assert not result.write_lifecycle_ready
    transport.assert_not_called()


def test_legacy_token_unknown_read_only_and_valid_metadata_write_ready(monkeypatch):
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", raising=False)
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN", "fixture-static")
    monkeypatch.delenv("GROWTH_YANDEX_TOKEN_EXPIRES_AT", raising=False)
    assert oauth.load_yandex_oauth().read_allowed
    assert not oauth.load_yandex_oauth().write_lifecycle_ready
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN_EXPIRES_AT", (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    assert oauth.load_yandex_oauth().write_lifecycle_ready


def test_real_read_contract_empty_managed_and_shared_metrika(token_file, monkeypatch):
    token_file()
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "fixture-account")
    monkeypatch.delenv("GROWTH_YANDEX_CAMPAIGN_IDS", raising=False)
    monkeypatch.setattr("services.growth_apply_gateway.verified_managed_campaign_ids", lambda _: frozenset())
    calls = []

    def fixture(url, *, json, **kwargs):
        calls.append(url)
        assert not kwargs["allow_redirects"]
        if url.endswith("/clients"):
            assert "Client-Login" not in kwargs["headers"]
            assert json == {"method": "get", "params": {"FieldNames": ["Login", "ClientId"]}}
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Clients": [{"Login": "fixture-account", "ClientId": 2}]}})
        assert url.endswith("/campaigns") and json["method"] == "get"
        return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": [
            {"Id": 17, "Currency": "RUB", "State": "OFF"}, {"Id": 18, "Currency": "RUB", "State": "OFF"}]}})
    monkeypatch.setattr(direct.requests, "post", fixture)
    cabinet = direct.YandexCampaigns.from_env()
    readiness = cabinet.connection_readiness()
    assert readiness["provider_verified"] and not readiness["write_lifecycle_ready"]
    assert cabinet.allowed_ids == frozenset()
    assert set(cabinet._monthly_campaign_inventory(account_scope=True, with_identity=True)) == {17, 18}
    assert cabinet._monthly_campaign_inventory(account_scope=False, with_identity=True) == {}
    with pytest.raises(direct.CampaignBlocked):
        cabinet.require_target(17)
    with pytest.raises(direct.CampaignBlocked):
        cabinet._call("add", {})
    assert len(calls) == 2

    monkeypatch.setenv("GROWTH_METRIKA_ENABLED", "true")
    monkeypatch.setenv("GROWTH_METRIKA_COUNTER_ID", "123")
    monkeypatch.setenv("GROWTH_METRIKA_OAUTH_TOKEN", "wrong-legacy")
    assert metrika.YandexMetrika.from_env().oauth_token == "fixture-access"


def test_direct_weekly_cap_uses_gross_policy_not_a_required_legacy_setting(token_file, monkeypatch):
    from services import growth_budget_reservations as budget

    token_file()
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "fixture-account")
    monkeypatch.delenv("GROWTH_YANDEX_MAX_WEEKLY_MINOR", raising=False)
    monkeypatch.delenv("GROWTH_YANDEX_CAMPAIGN_IDS", raising=False)
    monkeypatch.setattr("services.growth_apply_gateway.verified_managed_campaign_ids", lambda _: frozenset())
    monkeypatch.setattr(budget, "current_budget_policy", lambda: SimpleNamespace(weekly_limit_minor=500000))
    assert direct.YandexCampaigns.from_env().max_weekly_minor == 409836
    monkeypatch.setenv("GROWTH_YANDEX_MAX_WEEKLY_MINOR", "200000")
    assert direct.YandexCampaigns.from_env().max_weekly_minor == 200000
    monkeypatch.setenv("GROWTH_YANDEX_MAX_WEEKLY_MINOR", "900000")
    assert direct.YandexCampaigns.from_env().max_weekly_minor == 409836
    monkeypatch.setattr(budget, "current_budget_policy", lambda: SimpleNamespace(weekly_limit_minor=300000))
    assert direct.YandexCampaigns.from_env().max_weekly_minor == 245901


@pytest.mark.parametrize("kind,reason", [
    ("relative", "oauth_file_path_invalid"), ("directory", "oauth_file_directory_not_private"),
    ("missing", "oauth_file_missing"), ("large", "oauth_file_invalid"),
    ("list", "oauth_file_invalid"), ("invalid_access", "oauth_credential_invalid"),
    ("type", "oauth_token_type_invalid"), ("attempt", "oauth_file_invalid"),
    ("client", "oauth_file_invalid"), ("marker_attempt", "oauth_refresh_marker_invalid"),
    ("marker_reason", "oauth_refresh_marker_invalid"),
])
def test_unsafe_credential_inputs_block_without_provider_egress(token_file, monkeypatch, kind, reason):
    path = token_file()
    transport = Mock()
    if kind == "relative":
        monkeypatch.setenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", "relative/oauth.json")
    elif kind == "directory":
        public = path.parent / "public"
        public.mkdir(mode=0o777)
        public.chmod(0o777)
        path.rename(public / path.name)
        monkeypatch.setenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", str(public / path.name))
    elif kind == "missing":
        path.unlink()
    elif kind == "large":
        path.write_text("x" * (oauth._MAX_FILE + 1))
    elif kind == "list":
        path.write_text("[]")
    elif kind == "invalid_access":
        token_file(access_token="fixture with whitespace")
    elif kind == "type":
        token_file(token_type="basic")
    elif kind == "attempt":
        token_file(refresh_attempt_id="invalid")
    elif kind == "client":
        token_file(client_id="bad client")
    else:
        marker = path.with_name(path.name + ".refresh")
        marker.write_text(json.dumps({"attempt_id": "invalid" if kind == "marker_attempt" else "b" * 32,
                                      "reason": "unknown"}))
        marker.chmod(0o600)
    with pytest.raises(oauth.OAuthBlocked, match=reason):
        oauth.load_yandex_oauth(transport=transport)
    transport.assert_not_called()


def test_expired_unknown_or_foreign_app_credentials_cannot_write(token_file, monkeypatch):
    transport = Mock()
    now = datetime.now(timezone.utc)
    path = token_file(expires_at=(now - timedelta(seconds=1)).isoformat())
    expired = oauth.load_yandex_oauth(transport=transport)
    assert expired.safe_status()["state"] == "TOKEN_EXPIRED" and not expired.read_allowed
    assert not expired.write_lifecycle_ready
    token_file(issued_at="invalidTvalue", expires_at=(now + timedelta(hours=1)).isoformat())
    assert oauth.load_yandex_oauth(transport=transport).expires_at is None
    token_file(expires_at=(now + timedelta(seconds=60)).isoformat(), client_id="different-app")
    _client(path, monkeypatch)
    blocked = oauth.load_yandex_oauth(transport=transport)
    assert blocked.pending_reason == "refresh_configuration_invalid" and not blocked.write_lifecycle_ready
    transport.assert_not_called()
