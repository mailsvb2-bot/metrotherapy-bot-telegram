from __future__ import annotations

import copy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, User

from config.settings import settings
from handlers import admin_shared_growth_budget as handler
from handlers.admin_reports import growth_autopilot
from services import admin_growth_budget_ui as budget
from services import growth_budget_reservations as owner
from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
from services.roles import ROLE_ADMIN, grant_role
from services.messenger.admin_growth_budget import handle_native_budget_command
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry

ACTOR = 780921


@pytest.fixture
def budget_owner(monkeypatch):
    state = {"available": True, "policy": {"version":1,"weekly_limit_minor":500000,"monthly_limit_minor":None,
                                          "currency":"RUB","timezone":"Europe/Moscow","emergency_stop":False},
             "confirmed_expenses_minor":50000,"active_commitments_minor":150000,"pending_reservations_minor":10000,
             "available_minor":290000,"needs_reduction":False,"history":[],"observation_at":"2026-12-25T10:00:00Z",
             "week_start":"2026-12-21"}
    calls = []

    def read():
        return copy.deepcopy(state)

    def change(*, expected_version, actor_id, weekly_limit_minor, emergency_stop):
        if expected_version != state["policy"]["version"]:
            raise owner.BudgetAdmissionBlocked("stale")
        calls.append((actor_id, weekly_limit_minor, emergency_stop))
        p = state["policy"]
        p["version"] += 1
        if weekly_limit_minor is not None:
            p["weekly_limit_minor"] = weekly_limit_minor
        if emergency_stop is not None:
            p["emergency_stop"] = emergency_stop
        state["needs_reduction"] = p["weekly_limit_minor"] < 210000
        state["available_minor"] = 0 if state["needs_reduction"] or p["emergency_stop"] else p["weekly_limit_minor"] - 210000
        return read()

    monkeypatch.setattr(owner,"read_budget_admin_snapshot",read,raising=False)
    monkeypatch.setattr(owner,"change_budget_policy",change,raising=False)
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token-budget-confirmation")
    grant_role(ACTOR, ROLE_ADMIN)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, True)
    set_perm(ACTOR, "admin:growth:autopilot", True)
    return state,calls


def test_preview_drift_replay_and_revoked_permission(budget_owner):
    state,calls = budget_owner
    text, token = budget.make_preview(ACTOR,"telegram",action="set",amount=100000)
    assert "5 000 ₽ → 1 000 ₽" in text and "Новые расходы будут заблокированы" in text
    assert not calls
    with pytest.raises(budget.BudgetAdminError):
        budget.confirm(ACTOR,"vk",token)
    with pytest.raises(budget.BudgetAdminError):
        budget.confirm(ACTOR+1,"telegram",token)
    state["pending_reservations_minor"] += 1
    with pytest.raises(budget.BudgetAdminError, match="изменились"):
        budget.confirm(ACTOR,"telegram",token)
    state["pending_reservations_minor"] -= 1
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, False)
    with pytest.raises(PermissionError):
        budget.confirm(ACTOR,"telegram",token)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, True)
    assert not calls
    result = budget.confirm(ACTOR,"telegram",token)
    assert result["policy"]["weekly_limit_minor"] == 100000 and result["needs_reduction"]
    with pytest.raises(budget.BudgetAdminError):
        budget.confirm(ACTOR,"telegram",token)
    assert len(calls) == 1
    _, stop = budget.make_preview(ACTOR,"telegram",action="stop")
    assert budget.confirm(ACTOR,"telegram",stop)["policy"]["emergency_stop"] is True
    assert calls[-1] == (ACTOR,None,True)
    with pytest.raises(budget.BudgetAdminError):
        budget.parse_amount("0")


def _message(actor=ACTOR, text="admin"):
    return Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=actor,type="private"),
                   from_user=User(id=actor,is_bot=False,first_name="staff"),text=text)


def _cb(data):
    msg = _message()
    return CallbackQuery(id="cb",from_user=msg.from_user,chat_instance="local",data=data,message=msg)


