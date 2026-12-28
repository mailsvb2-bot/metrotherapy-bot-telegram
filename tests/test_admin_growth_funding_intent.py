from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import Chat, Message, User

from handlers.admin import ad_funding_cmd
from services import growth_funding_requests as funding
from services.admin_growth_funding_intent import execute_intent
from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
from services.growth_budget_reservations import current_budget_policy
from services.growth_funding_account import AdvertisingFundingCapabilities
from services.messenger.admin_growth_budget import handle_native_budget_command
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from services.roles import ROLE_ADMIN, grant_role

ACTOR = 780943


@pytest.fixture
def owner(monkeypatch):
    account = "synthetic-" + uuid4().hex
    grant_role(ACTOR, ROLE_ADMIN)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, True)
    set_perm(ACTOR, "admin:growth:autopilot", True)
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", account)
    now = datetime.now(timezone.utc)
    cap = AdvertisingFundingCapabilities("yandex_direct", account, supported_currencies=("RUB","KZT"),
        minimum_amount_minor=1, maximum_amount_minor=1000000, verified=True, verified_at=now,
        account_identity_verified=True, manual_provider_url="https://direct.yandex.ru/")
    monkeypatch.setattr(funding, "read_funding_account", lambda p,a: cap)
    return cap


def _payload(platform, sender, text, *, group=False, mid=True):
    if platform == "vk":
        msg={"from_id":sender,"peer_id":sender if not group else 2000001000,"text":text}
        if mid:
            msg["id"]=7
        return {"object":{"message":msg}}
    body={"text":text}
    if mid:
        body["mid"]="mid.7"
    return {"message":{"sender":{"user_id":sender},"recipient":{"chat_type":"chat" if group else "dialog"},"body":body}}


def _native(platform,sender,text,**kw):
    return handle_native_budget_command(platform=platform, payload=_payload(platform,sender,text,**kw),
                                        extracted={"external_user_id":str(sender)},text=text)


@pytest.mark.parametrize("platform",["vk","max"])
def test_private_native_request_handoff_confirm_and_reconcile(owner,platform):
    policy=current_budget_policy()
    register_user_entry(ACTOR,platform="telegram",external_user_id=str(ACTOR))
    sender=ACTOR+100
    register_user_entry(sender,platform=platform,external_user_id=str(sender))
    request="/adfunding request direct 500,00 RUB"
    assert _native(platform,sender,request) is None
    sender += 1
    token=issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
    register_user_entry(sender,platform=platform,external_user_id=str(sender),start_payload="bridge_"+token)
    assert _native(platform,sender,request,group=True) is None
    _, refused=_native(platform,sender,request,mid=False)
    assert "Формат" in refused[0].text
    assert funding.list_funding_requests(actor_id=ACTOR)==[]
    actor,replies=_native(platform,sender,request)
    assert actor==ACTOR
    text=replies[0].text
    assert "50000" in text and "не выставленный счёт" in text
    assert "https://" not in text
    request_id=funding.list_funding_requests(actor_id=ACTOR)[0]["request_id"]
    # Retry a delivered message: only one durable request and a fresh token.
    _,again=_native(platform,sender,request)
    confirm=next(line.split("Подтвердите переход: ")[1] for line in again[0].text.splitlines() if line.startswith("Подтвердите переход: "))
    assert len(funding.list_funding_requests(actor_id=ACTOR))==1
    _,confirmed=_native(platform,sender,confirm)
    assert "https://direct.yandex.ru/" in confirmed[0].text and "Оплата пока не подтверждена" in confirmed[0].text
    _,checked=_native(platform,sender,f"/adfunding verify {request_id}")
    assert "Подтверждения зачисления нет" in checked[0].text
    assert funding.read_funding_request(actor_id=ACTOR,request_id=request_id)["status"]=="reconciliation_required"
    assert current_budget_policy()==policy
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,False)
    _,denied=_native(platform,sender,f"/adfunding status {request_id}")
    assert denied[0].text=="Нет права на это действие."


@pytest.mark.asyncio
async def test_real_telegram_command_cancel_and_invalid_currency(owner,monkeypatch):
    answer=AsyncMock()
    monkeypatch.setattr(Message,"answer",answer)
    def msg(text,mid=17,private=True):
        return Message(message_id=mid,date=datetime.now(timezone.utc),chat=Chat(id=ACTOR,type="private" if private else "group"),
                       from_user=User(id=ACTOR,is_bot=False,first_name="staff"),text=text)
    await ad_funding_cmd(msg("/adfunding request direct 500 RUB", private=False))
    assert not answer.await_count
    await ad_funding_cmd(msg("/adfunding request direct 5 KZT"))
    assert "Формат" in answer.await_args.args[0]
    await ad_funding_cmd(msg("/adfunding request direct 500 KZT minor"))
    text=answer.await_args.args[0]
    assert "500 минимальных единиц KZT" in text
    request_id=funding.list_funding_requests(actor_id=ACTOR)[0]["request_id"]
    await ad_funding_cmd(msg(f"/adfunding cancel {request_id}",mid=18))
    assert "cancelled" in answer.await_args.args[0]
    assert funding.read_funding_request(actor_id=ACTOR,request_id=request_id)["status"]=="cancelled"


