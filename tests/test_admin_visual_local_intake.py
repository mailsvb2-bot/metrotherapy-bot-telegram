from __future__ import annotations

import hashlib
import struct
import zlib
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, User

from handlers import admin_inline, admin_visual_creatives, admin_visual_intake as intake
from handlers.admin_inline_common import AdminCtx
from keyboards.inline import kb_staff_menu
from services.admin_permissions import VISUAL_CREATIVE_PERMISSION, required_permission_for_callback
from services.metrotherapy_visual_creatives import inspect_owner_supplied_ad_image


def _png(side=450):
    # Synthetic flat image; actual native decoder sees real PNG data and CRCs.
    def chunk(name, data):
        return struct.pack(">I",len(data))+name+data+struct.pack(">I",zlib.crc32(name+data)&0xffffffff)
    rows = (b"\x00" + b"\x10\x20\x30" * side) * side
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR",struct.pack(">IIBBBBB",side,side,8,2,0,0,0))
            + chunk(b"IDAT",zlib.compress(rows)) + chunk(b"IEND",b""))


def _callback(data, uid=700):
    user=User(id=uid,is_bot=False,first_name="staff")
    msg=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=uid,type="private"),from_user=user,text="admin")
    return CallbackQuery(id="local",from_user=user,chat_instance="local",data=data,message=msg)


def _callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def _state():
    return FSMContext(MemoryStorage(),StorageKey(bot_id=1,chat_id=700,user_id=700))


def _doc(data, *, name="fixture.png", mime="image/png", size=None, author=700, chat=700, reply=20):
    async def download(_document, *, destination, **kwargs):
        assert kwargs["seek"] is False
        for offset in range(0,len(data),31):
            destination.write(data[offset:offset+31])
        destination.flush()
    return SimpleNamespace(
        chat=SimpleNamespace(type="private",id=chat), from_user=SimpleNamespace(id=author),
        reply_to_message=SimpleNamespace(message_id=reply),
        document=SimpleNamespace(file_name=name,mime_type=mime,file_size=len(data) if size is None else size),
        bot=SimpleNamespace(download=AsyncMock(side_effect=download)), answer=AsyncMock(),
    )