@pytest.mark.asyncio
async def test_real_telegram_menu_callbacks_and_text_confirmation(monkeypatch,budget_owner):
    state,calls = budget_owner
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(Message,"edit_text",edit)
    monkeypatch.setattr(Message,"answer",answer)
    monkeypatch.setattr(handler,"safe_answer_callback",AsyncMock())
    ctx = SimpleNamespace(uid=ACTOR, is_superadmin=False, allowed_perms={"admin:growth:autopilot",GROWTH_AD_BUDGET_PERMISSION})
    fsm = FSMContext(MemoryStorage(),StorageKey(bot_id=1,chat_id=ACTOR,user_id=ACTOR))
    assert handler.menu_button().callback_data in [b.callback_data for row in growth_autopilot._kb("week").inline_keyboard for b in row]
    await growth_autopilot.run(_cb(handler.PREFIX+":menu"),fsm,ctx,None)
    assert "5 000 ₽" in edit.await_args.args[0]
    assert all(len(b.callback_data.encode()) <= 64 for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row)
    answer.return_value = SimpleNamespace(message_id=88)
    await growth_autopilot.run(_cb(handler.PREFIX+":edit"),fsm,ctx,None)
    msg = _message(text="4000,50").model_copy(update={"reply_to_message":_message().model_copy(update={"message_id":88})})
    await handler.handle_text(msg,fsm)
    assert "4 000,50 ₽" in answer.await_args.args[0]
    assert not calls
    markup = answer.await_args.kwargs["reply_markup"]
    confirm = next(b.callback_data for row in markup.inline_keyboard for b in row if "confirm:" in b.callback_data)
    await growth_autopilot.run(_cb(confirm),fsm,ctx,None)
    assert calls == [(ACTOR,400050,None)] and "повторное чтение подтверждено" in edit.await_args.args[0]
    await growth_autopilot.run(_cb(confirm),fsm,ctx,None)
    assert len(calls)==1
    assert state["policy"]["version"]==2


def _native(platform, external, text, *, group=False):
    if platform == "vk":
        payload={"object":{"message":{"from_id":external,"peer_id":external if not group else 2000001000,"text":text}}}
    else:
        payload={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"chat" if group else "dialog"},"body":{"text":text}}}
    return handle_native_budget_command(platform=platform,payload=payload,
                                        extracted={"external_user_id":str(external)},text=text)


@pytest.mark.parametrize("platform",["vk","max"])
def test_native_private_verified_staff_same_policy(platform,budget_owner):
    state,calls=budget_owner
    external=ACTOR+100
    register_user_entry(ACTOR,platform="telegram",external_user_id=str(ACTOR))
    # Numeric native actor equality is not trusted; even an ordinary first
    # seen account with the same external ID cannot access admin finance.
    register_user_entry(external,platform=platform,external_user_id=str(external))
    assert _native(platform,external,"/adbudget") is None
    # Existing foreign native accounts must never be silently merged.
    external += 1
    token=issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
    entry=register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+token)
    assert entry.user_id == ACTOR
    assert _native(platform,external,"/adbudget",group=True) is None
    actor,replies=_native(platform,external,"/adbudget")
    assert actor==ACTOR and "5 000 ₽" in replies[0].text
    _,preview=_native(platform,external,"/adbudget set 3500")
    command=preview[0].text.split("\n")[-1]
    assert command.startswith("/adbudget confirm ") and not calls
    _,result=_native(platform,external,command)
    assert "повторное чтение подтверждено" in result[0].text
    assert state["policy"]["weekly_limit_minor"]==350000
    assert budget.read_snapshot(ACTOR)["policy"]["version"]==2
    assert len(calls)==1
    _,replay=_native(platform,external,command)
    assert "изменились" in replay[0].text and len(calls)==1