def test_unconfirmed_capability_never_creates_local_request(owner,monkeypatch):
    from services.growth_funding_account import read_funding_account

    monkeypatch.setattr(funding,"read_funding_account",read_funding_account)
    result=execute_intent(ACTOR,"telegram","/adfunding request direct 500 RUB","17")
    assert "Никакого счёта или платежа" in result and "https://direct.yandex.ru/" in result
    assert funding.list_funding_requests(actor_id=ACTOR)==[]


def test_view_only_offers_verified_fresh_request_and_recovers_owner_history(owner,monkeypatch):
    from dataclasses import replace
    from datetime import timedelta
    from services import admin_growth_funding_ui as view
    from services.growth_funding_account import read_funding_account

    monkeypatch.setattr(view,"read_funding_account",read_funding_account)
    assert "/adfunding request direct" not in view.format_funding_view(view.read_funding_view(ACTOR))
    monkeypatch.setattr(view,"read_funding_account",lambda p,a: replace(owner, verified_at=owner.verified_at-timedelta(hours=1)))
    assert "/adfunding request direct" not in view.format_funding_view(view.read_funding_view(ACTOR))
    monkeypatch.setattr(view,"read_funding_account",lambda p,a: owner)
    assert "/adfunding request direct" in view.format_funding_view(view.read_funding_view(ACTOR))
    execute_intent(ACTOR,"telegram","/adfunding request direct 5 RUB","87")
    request_id=funding.list_funding_requests(actor_id=ACTOR)[0]["request_id"]
    text=view.format_funding_view(view.read_funding_view(ACTOR))
    assert f"/adfunding status {request_id}" in text
    assert "Подтвердите переход" not in text


@pytest.mark.parametrize("platform", ["vk", "max"])
@pytest.mark.asyncio
async def test_native_funding_report_reaches_real_provider_payload_not_listener_checkout(owner, monkeypatch, platform):
    import json
    from runtime.messenger_senders import MaxBotSender, VkBotSender
    from services.messenger import reply_dispatcher
    from services.messenger.text_ui import MessengerReply

    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    sender = ACTOR + (501 if platform == "vk" else 502)
    token = issue_bridge_token(ACTOR, target_platform=platform, created_from_platform="telegram", created_from_external_user_id=str(ACTOR))
    register_user_entry(sender, platform=platform, external_user_id=str(sender), start_payload="bridge_" + token)
    captured = []

    async def vk_method(self, method, params):
        assert method == "messages.send" and params["user_id"] == str(sender)
        captured.append((params["message"], [b["action"] for row in json.loads(params["keyboard"])["buttons"] for b in row]))
        return {"response": 99}

    def max_request(url, *, method, headers, payload, **_kwargs):
        assert method == "POST" and url.endswith("/messages?user_id=" + str(sender))
        captured.append((payload["text"], [b for a in payload.get("attachments", []) for row in a["payload"]["buttons"] for b in row]))
        return {"message": {"body": {"mid": "test-msg"}}}

    monkeypatch.setattr(VkBotSender, "_vk_method", vk_method)
    monkeypatch.setattr("runtime.messenger_max_sender.json_request", max_request)
    monkeypatch.setattr(reply_dispatcher, "VkBotSender", lambda: VkBotSender(token="synthetic-test"))
    monkeypatch.setattr(reply_dispatcher, "MaxBotSender", lambda: MaxBotSender(token="synthetic-test"))
    actor, replies = _native(platform, sender, "/adfunding")
    assert actor == ACTOR and replies[0].meta["commercial_surface"] == "advertising_funding"
    await reply_dispatcher.send_reply_bundle(platform, str(sender), actor, replies, require_text_receipt=True)
    text = "".join(p[0] for p in captured)
    assert text == "".join(r.text for r in replies)
    assert "Баланс и пополнение рекламы" in text and "Тарифы Метротерапии" not in text and "kind=tokens" not in text
    buttons = [button for _, rows in captured for button in rows]
    assert {b.get("link") or b.get("url") for b in buttons} == {"https://direct.yandex.ru/", "https://ads.vk.com/"}
    assert all(b["type"] in {"open_link", "link"} and "Открыть" in (b.get("text") or b.get("label")) for b in buttons)

    captured.clear()
    # Even though generic link inference would attach listener actions here,
    # an admin reply cannot mint a button from redirects or non-cabinet URLs.
    raw = "💳 Сверка рекламы\nhttps://direct.yandex.ru/?redirect=elsewhere\nhttps://invalid.example/pay/x"
    await reply_dispatcher.send_reply_bundle(platform, str(sender), actor,
        [MessengerReply(text=raw, meta={"commercial_surface": "advertising_funding"})], require_text_receipt=True)
    assert captured == [(raw, [])]
    assert funding.list_funding_requests(actor_id=ACTOR) == []
    captured.clear()
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, False)
    with pytest.raises(PermissionError):
        await reply_dispatcher.send_reply_bundle(platform, str(sender), actor, replies)
    assert not captured


