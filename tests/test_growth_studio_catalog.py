from __future__ import annotations

import re
import sqlite3

import pytest

from handlers import admin
from services import admin_creative_planning as planning
from services.admin_ad_links import create_ad_link
from services.db import db, tx
from test_admin_creative_planning import ACTOR, IDEA, _message, _native_ingress, creative_owner  # noqa:F401
from test_admin_shared_growth_budget import _native


def _create_experiment(number: int):
    idea = f"{IDEA} Вариант идеи {number}."
    preview = planning.execute_local_creative_command(ACTOR, "/creative_concepts image " + idea)
    variant = re.search(r"mtv_[a-f0-9]{20}", preview).group()
    return planning.create_studio_variant_link(ACTOR, f"image {variant} organic telegram {idea}")


@pytest.mark.asyncio
async def test_registered_experiment_catalog_reopens_older_exact_report_all_messengers(creative_owner):
    links = [_create_experiment(i) for i in range(12)]
    experiments = {link["experiment_id"] for link in links}
    legacy = "mtexp_" + "f" * 20
    create_ad_link("organic", campaign=legacy, creative="mtv_" + "1" * 20)
    command = "/adfunding experiments"
    seen = set()
    for page in range(10):
        message = _message(command)
        message.from_user.is_bot = False
        await admin.ad_funding_cmd(message)
        assert message.answer.await_count, "Owner cannot reopen the registered local experiments"
        text = "\n".join(call.args[0] for call in message.answer.await_args_list)
        assert "Локальные эксперименты" in text
        found = set(re.findall(r"/adfunding experiment (mtexp_[a-f0-9]{20}) all 24 0", text))
        assert not found.intersection(seen)
        seen.update(found)
        for platform, external in (("vk", ACTOR+101), ("max", ACTOR+102)):
            assert _native_ingress(platform, external, command, f"studio-catalog-{platform}-{page}") == text
            assert _native(platform, external, command, group=True) is None
        next_command = re.search(r"Далее: (/adfunding experiments [1-9][0-9]{0,17})", text)
        if not next_command:
            break
        command = next_command.group(1)
    else:
        pytest.fail("unbounded experiment catalog")
    assert seen == experiments and legacy not in seen
    oldest = links[0]
    command = f"/adfunding experiment {oldest['experiment_id']} all 24 0"
    msg = _message(command)
    msg.from_user.is_bot = False
    await admin.ad_funding_cmd(msg)
    text = "\n".join(call.args[0] for call in msg.answer.await_args_list)
    assert oldest["variant_id"] in text and f"ссылка #{oldest['link_id']}" in text
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_ad_links").fetchone()[0] == 13
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_requests").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_experiment_catalog_does_not_promote_corrupt_registration_or_bypass_permissions(creative_owner):
    row = _create_experiment(99)
    with db() as conn, tx(conn):
        conn.execute("UPDATE admin_ad_links SET request_digest=? WHERE id=?", ("b"*64, row["link_id"]))
    message = _message("/adfunding experiments")
    message.from_user.is_bot = False
    await admin.ad_funding_cmd(message)
    assert message.answer.await_count
    text = "\n".join(call.args[0] for call in message.answer.await_args_list)
    assert "не подтверждены" in text and f"/adfunding experiment {row['experiment_id']}" not in text
    from services.admin_permissions import set_perm
    set_perm(ACTOR, "admin:adlinks", False)
    denied = _message("/adfunding experiments")
    denied.from_user.is_bot = False
    await admin.ad_funding_cmd(denied)
    if denied.answer.await_count:
        assert row["experiment_id"] not in "\n".join(call.args[0] for call in denied.answer.await_args_list)