def test_real_repository_admin_policy_readback_and_lowering(monkeypatch):
    # This test is intentionally against the existing canonical budget owner,
    # after its schema migration is integrated; no paid or external calls.
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token-budget-confirmation")
    grant_role(ACTOR, ROLE_ADMIN)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, True)
    set_perm(ACTOR, "admin:growth:autopilot", True)
    original = budget.read_snapshot(ACTOR)
    assert original["policy"]["weekly_limit_minor"] == 500000
    owner.record_weekly_observation(account="synthetic-ui-ad-account", observed_at=datetime.now(timezone.utc),
                                    confirmed_expenses_minor=50000, active_commitments_minor=150000, digest="a"*64)
    preview, signed = budget.make_preview(ACTOR,"telegram",action="set",amount=100000)
    assert "5 000 ₽ → 1 000 ₽" in preview and "Новые расходы будут заблокированы" in preview
    saved = budget.confirm(ACTOR,"telegram",signed)
    assert saved["policy"]["weekly_limit_minor"] == 100000
    assert saved["policy"]["version"] == original["policy"]["version"] + 1
    assert saved["needs_reduction"] is True
    assert budget.read_snapshot(ACTOR)["history"][0]["weekly_limit_minor"] == 100000
    with pytest.raises(budget.BudgetAdminError):
        budget.confirm(ACTOR,"telegram",signed)
    _, stop = budget.make_preview(ACTOR,"telegram",action="stop")
    assert budget.confirm(ACTOR,"telegram",stop)["policy"]["emergency_stop"] is True
    assert budget.read_snapshot(ACTOR)["policy"]["emergency_stop"] is True


@pytest.mark.parametrize("platform",["vk","max"])
def test_native_ingress_persists_verified_private_budget_reply(platform,budget_owner):
    import json
    from runtime.messenger_ingress import _process_and_persist
    from services.db import db

    external = ACTOR + 300
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    token = issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
    assert register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+token).user_id == ACTOR
    text = "/adbudget"
    if platform == "vk":
        payload={"object":{"message":{"from_id":external,"peer_id":external,"text":text}}}
        event_type="message_new"
    else:
        payload={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"text":text}}}
        event_type="message_created"
    extracted={"user_id":external,"external_user_id":str(external),"username":None,"display_name":None,"first_name":None,"text":text}
    event_key="native-budget-admin-"+platform
    ok, actor, count = _process_and_persist(platform=platform,event_key=event_key,payload=payload,extracted=extracted,
                                           normalized_text=text,event_type=event_type)
    assert ok and actor==ACTOR and count==1
    with db() as conn:
        raw = conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",(platform,event_key)).fetchone()[0]
    assert "5 000 ₽" in json.loads(raw)[0]["text"] and "с НДС" in json.loads(raw)[0]["text"]
    assert not budget_owner[1]
    assert _process_and_persist(platform=platform,event_key=event_key,payload=payload,extracted=extracted,
                                normalized_text=text,event_type=event_type)==(False,0,0)


def test_budget_readback_views_show_only_confirmed_values_and_reduction(budget_owner):
    state, _ = budget_owner
    assert "недоступна" in budget.format_snapshot({"available": False})
    state.update(needs_reduction=True, unverified_provider_sources=["vk_ads"], available_minor=None)
    view = budget.format_snapshot(state, view="allocations")
    assert "План сокращения" in view and "vk_ads" in view and "не подтверждено" in view
    assert "Подтверждённое распределение" in view
    state["allocations"] = [{"provider": "yandex_direct", "approved_limit_minor": 12345}]
    assert "123,45 ₽" in budget.format_snapshot(state, view="allocations")
    assert "Нет подтверждённых изменений" in budget.format_snapshot(state, view="history")
    state["history"] = [{"version": 2, "weekly_limit_minor": 500000, "emergency_stop": True}]
    assert "v2 · 5 000 ₽ · блокировка вкл" in budget.format_snapshot(state, view="history")
    assert "неизвестное не равно нулю" in budget.format_snapshot(state, view="expenses")


def test_budget_preview_refuses_unavailable_or_invalid_and_unblock_requires_confirmation(budget_owner, monkeypatch):
    state, calls = budget_owner
    with pytest.raises(budget.BudgetAdminError):
        budget.parse_amount("5000 RUB")
    with pytest.raises(budget.BudgetAdminError):
        budget.make_preview(ACTOR, "other", action="set", amount=1)
    with pytest.raises(budget.BudgetAdminError):
        budget.make_preview(ACTOR, "telegram", action="set", amount=500000)
    with pytest.raises(budget.BudgetAdminError):
        budget.make_preview(ACTOR, "telegram", action="unblock")
    state["policy"]["emergency_stop"] = True
    _, preview = budget.make_preview(ACTOR, "telegram", action="unblock")
    assert not calls
    assert not budget.confirm(ACTOR, "telegram", preview)["policy"]["emergency_stop"]
    assert calls[-1] == (ACTOR, None, False)
    monkeypatch.setattr(settings, "BOT_TOKEN", "")
    with pytest.raises(budget.BudgetAdminError, match="защищённая конфигурация"):
        budget.make_preview(ACTOR, "telegram", action="set", amount=100000)