def test_native_validation_returns_original_digest_and_rejects_mismatch(tmp_path):
    p=tmp_path/"image"
    data=_png()
    p.write_bytes(data)
    result=inspect_owner_supplied_ad_image(p,expected_mime="image/png")
    assert result=={"mime_type":"image/png","size_bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()}
    with pytest.raises(ValueError):
        inspect_owner_supplied_ad_image(p,expected_mime="image/jpeg")
    p.write_bytes(_png(449))
    with pytest.raises(ValueError):
        inspect_owner_supplied_ad_image(p,expected_mime="image/png")
    p.write_bytes(data+b"trailing")
    with pytest.raises(ValueError):
        inspect_owner_supplied_ad_image(p,expected_mime="image/png")
    for name in ("ad-baseline.jpg","ad-progressive.jpg"):
        jpeg=(Path(__file__).parent/"fixtures/native_chart"/name).read_bytes()
        p.write_bytes(jpeg)
        assert inspect_owner_supplied_ad_image(p,expected_mime="image/jpeg")["sha256"]==hashlib.sha256(jpeg).hexdigest()


@pytest.mark.asyncio
async def test_real_private_admin_flow_intake_and_local_confirmation(monkeypatch, tmp_path):
    for key in ("VISUAL_CREATIVE_ENABLED","VISUAL_CREATIVE_STUDIO_ENABLED","VISUAL_GATEWAY_URL","VISUAL_GATEWAY_TOKEN"):
        monkeypatch.delenv(key,raising=False)
    ctx=AdminCtx(uid=700,roles={"marketing"},staff_kb=kb_staff_menu({"marketing"},allowed_perms={VISUAL_CREATIVE_PERMISSION}),
                 is_superadmin=False,allowed_perms={VISUAL_CREATIVE_PERMISSION})
    monkeypatch.setattr(admin_inline,"_load_admin_ctx",lambda uid:ctx)
    monkeypatch.setattr(admin_visual_creatives,"_can_access_creative_workspace",lambda uid:uid==700)
    monkeypatch.setattr(admin_inline,"safe_answer_callback",AsyncMock())
    monkeypatch.setattr(intake,"safe_answer_callback",AsyncMock())
    edit=AsyncMock()
    monkeypatch.setattr(Message,"edit_text",edit)
    monkeypatch.setattr(Message,"answer",AsyncMock(return_value=SimpleNamespace(message_id=20)))
    state=_state()
    await admin_inline.admin_gate(_callback(VISUAL_CREATIVE_PERMISSION),state)
    route=intake.PREFIX+"begin"
    assert route in _callbacks(edit.await_args.kwargs["reply_markup"])
    assert required_permission_for_callback(route)==VISUAL_CREATIVE_PERMISSION
    assert "Генерация отключена" in edit.await_args.args[0]
    await admin_inline.admin_gate(_callback(route),state)
    assert (await state.get_state()) is None
    data=_png()
    inbound=_doc(data)
    assert await intake.IntakeReply()(inbound,state)
    paths=[]
    actual=intake.inspect_owner_supplied_ad_image
    def inspect(path,**kwargs):
        paths.append(path)
        assert path.is_file()
        return actual(path,**kwargs)
    monkeypatch.setattr(intake,"inspect_owner_supplied_ad_image",inspect)
    await admin_visual_creatives.local_intake_document(inbound,state)
    inbound.bot.download.assert_awaited_once()
    assert paths and not paths[0].exists() and not paths[0].parent.exists()
    digest=hashlib.sha256(data).hexdigest()
    text=inbound.answer.await_args.args[0]
    assert digest in text and "Ничего не зарегистрировано" in text
    assert "файл" not in repr((await state.get_data()).get(intake._KEY)).lower()
    receipt=(await state.get_data())[intake._KEY]
    assert receipt["receipt"]["sha256"]==digest
    assert not any(key in receipt for key in ("path","file_id","bytes","file_name"))
    confirm=next(x for x in _callbacks(inbound.answer.await_args.kwargs["reply_markup"]) if ":confirm:" in x)
    await admin_inline.admin_gate(_callback(confirm),state)
    assert "Это не рекламная заявка" in edit.await_args.args[0]
    assert (await state.get_data())[intake._KEY] is None
    edit.reset_mock()
    await admin_inline.admin_gate(_callback(confirm),state)
    edit.assert_not_awaited()


@pytest_asyncio.fixture
async def waiting(monkeypatch):
    state=_state()
    await state.update_data({intake._KEY:{"actor":700,"chat":700,"prompt_id":20,"token":"a"*16,
        "stage":"await_file","expires":intake.time()+300}})
    monkeypatch.setattr(admin_visual_creatives,"_can_access_creative_workspace",lambda uid:uid==700)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("kind",["wrong_actor","wrong_chat","wrong_reply","expired","revoked","oversize","video","bad_mime"])
async def test_invalid_or_unrelated_upload_never_downloaded(monkeypatch, waiting, kind):
    state=waiting
    options={}
    if kind=="wrong_actor":options["author"]=701
    if kind=="wrong_chat":options["chat"]=701
    if kind=="wrong_reply":options["reply"]=99
    if kind=="oversize":options["size"]=6*1024*1024+1
    if kind=="video":options.update(name="fixture.mp4",mime="video/mp4")
    if kind=="bad_mime":options["mime"]="image/jpeg"
    if kind=="expired":
        flow=(await state.get_data())[intake._KEY]
        await state.update_data({intake._KEY:{**flow,"expires":intake.time()-1}})
    if kind=="revoked":
        monkeypatch.setattr(admin_visual_creatives,"_can_access_creative_workspace",lambda uid:False)
    data = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" if kind=="video" else _png()
    message=_doc(data,**options)
    await admin_visual_creatives.local_intake_document(message,state)
    message.bot.download.assert_not_awaited()
    if kind=="video":
        assert "MP4 пока недоступна" in message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_more_bytes_than_declared_fail_closed_and_cleanup(monkeypatch, waiting):
    state=waiting
    data=_png()
    inbound=_doc(data,size=len(data)-1)
    monkeypatch.setattr(intake,"inspect_owner_supplied_ad_image",lambda *_a,**_k:pytest.fail("oversized data must not be parsed"))
    await admin_visual_creatives.local_intake_document(inbound,state)
    assert "Не удалось подтвердить размер" in inbound.answer.await_args.args[0]
    assert (await state.get_data())[intake._KEY]["stage"]=="await_file"


@pytest.mark.asyncio
async def test_revocation_after_download_drops_receipt(monkeypatch, waiting):
    calls=0
    def allowed(_uid):
        nonlocal calls
        calls+=1
        return calls<=2
    monkeypatch.setattr(admin_visual_creatives,"_can_access_creative_workspace",allowed)
    inbound=_doc(_png())
    await admin_visual_creatives.local_intake_document(inbound,waiting)
    inbound.bot.download.assert_awaited_once()
    inbound.answer.assert_not_awaited()
    assert (await waiting.get_data())[intake._KEY] is None



@pytest.mark.asyncio
async def test_cancel_during_download_prevents_native_parse_and_receipt(monkeypatch, waiting):
    inbound=_doc(_png())
    data=_png()
    async def cancel_while_downloading(_document, *, destination, **_):
        destination.write(data)
        await waiting.update_data({intake._KEY:None})
    inbound.bot.download.side_effect=cancel_while_downloading
    monkeypatch.setattr(intake,"inspect_owner_supplied_ad_image",lambda *_a,**_k:pytest.fail("canceled image must not be decoded"))
    await admin_visual_creatives.local_intake_document(inbound,waiting)
    inbound.bot.download.assert_awaited_once()
    inbound.answer.assert_not_awaited()
    assert (await waiting.get_data())[intake._KEY] is None