@pytest.mark.asyncio
async def test_catalog_callback_keyset_and_stale_owner_delivery(creative_owner, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from handlers.admin_inline_common import AdminCtx
    from handlers.admin_reports import growth_autopilot as ui
    from services import growth_conversion_runtime_report as reports

    original = [_create_experiment(i+100) for i in range(10)]
    ctx = AdminCtx(uid=ACTOR, roles={"admin"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot", "admin:adlinks"})
    def callback(data, group=False):
        return SimpleNamespace(data=data, from_user=SimpleNamespace(id=ACTOR, is_bot=False),
                               message=SimpleNamespace(chat=SimpleNamespace(id=ACTOR, type="group" if group else "private")))
    captured, alert = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", captured)
    monkeypatch.setattr(ui, "safe_answer_callback", alert)
    home = ui._kb("week")
    assert any(b.callback_data == "admin:growth:autopilot:studio-catalog:0" for r in home.inline_keyboard for b in r)
    assert await ui.run(callback("admin:growth:autopilot:studio-catalog:0"), None, ctx, None)
    first = captured.await_args.args[1]
    ids = set(re.findall(r"/adfunding experiment (mtexp_[a-f0-9]{20}) all 24 0", first))
    assert len(ids) == 8
    markup = captured.await_args.kwargs["reply_markup"]
    next_button = next(b for r in markup.inline_keyboard for b in r if b.text == "Далее →")
    assert len(next_button.callback_data.encode()) <= 64
    newer = _create_experiment(500)
    await ui.run(callback(next_button.callback_data), None, ctx, None)
    second = captured.await_args.args[1]
    next_ids = set(re.findall(r"/adfunding experiment (mtexp_[a-f0-9]{20}) all 24 0", second))
    assert not ids.intersection(next_ids)
    assert ids | next_ids == {row["experiment_id"] for row in original}
    assert newer["experiment_id"] not in second
    assert "К началу" in second
    previous = captured.await_count
    await ui.run(callback("admin:growth:autopilot:studio-catalog:0", group=True), None, ctx, None)
    assert captured.await_count == previous and alert.await_count == 1

    # An unlinked/inactive native recipient must not receive the report built
    # for the previously verified owner while the canonical read was running.
    actual = reports.build_studio_experiment_catalog
    def detach_after_read(**kwargs):
        result = actual(**kwargs)
        with db() as conn, tx(conn):
            conn.execute("DELETE FROM account_channel_identities WHERE platform='vk' AND external_user_id=?", (str(ACTOR+101),))
        return result
    monkeypatch.setattr(reports, "build_studio_experiment_catalog", detach_after_read)
    assert _native("vk", ACTOR+101, "/adfunding experiments") is None
    monkeypatch.setattr(reports, "build_studio_experiment_catalog", actual)
    assert _native("max", ACTOR+999, "/adfunding experiments") is None
    assert _native("max", ACTOR+102, "/adfunding experiments") is not None

    # The Telegram private recipient is verified against the actual signed
    # account binding, including immediately before presentation.
    def revoke_after_read(**kwargs):
        result = actual(**kwargs)
        with db() as conn, tx(conn):
            conn.execute("DELETE FROM account_channel_identities WHERE platform='telegram' AND external_user_id=?", (str(ACTOR),))
        return result
    monkeypatch.setattr(reports, "build_studio_experiment_catalog", revoke_after_read)
    message = _message("/adfunding experiments")
    await admin.ad_funding_cmd(message)
    assert not message.answer.await_count


@pytest.mark.asyncio
@pytest.mark.parametrize("error_factory", [ValueError, PermissionError, OSError, sqlite3.OperationalError, RuntimeError])
async def test_catalog_read_failure_boundary(creative_owner, monkeypatch, error_factory):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from handlers.admin_inline_common import AdminCtx
    from handlers.admin_reports import growth_autopilot as ui
    from services import growth_conversion_runtime_report as reports

    def broken_catalog(**kwargs):
        raise error_factory("synthetic read failure")

    monkeypatch.setattr(reports, "build_studio_experiment_catalog", broken_catalog)
    message = _message("/adfunding experiments")
    message.from_user.is_bot = False
    ctx = AdminCtx(uid=ACTOR, roles={"admin"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot", "admin:adlinks"})
    cb = SimpleNamespace(data="admin:growth:autopilot:studio-catalog:0",
                         from_user=SimpleNamespace(id=ACTOR, is_bot=False),
                         message=SimpleNamespace(chat=SimpleNamespace(id=ACTOR, type="private")))
    captured, alert = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", captured)
    monkeypatch.setattr(ui, "safe_answer_callback", alert)
    if error_factory is RuntimeError:
        with pytest.raises(RuntimeError, match="synthetic read failure"):
            await admin.ad_funding_cmd(message)
        with pytest.raises(RuntimeError, match="synthetic read failure"):
            await ui.run(cb, None, ctx, None)
        message.answer.assert_not_awaited()
        alert.assert_not_awaited()
    else:
        await admin.ad_funding_cmd(message)
        message.answer.assert_awaited_once_with("Данные недоступны, никаких изменений.")
        assert await ui.run(cb, None, ctx, None)
        alert.assert_awaited_once_with(cb, "Данные недоступны, никаких изменений.", show_alert=True)
    captured.assert_not_awaited()