def test_emergency_stop_is_monotonic_when_exposure_changes(budget_owner):
    state, calls = budget_owner
    _, token = budget.make_preview(ACTOR, "telegram", action="stop")
    state["pending_reservations_minor"] += 1000  # new reservation while owner is reading the screen
    state["available_minor"] -= 1000
    assert budget.confirm(ACTOR, "telegram", token)["policy"]["emergency_stop"] is True
    assert calls == [(ACTOR, None, True)]
    with pytest.raises(budget.BudgetAdminError):
        budget.confirm(ACTOR, "telegram", token)
    _, unblock = budget.make_preview(ACTOR, "telegram", action="unblock")
    state["pending_reservations_minor"] += 1
    with pytest.raises(budget.BudgetAdminError, match="изменились"):
        budget.confirm(ACTOR, "telegram", unblock)
    assert state["policy"]["emergency_stop"] is True


def test_pause_all_requires_local_stop_and_exact_plan_and_is_replay_bound(budget_owner, monkeypatch):
    from services import growth_apply_gateway as gateway
    state, calls = budget_owner
    plan = [{"account": "fake", "campaign_id": 11, "name": "Тест 11"},
            {"account": "fake", "campaign_id": 12, "name": "Тест 12"}]
    requests = {}
    def create(**kwargs):
        assert kwargs["action"] == "campaign_pause" and kwargs["reviewed_control"] in plan
        key = (kwargs["submission_id"], kwargs["campaign_id"])
        return requests.setdefault(key, {"id": 100 + kwargs["campaign_id"], "status": "pending_review"})
    monkeypatch.setattr(gateway, "preview_emergency_pause_candidates", lambda **_: copy.deepcopy(plan))
    monkeypatch.setattr(gateway, "create_campaign_change", create)
    with pytest.raises(budget.BudgetAdminError, match="Сначала"):
        budget.make_preview(ACTOR, "telegram", action="pauseall")
    state["policy"]["emergency_stop"] = True
    preview, token = budget.make_preview(ACTOR, "telegram", action="pauseall")
    assert "#11" in preview and "#12" in preview and "Показы не остановятся сейчас" in preview
    assert not calls and not requests
    with pytest.raises(budget.BudgetAdminError):
        budget.confirm(ACTOR, "vk", token)
    plan[0]["name"] = "Изменённая"
    with pytest.raises(budget.BudgetAdminError, match="Список активных кампаний изменился"):
        budget.confirm(ACTOR, "telegram", token)
    assert not requests
    plan[0]["name"] = "Тест 11"
    result = budget.confirm(ACTOR, "telegram", token)
    assert result == {"pause_requests": [(11, 111, "pending_review"), (12, 112, "pending_review")], "pause_remaining": []}
    assert budget.confirm(ACTOR, "telegram", token) == result and len(requests) == 2
    assert "Показы не остановлены" in budget.format_confirmation_result(result)
    assert not calls  # only local guarded requests, no policy/financial mutation


@pytest.mark.parametrize("failure", ["provider", "local_db", "policy_change"])
def test_pause_all_partial_failure_never_claims_the_remaining_campaigns(budget_owner, monkeypatch, failure):
    from services import growth_apply_gateway as gateway
    from services.growth_yandex_campaigns import CampaignUnconfirmed
    import sqlite3
    state, _ = budget_owner
    state["policy"]["emergency_stop"] = True
    plan = [{"account": "fake", "campaign_id": n, "name": f"Test {n}"} for n in (1, 2, 3)]
    seen = []
    def create(**kwargs):
        seen.append(kwargs["campaign_id"])
        if kwargs["campaign_id"] == 1 and failure == "policy_change":
            state["policy"]["version"] += 1
        if kwargs["campaign_id"] == 2:
            if failure == "local_db":
                raise sqlite3.OperationalError("uncertain")
            raise CampaignUnconfirmed("uncertain")
        return {"id": 111, "status": "pending_review"}
    monkeypatch.setattr(gateway, "preview_emergency_pause_candidates", lambda **_: plan)
    monkeypatch.setattr(gateway, "create_campaign_change", create)
    _, token = budget.make_preview(ACTOR, "max", action="pauseall")
    result = budget.confirm(ACTOR, "max", token)
    assert seen == ([1] if failure == "policy_change" else [1, 2]) and result["pause_remaining"] == [2, 3]
    assert "#2, #3" in budget.format_confirmation_result(result) and "не повторяйте автоматически" in budget.format_confirmation_result(result)