@pytest.mark.asyncio
async def test_funding_pages_preserve_exact_text_and_commands_on_three_channels(owner, monkeypatch):
    from services import admin_growth_funding_ui
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    result = "💳 Баланс рекламы\n" + "я" * 3850 + "\n" + "/adfunding status 12ab3456-abcd-abcd-abcd-123456789012\n" + "🙂" * 2000
    monkeypatch.setattr(admin_growth_funding_ui, "format_funding_view", lambda *_args, **_kw: result)
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    message = Message(message_id=321,date=datetime.now(timezone.utc),chat=Chat(id=ACTOR,type="private"),
                      from_user=User(id=ACTOR,is_bot=False,first_name="staff"),text="/adfunding")
    await ad_funding_cmd(message)
    pages = [call.args[0] for call in answer.await_args_list]
    assert "".join(pages) == result
    assert any("/adfunding status 12ab3456-abcd-abcd-abcd-123456789012" in p for p in pages)
    assert all(0 < len(p.encode("utf-16-le"))//2 <= 3900 for p in pages)
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    for index, platform in enumerate(("vk", "max")):
        sender = ACTOR+601+index
        token = issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
        register_user_entry(sender,platform=platform,external_user_id=str(sender),start_payload="bridge_"+token)
        actor, replies = _native(platform, sender, "/adfunding")
        assert actor == ACTOR and [r.text for r in replies] == pages
        assert all(r.meta["commercial_surface"] == "advertising_funding" for r in replies)


@pytest.mark.parametrize("platform",["vk","max"])
def test_private_native_funding_attention_only_returns_exact_owner_handoffs(owner,monkeypatch,platform):
    register_user_entry(ACTOR,platform="telegram",external_user_id=str(ACTOR))
    sender=ACTOR+1000
    token=issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
    register_user_entry(sender,platform=platform,external_user_id=str(sender),start_payload="bridge_"+token)
    _,responses=_native(platform,sender,"/adfunding request direct 500 RUB")
    confirm=next(line.split("Подтвердите переход: ")[1] for line in responses[0].text.splitlines() if line.startswith("Подтвердите переход: "))
    _native(platform,sender,confirm)
    request=funding.list_funding_requests(actor_id=ACTOR)[0]
    monkeypatch.setattr(funding,"read_funding_account",lambda *_: pytest.fail("attention made provider call"))
    assert _native(platform,sender,"/adfunding attention",group=True) is None
    actor,replies=_native(platform,sender,"/adfunding attention")
    rendered="\n".join(reply.text for reply in replies)
    assert actor==ACTOR and request["request_id"] in rendered and "Незавершённые запросы пополнения: 1" in rendered
    assert "https://" not in rendered
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,False)
    _,denied=_native(platform,sender,"/adfunding attention")
    assert denied[0].text=="Нет права на это действие."


@pytest.mark.asyncio
async def test_real_telegram_funding_attention_returns_local_handoff_without_provider_call(owner,monkeypatch):
    register_user_entry(ACTOR,platform="telegram",external_user_id=str(ACTOR))
    answer=AsyncMock(); monkeypatch.setattr(Message,"answer",answer)
    def msg(text,mid=17,private=True):
        return Message(message_id=mid,date=datetime.now(timezone.utc),chat=Chat(id=ACTOR,type="private" if private else "group"),from_user=User(id=ACTOR,is_bot=False,first_name="staff"),text=text)
    await ad_funding_cmd(msg("/adfunding request direct 500 RUB"))
    confirm=next(line.split("Подтвердите переход: ")[1] for line in answer.await_args.args[0].splitlines() if line.startswith("Подтвердите переход: "))
    await ad_funding_cmd(msg(confirm,18))
    request=funding.list_funding_requests(actor_id=ACTOR)[0]
    monkeypatch.setattr(funding,"read_funding_account",lambda *_: pytest.fail("attention made provider call"))
    await ad_funding_cmd(msg("/adfunding attention",19))
    assert request["request_id"] in answer.await_args.args[0] and "https://" not in answer.await_args.args[0]
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,False)
    await ad_funding_cmd(msg("/adfunding attention",20))
    assert answer.await_args.args[0]=="Нет права на это действие."
