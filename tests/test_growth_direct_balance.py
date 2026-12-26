from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from services import growth_yandex_balance as balance
from services.growth_funding_account import read_funding_account
from services.growth_budget_reservations import current_budget_policy
from services.db import db


def _response(body: bytes, status: int = 200):
    return SimpleNamespace(status_code=status, iter_content=lambda **_: [body[:15], body[15:]], close=Mock())


@pytest.fixture
def configured(monkeypatch, tmp_path):
    path = tmp_path / "read-balance-oauth.json"
    path.write_text(json.dumps({"access_token": "fixture-oauth-secret", "refresh_token": "fixture-refresh",
        "token_type": "bearer", "scope": "direct:api", "expires_at": (datetime.now(timezone.utc)+timedelta(seconds=90)).isoformat()}))
    path.chmod(0o600)
    monkeypatch.setenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", str(path))
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "fixture-account")
    monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "17")
    monkeypatch.setattr("services.growth_apply_gateway.verified_managed_campaign_ids",lambda _:frozenset())
    monkeypatch.setattr("services.growth_autopilot._require_provider_report",lambda uid:uid==1)
    post=Mock(return_value=_response(b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":901.70,"Currency":"RUB","Email":"private@example.invalid","SmsPhone":"private"}]}}'))
    monkeypatch.setattr(balance.requests,"post",post)
    return path,post


def test_direct_exact_observation_and_historical_read(configured, monkeypatch):
    path, post=configured
    original=path.read_bytes()
    budget=current_budget_policy()
    assert balance.read_direct_balance_snapshot(1)["state"]=="NOT_OBSERVED"
    with pytest.raises(PermissionError):balance.probe_direct_balance(2)
    post.assert_not_called()
    actual=balance.probe_direct_balance(1)
    assert actual["state"]=="OBSERVED" and actual["amount_minor"]==90170 and actual["currency"]=="RUB"
    assert not actual["financial_write_authorized"] and not actual["credited_request_proven"]
    assert post.call_count==1
    args=post.call_args
    assert args.args==("https://api.direct.yandex.ru/live/v4/json/",)
    assert args.kwargs["json"]=={"method":"AccountManagement","param":{"Action":"Get","SelectionCriteria":{"Logins":["fixture-account"]}},"token":"fixture-oauth-secret","locale":"ru"}
    assert args.kwargs["allow_redirects"] is False and args.kwargs["stream"] is True
    post.return_value.close.assert_called_once()
    historical=balance.read_direct_balance_snapshot(1)
    assert historical=={**actual,"state":"HISTORICAL_OBSERVATION"}
    post.assert_called_once()
    with db() as conn:
        row=dict(conn.execute("SELECT * FROM growth_direct_balance_observation").fetchone())
        assert row["provider_account_id"]==42 and row["amount_minor"]==90170
        assert all(v not in str(row) and v not in str(actual) for v in ("fixture-account","fixture-oauth-secret","fixture-refresh","private@example.invalid"))
    assert path.read_bytes()==original and current_budget_policy()==budget
    assert not read_funding_account("yandex_direct","fixture-account").verified
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","other-account")
    assert balance.read_direct_balance_snapshot(1)["state"]=="NOT_OBSERVED"


@pytest.mark.parametrize("body,status",[
    (b'{"error_code":53}',200),
    (b'{"data":{"Accounts":[]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"foreign","Amount":1,"Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":1,"Currency":"RUB"},{"AccountID":43,"Login":"fixture-account","Amount":2,"Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":true,"Login":"fixture-account","Amount":1,"Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":1.001,"Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":1.0,"Currency":"XYZ"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":"1.001","Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":" 1.00","Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":"1e2","Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":"01.00","Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":"9999999999999999999.99","Currency":"RUB"}]}}',200),
    (b'{"data":{"ActionsResult":null,"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":"1.00","Currency":"RUB"}]}}',200),
    (b'{"data":{"ActionsResult":{},"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":"1.00","Currency":"RUB"}]}}',200),
    (b'{"data":{"ActionsResult":[{"Errors":[]}],"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":"1.00","Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":NaN,"Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":0,"Amount":1,"Currency":"RUB"}]}}',200),
    (b'{"data":{"ActionsResult":[{"Errors":[{"Code":1}]}],"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":1,"Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":1e1000,"Currency":"RUB"}]}}',200),
    (b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":1,"Currency":"RUB"}]}}',302),
    (b'{"error":"' + b'x'*65536 + b'"}',200),
])
def test_direct_unconfirmed_never_persists_balance(configured, body, status):
    _,post=configured
    post.return_value=_response(body,status)
    assert balance.probe_direct_balance(1)["state"]=="PROVIDER_UNAVAILABLE"
    assert balance.read_direct_balance_snapshot(1)["state"]=="NOT_OBSERVED"
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM growth_direct_balance_observation").fetchone()[0]==0


def test_live4_wire_decimal_string_and_empty_actions_result(configured):
    _,post=configured
    post.return_value=_response(b'{"data":{"ActionsResult":[],"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":"901.70","Currency":"RUB","AmountAvailableForTransfer":"0.00"}]}}')
    actual=balance.probe_direct_balance(1)
    assert actual["state"]=="OBSERVED" and actual["amount_minor"]==90170 and actual["currency"]=="RUB"
    assert actual["financial_write_authorized"] is False and actual["credited_request_proven"] is False
    assert balance.read_direct_balance_snapshot(1)["amount_minor"]==90170
    post.assert_called_once()


def test_role_and_credential_drift_during_response(configured, monkeypatch):
    path,post=configured
    normal=post.return_value
    active=True
    monkeypatch.setattr("services.growth_autopilot._require_provider_report",lambda uid:active and uid==1)
    def revoke(*args,**kwargs):
        nonlocal active
        active=False
        return normal
    post.side_effect=revoke
    with pytest.raises(PermissionError):
        balance.probe_direct_balance(1)
    active=True
    def rotate(*args,**kwargs):
        payload=json.loads(path.read_text())
        payload["access_token"]="changed-token"
        path.write_text(json.dumps(payload))
        return normal
    post.side_effect=rotate
    with pytest.raises(PermissionError):
        balance.probe_direct_balance(1)
    assert balance.read_direct_balance_snapshot(1)["state"]=="NOT_OBSERVED"


def test_exact_negative_zero_other_currency_and_account_drift(configured):
    _,post=configured
    post.return_value=_response(b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":-1.10,"Currency":"CHF"}]}}')
    result=balance.probe_direct_balance(1)
    assert result["amount_minor"]==-110 and result["currency"]=="CHF"
    post.return_value=_response(b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":0,"Currency":"CHF"}]}}')
    assert balance.probe_direct_balance(1)["amount_minor"]==0
    post.return_value=_response(b'{"data":{"Accounts":[{"AccountID":99,"Login":"fixture-account","Amount":9,"Currency":"CHF"}]}}')
    assert balance.probe_direct_balance(1)["state"]=="ACCOUNT_ID_CHANGED"
    assert balance.read_direct_balance_snapshot(1)["amount_minor"] is None
    post.return_value=_response(b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":1,"Currency":"CHF"}]}}')
    assert balance.probe_direct_balance(1)["state"]=="ACCOUNT_ID_CHANGED"


@pytest.mark.asyncio
async def test_funding_ui_explicit_probe_and_historical_read_no_implicit_payment(configured, monkeypatch):
    from unittest.mock import AsyncMock
    from handlers.admin_inline_common import AdminCtx
    from handlers.admin_reports import growth_autopilot as ui

    _, post = configured
    monkeypatch.setattr("services.admin.is_platform_admin", lambda uid: uid == 1)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator", lambda uid, action: None)
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(ui, "safe_answer_callback", answer)
    ctx = AdminCtx(uid=1, roles={"admin"}, staff_kb=None, is_superadmin=True, allowed_perms=set())

    def cb(data, private=True):
        return SimpleNamespace(data=data, message=SimpleNamespace(chat=SimpleNamespace(type="private" if private else "group")))

    prefix = "admin:growth:autopilot:funding"
    assert await ui.run(cb(prefix), None, ctx, None)
    post.assert_not_called()
    assert "баланс неизвестен" in edit.await_args.args[1]
    await ui.run(cb(prefix+":direct", False), None, ctx, None)
    post.assert_not_called()
    assert await ui.run(cb(prefix+":direct"), None, ctx, None)
    assert post.call_count == 1 and "901.70 RUB" in edit.await_args.args[1]
    assert "Проверенный баланс" in edit.await_args.args[1]
    assert await ui.run(cb(prefix), None, ctx, None)
    assert "Последний подтверждённый снимок" in edit.await_args.args[1]
    assert post.call_count == 1


def test_direct_no_configuration_or_transport_failure_does_not_store_observation(configured, monkeypatch):
    path, post=configured
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE")
    monkeypatch.delenv("GROWTH_YANDEX_TOKEN",raising=False)
    assert balance.probe_direct_balance(1)["state"]=="CONFIGURATION_INVALID"
    assert balance.read_direct_balance_snapshot(1)["state"]=="CONFIGURATION_INVALID"
    post.assert_not_called()
    monkeypatch.setenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE",str(path))
    post.side_effect=balance.requests.Timeout("private")
    assert balance.probe_direct_balance(1)["state"]=="PROVIDER_UNAVAILABLE"
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM growth_direct_balance_observation").fetchone()[0]==0


def test_same_timestamp_observation_cannot_replace_value(configured, monkeypatch):
    _,post=configured
    clock=datetime.now(timezone.utc)
    monkeypatch.setattr(balance,"_now",lambda:clock)
    first=balance.probe_direct_balance(1)
    post.return_value=_response(b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":999.99,"Currency":"RUB"}]}}')
    old=balance.probe_direct_balance(1)
    assert old=={**first,"state":"HISTORICAL_OBSERVATION"}
    assert balance.read_direct_balance_snapshot(1)==old
    assert current_budget_policy().weekly_limit_minor==500000


def test_provider_reauthorization_rejects_removed_configuration(configured, monkeypatch):
    _,post=configured
    original=post.return_value
    def remove(*_,**__):
        monkeypatch.delenv("GROWTH_YANDEX_CLIENT_LOGIN")
        return original
    post.side_effect=remove
    with pytest.raises(PermissionError,match="Конфигурация изменилась"):
        balance.probe_direct_balance(1)
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM growth_direct_balance_observation").fetchone()[0]==0


def test_balance_ui_shows_negative_historical_conflict_and_keeps_financial_permission_false(configured, monkeypatch):
    from services import admin_growth_funding_ui as ui
    monkeypatch.setattr("services.admin.is_platform_admin", lambda uid: uid==1)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator",lambda uid,action:None)
    _,post=configured
    post.return_value=_response(b'{"data":{"Accounts":[{"AccountID":42,"Login":"fixture-account","Amount":-1.10,"Currency":"CHF"}]}}')
    fresh=ui.read_funding_view(1,probe_direct=True)
    assert "-1.10 CHF" in ui.format_funding_view(fresh)
    assert "Автопополнение выключено" in ui.format_funding_view(fresh)
    assert "Последний подтверждённый снимок" in ui.format_funding_view(ui.read_funding_view(1))
    post.return_value=_response(b'{"data":{"Accounts":[{"AccountID":99,"Login":"fixture-account","Amount":99,"Currency":"CHF"}]}}')
    conflict=ui.read_funding_view(1,probe_direct=True)
    assert "Идентификатор кабинета изменился" in ui.format_funding_view(conflict)
    assert "99.00" not in ui.format_funding_view(conflict)
    assert not conflict["autotopup_enabled"] and not conflict["providers"][0]["verified"]
    # The UI does not disclose credentials or automatically convert a denied
    # balance query into a provider call.
    monkeypatch.setattr("services.growth_autopilot._require_provider_report",lambda uid:False)
    with pytest.raises(PermissionError):
        ui.read_funding_view(1,probe_direct=True)
    passive=ui.read_funding_view(1)
    assert "баланс неизвестен" in ui.format_funding_view(passive)