@pytest.mark.parametrize("platform", ["vk", "max"])
def test_native_pauseall_preview_confirmation_reuses_same_guarded_service(platform, budget_owner, monkeypatch):
    from services import growth_apply_gateway as gateway
    state, calls = budget_owner
    state["policy"]["emergency_stop"] = True
    external = ACTOR + 300
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    token = issue_bridge_token(ACTOR, target_platform=platform, created_from_platform="telegram", created_from_external_user_id=str(ACTOR))
    register_user_entry(external, platform=platform, external_user_id=str(external), start_payload="bridge_" + token)
    plan = [{"account": "fake", "campaign_id": 44, "name": "Тест"}]
    seen = []
    monkeypatch.setattr(gateway, "preview_emergency_pause_candidates", lambda **_: plan)
    monkeypatch.setattr(gateway, "create_campaign_change", lambda **kw: seen.append(kw) or {"id": 88, "status":"pending_review"})
    assert _native(platform, external, "/adbudget pauseall", group=True) is None
    _, preview = _native(platform, external, "/adbudget pauseall")
    assert "#44" in preview[0].text and not seen
    _, result = _native(platform, external, preview[0].text.split("\n")[-1])
    assert "#88" in result[0].text and "Показы не остановлены" in result[0].text
    assert len(seen) == 1 and seen[0]["reviewed_control"] == plan[0] and not calls


@pytest.mark.asyncio
async def test_telegram_pauseall_has_private_confirmation_and_journal_receipt(budget_owner, monkeypatch):
    from services import growth_apply_gateway as gateway
    state, calls = budget_owner
    state["policy"]["emergency_stop"] = True
    edit = AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    monkeypatch.setattr(handler, "safe_answer_callback", AsyncMock())
    plan = [{"account": "fake", "campaign_id": 44, "name": "Тест"}]
    seen = []
    monkeypatch.setattr(gateway, "preview_emergency_pause_candidates", lambda **_: plan)
    monkeypatch.setattr(gateway, "create_campaign_change", lambda **kw: seen.append(kw) or {"id": 88, "status":"pending_review"})
    ctx = SimpleNamespace(uid=ACTOR, is_superadmin=False, allowed_perms={"admin:growth:autopilot", GROWTH_AD_BUDGET_PERMISSION})
    fsm = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=ACTOR, user_id=ACTOR))
    await growth_autopilot.run(_cb(handler.PREFIX+":pauseall"), fsm, ctx, None)
    assert "#44" in edit.await_args.args[0] and not seen
    confirm = next(b.callback_data for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row if "confirm:" in b.callback_data)
    assert len(confirm.encode()) <= 64
    await growth_autopilot.run(_cb(confirm), fsm, ctx, None)
    assert "#88" in edit.await_args.args[0] and "Показы не остановлены" in edit.await_args.args[0]
    assert len(seen) == 1 and not calls
    await growth_autopilot.run(_cb(confirm), fsm, ctx, None)
    assert len(seen) == 1


@pytest.mark.parametrize("platform", ["vk", "max"])
def test_native_funding_view_requires_verified_binding_and_routes_to_official_cabinet(platform, budget_owner):
    _, calls = budget_owner
    external = ACTOR + 180
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    register_user_entry(external, platform=platform, external_user_id=str(external))
    assert _native(platform, external, "/adfunding") is None
    external += 1
    token = issue_bridge_token(ACTOR, target_platform=platform, created_from_platform="telegram",
                               created_from_external_user_id=str(ACTOR))
    register_user_entry(external, platform=platform, external_user_id=str(external), start_payload="bridge_"+token)
    assert _native(platform, external, "/adfunding", group=True) is None
    actor, replies = _native(platform, external, "/adfunding")
    assert actor == ACTOR
    text = replies[0].text
    assert "баланс неизвестен" in text and "Автопополнение выключено" in text
    assert "https://direct.yandex.ru/" in text and "https://ads.vk.com/" in text
    assert "История запросов" in text and not calls
    assert _native(platform, external, "/adfunding 5000") is None
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, False)
    _, denied = _native(platform, external, "/adfunding")
    assert denied[0].text == "Нет права на это действие."


@pytest.mark.asyncio
async def test_telegram_funding_menu_is_direct_cabinet_only(budget_owner, monkeypatch):
    _, calls = budget_owner
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit_report", edit)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    ctx = SimpleNamespace(uid=ACTOR)
    cb = _cb("admin:growth:autopilot:funding")
    assert await growth_autopilot.run(cb, None, ctx, None)
    assert "баланс неизвестен" in edit.await_args.args[1] and not calls
    buttons = [b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert {b.url for b in buttons if b.url} == {"https://direct.yandex.ru/", "https://ads.vk.com/"}
    assert not any(b.callback_data and "confirm" in b.callback_data for b in buttons)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, False)
    assert await growth_autopilot.run(cb, None, ctx, None)
    assert answer.await_count == 1


@pytest.mark.parametrize("platform",["vk","max"])
def test_scoped_budget_native_real_repository_same_admin_owner(platform, monkeypatch):
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token-budget-confirmation")
    grant_role(ACTOR, ROLE_ADMIN)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, True)
    set_perm(ACTOR, "admin:growth:autopilot", True)
    external = ACTOR + 100
    register_user_entry(ACTOR,platform="telegram",external_user_id=str(ACTOR))
    token=issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
    assert register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+token).user_id==ACTOR
    assert _native(platform,external,"/adbudget cap day 1000",group=True) is None
    _,preview = _native(platform,external,"/adbudget cap day 1000")
    command=preview[0].text.split("\n")[-1]
    assert command.startswith("/adbudget confirm ")
    assert owner.current_budget_policy().daily_limit_minor is None
    _,result = _native(platform,external,command)
    assert "повторное чтение подтверждено" in result[0].text
    assert owner.current_budget_policy().daily_limit_minor==100000
    assert owner.current_budget_policy().weekly_limit_minor==500000
    with pytest.raises(budget.BudgetAdminError):
        budget.confirm(ACTOR,"telegram",command.split()[-1])
    _,again=_native(platform,external,command)
    assert "изменились" in again[0].text
    _,erase=budget.make_preview(ACTOR,"telegram",action="cap",selector="day",amount=None)
    assert budget.confirm(ACTOR,"telegram",erase)["local_limits"] == {}
    assert owner.read_budget_admin_snapshot()["local_limits_history"][0]["new_limit_minor"] is None


@pytest.mark.asyncio
async def test_real_telegram_scoped_budget_reply_and_confirmation(monkeypatch):
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token-budget-confirmation")
    grant_role(ACTOR, ROLE_ADMIN)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, True)
    set_perm(ACTOR, "admin:growth:autopilot", True)
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(Message,"edit_text",edit)
    monkeypatch.setattr(Message,"answer",answer)
    monkeypatch.setattr(handler,"safe_answer_callback",AsyncMock())
    ctx=SimpleNamespace(uid=ACTOR,is_superadmin=False,allowed_perms={"admin:growth:autopilot",GROWTH_AD_BUDGET_PERMISSION})
    fsm=FSMContext(MemoryStorage(),StorageKey(bot_id=1,chat_id=ACTOR,user_id=ACTOR))
    answer.return_value=SimpleNamespace(message_id=88)
    await growth_autopilot.run(_cb(handler.PREFIX+":cap"),fsm,ctx,None)
    msg=_message(text="month 10000").model_copy(update={"reply_to_message":_message().model_copy(update={"message_id":88})})
    await handler.handle_text(msg,fsm)
    assert "10 000 ₽" in answer.await_args.args[0]
    assert owner.current_budget_policy().monthly_limit_minor is None
    markup=answer.await_args.kwargs["reply_markup"]
    confirm=next(b.callback_data for row in markup.inline_keyboard for b in row if "confirm:" in b.callback_data)
    await growth_autopilot.run(_cb(confirm),fsm,ctx,None)
    assert owner.current_budget_policy().monthly_limit_minor==1000000
    assert "повторное чтение подтверждено" in edit.await_args.args[0]
    assert owner.current_budget_policy().weekly_limit_minor==500000


def test_campaign_scoped_selector_preserves_account_binding_and_full_history(monkeypatch, budget_owner):
    state,_=budget_owner
    for invalid in ("day","unknown 10","campaign:0 10","generation -1"):
        with pytest.raises(budget.BudgetAdminError):
            budget.parse_limit(invalid)
    monkeypatch.delenv("GROWTH_YANDEX_CLIENT_LOGIN",raising=False)
    with pytest.raises(budget.BudgetAdminError,match="не настроен"):
        budget.parse_limit("campaign:41 100")
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","account-one")
    selector,amount=budget.parse_limit("campaign:41 100,25")
    assert selector=="campaign:yandex_direct:"+owner.account_digest("account-one")+":41" and amount==10025
    assert budget.parse_limit(selector+" off")== (selector,None)
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","account-two")
    assert budget.parse_limit("campaign:41 100")[0]!=selector
    assert budget.parse_limit(selector+" off")== (selector,None)
    state["local_limits"]={selector:10025,"product:audio":20000,**{f"product:p{index}":100 for index in range(13)}}
    state["local_limits_history"]=[{"version":2,"selector":selector,"previous_limit_minor":10000,"new_limit_minor":10025}]
    view=budget.format_snapshot(state,view="allocations")
    assert selector in view and "account-one" not in view and "Ещё" in view
    assert "привязки кампаний" in view and "Кампания Директа #41" in view
    history=budget.format_snapshot(state,view="history")
    assert "100 ₽ → 100,25 ₽" in history and len(history)<4096
    with pytest.raises(budget.BudgetAdminError,match="Некорректный лимит"):
        budget.make_preview(ACTOR,"telegram",action="cap",selector="unknown",amount=100)
    with pytest.raises(budget.BudgetAdminError,match="запрошенном состоянии"):
        budget.make_preview(ACTOR,"telegram",action="cap",selector=selector,amount=10025)


@pytest.mark.asyncio
async def test_scoped_budget_telegram_reply_retries_expiry_cancel_and_permission_loss(monkeypatch,budget_owner):
    state,calls=budget_owner
    edit,answer,alert=AsyncMock(),AsyncMock(),AsyncMock()
    monkeypatch.setattr(Message,"edit_text",edit)
    monkeypatch.setattr(Message,"answer",answer)
    monkeypatch.setattr(handler,"safe_answer_callback",alert)
    ctx=SimpleNamespace(uid=ACTOR,is_superadmin=False,allowed_perms={"admin:growth:autopilot",GROWTH_AD_BUDGET_PERMISSION})
    fsm=FSMContext(MemoryStorage(),StorageKey(bot_id=1,chat_id=ACTOR,user_id=ACTOR))

    def reply(text,number):
        return _message(text=text).model_copy(update={"reply_to_message":_message().model_copy(update={"message_id":number})})

    await fsm.set_state("another:administrative_step")
    await handler.run(_cb(handler.PREFIX+":cap"),fsm,ctx)
    assert "Завершите" in alert.await_args.args[1] and answer.await_count==0
    await fsm.set_state(None)
    answer.return_value=SimpleNamespace(message_id=88)
    await handler.run(_cb(handler.PREFIX+":cap"),fsm,ctx)
    await handler.handle_text(reply("day 1000",89),fsm)
    assert answer.await_count==1
    answer.return_value=SimpleNamespace(message_id=89)
    await handler.handle_text(reply("bad 100",88),fsm)
    assert "Повторите ввод" in answer.await_args.args[0]
    await handler.handle_text(reply("day 1000",89),fsm)
    markup=answer.await_args.kwargs["reply_markup"]
    cancel=next(b.callback_data for row in markup.inline_keyboard for b in row if "cancel:" in b.callback_data)
    await handler.run(_cb(cancel),fsm,ctx)
    assert "отменено" in edit.await_args.args[0] and not calls
    assert owner.current_budget_policy().daily_limit_minor is None
    answer.return_value=SimpleNamespace(message_id=90)
    await handler.run(_cb(handler.PREFIX+":cap"),fsm,ctx)
    monkeypatch.setattr(handler,"time",lambda:10**12)
    await handler.handle_text(reply("day 1000",90),fsm)
    assert "устарел" in answer.await_args.args[0] and not calls
    answer.return_value=SimpleNamespace(message_id=91)
    await handler.run(_cb(handler.PREFIX+":cap"),fsm,ctx)
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,False)
    await handler.handle_text(reply("day 1000",91),fsm)
    assert "Нет права" in answer.await_args.args[0] and await fsm.get_state() is None


@pytest.mark.parametrize("platform",["vk","max"])
def test_native_connect_explicit_probes_and_read_failure_never_allow_spend(platform,budget_owner,monkeypatch):
    from services import growth_provider_readiness as readiness
    from services import admin_growth_funding_ui as funding_ui
    from services.growth_funding_requests import FundingRequestBlocked
    state,calls=budget_owner
    external=ACTOR+190
    register_user_entry(ACTOR,platform="telegram",external_user_id=str(ACTOR))
    token=issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
    register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+token)
    probes=[]
    monkeypatch.setattr(readiness,"_require_provider_report",lambda uid:uid==ACTOR)
    original=readiness.build_provider_readiness_snapshot
    monkeypatch.setattr(readiness,"build_provider_readiness_snapshot",lambda uid,probe:(probes.append(probe) or original(uid,"")))
    for command,probe in (("/adconnect",""),("/adconnect direct","yandex_direct"),("/adconnect metrika","yandex_metrika"),("/adconnect vk","vk_ads"),("/adconnect vk report","vk_report")):
        actor,msg=_native(platform,external,command)
        assert actor==ACTOR and probes[-1]==probe
        assert "Проверка только чтения" in msg[0].text
    assert _native(platform,external,"/adconnect direct",group=True) is None
    def unavailable(*a,**kw):
        raise FundingRequestBlocked("provider private details")
    monkeypatch.setattr(funding_ui,"read_funding_view",unavailable)
    _,msg=_native(platform,external,"/adfunding balance")
    assert msg[0].text=="Данные недоступны, никаких изменений."
    _,msg=_native(platform,external,"/adbudget bogus")
    assert msg[0].text=="Откройте /adbudget."
    assert not calls and state["policy"]["weekly_limit_minor"]==500000


@pytest.mark.asyncio
async def test_telegram_commercial_read_failure_is_not_a_payment_or_probe_success(monkeypatch,budget_owner):
    from services import growth_provider_readiness as readiness,admin_growth_funding_ui as funding_ui
    from services.growth_funding_requests import FundingRequestBlocked
    edit,answer=AsyncMock(),AsyncMock()
    monkeypatch.setattr(growth_autopilot,"safe_edit_report",edit)
    monkeypatch.setattr(growth_autopilot,"safe_answer_callback",answer)
    ctx=SimpleNamespace(uid=ACTOR)
    unknown=_cb("admin:growth:autopilot:connect:unknown")
    assert not await growth_autopilot.run(unknown,None,ctx,None)
    def denied(*a,**kw):
        raise PermissionError("restricted")
    def unavailable(*a,**kw):
        raise ValueError("private provider data")
    monkeypatch.setattr(readiness,"build_provider_readiness_snapshot",denied)
    assert await growth_autopilot.run(_cb("admin:growth:autopilot:connect:direct"),None,ctx,None)
    assert "Нет доступа" in answer.await_args.args[1] and edit.await_count==0
    monkeypatch.setattr(readiness,"build_provider_readiness_snapshot",unavailable)
    assert await growth_autopilot.run(_cb("admin:growth:autopilot:connect:metrika"),None,ctx,None)
    assert "Проверка недоступна" in answer.await_args.args[1]
    def funding_unavailable(*a,**kw):
        raise FundingRequestBlocked("private provider data")
    monkeypatch.setattr(funding_ui,"read_funding_view",funding_unavailable)
    assert await growth_autopilot.run(_cb("admin:growth:autopilot:funding"),None,ctx,None)
    assert "Данные пополнения недоступны" in answer.await_args.args[1] and edit.await_count==0
    assert not budget_owner[1]
