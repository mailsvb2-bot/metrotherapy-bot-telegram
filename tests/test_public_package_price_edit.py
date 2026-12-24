from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from handlers import admin_inline
from handlers.admin_inline_common import AdminCtx
from handlers.admin_tariffs import package_prices
from handlers.admin_tariffs.ui import _tariffs_menu_kb
from services.db import get_db_ro
from services.messenger.package_payment_ui import package_payment_links
from services.metrotherapy_creative_studio import build_metrotherapy_studio_variants
from services.payments.checkout_intent import CheckoutIntentError, sign_checkout_intent, verify_checkout_intent
from services.payments.telegram_stars import (
    build_stars_payload,
    parse_stars_payload,
    record_successful_stars_payment,
    validate_stars_pre_checkout,
)
from services.practice_package_prices import change_price, current_price, recent_price_changes
from services.practice_price_copy import resolve_practice_price_refs

PACKAGE = "practice_start_7"
USER = 780012


@pytest.fixture(autouse=True)
def explicit_prices(monkeypatch):
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_PRICE_PRACTICE_START_7", "1500")


@pytest.mark.asyncio
async def test_admin_click_edit_confirm_and_revocation(monkeypatch):
    actor = SimpleNamespace(id=USER)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=USER, user_id=USER))
    ctx = AdminCtx(uid=USER, roles={"admin"}, is_superadmin=False, allowed_perms={"admin:tariffs"}, staff_kb=None)
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda _uid: ctx)
    monkeypatch.setattr(admin_inline, "safe_answer_callback", AsyncMock())
    monkeypatch.setattr(package_prices, "safe_answer_callback", AsyncMock())
    edit = AsyncMock()
    monkeypatch.setattr(package_prices, "safe_edit_admin", edit)
    msg = SimpleNamespace(from_user=actor, text="3199 1900", answer=AsyncMock())

    async def click(data):
        await admin_inline.admin_gate(SimpleNamespace(data=data, from_user=actor), state)

    concept = f"Тихий вечер. Пакет за [[price:{PACKAGE}:rub]] или [[price:{PACKAGE}:xtr]]"
    old_render = build_metrotherapy_studio_variants(concept)[0]

    menu = _tariffs_menu_kb().inline_keyboard[0][0]
    await click(menu.callback_data)
    pick = edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert pick.callback_data.endswith(PACKAGE)
    await click(pick.callback_data)
    await admin_inline.admin_public_package_price_input(msg, state)
    confirm = msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    old = current_price(PACKAGE)
    assert old.rub == 2499
    ctx = AdminCtx(uid=USER, roles={"admin"}, is_superadmin=False, allowed_perms=set(), staff_kb=None)
    await click(confirm)
    assert current_price(PACKAGE) == old
    ctx = AdminCtx(uid=USER, roles={"admin"}, is_superadmin=False, allowed_perms={"admin:tariffs"}, staff_kb=None)
    await click(confirm)
    assert (current_price(PACKAGE).rub, current_price(PACKAGE).xtr) == (3199, 1900)
    assert "Проверка цен в рекламе" in edit.await_args.args[2]
    assert "Показы и старые макеты автоматически не менялись" in edit.await_args.args[2]
    await click(confirm)
    assert current_price(PACKAGE).revision == 1
    assert f"ID {USER}" in recent_price_changes()[0]

    link = package_payment_links(user_id=USER, platform="vk")[0]
    query = parse_qs(urlsplit(link.url).query)
    assert link.price_rub == 3199 and query["amount_minor"] == ["319900"]
    new_render = build_metrotherapy_studio_variants(concept)[0]
    assert "2499 ₽ или 1500 XTR" in old_render.composition["body"]
    assert "3199 ₽ или 1900 XTR" in new_render.composition["body"]
    assert old_render.generation_id == new_render.generation_id
    assert old_render.variant_id != new_render.variant_id


def test_two_writers_from_same_preview_log_one_change():
    first = current_price(PACKAGE)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda amount: change_price(PACKAGE, expected=first, rub=amount, xtr=1900, changed_by=USER),
            [3100, 3200],
        ))
    assert sorted(results) == [False, True]
    with get_db_ro() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM practice_package_price_history").fetchone()
    assert row["n"] == 1



def test_stale_admin_preview_and_noop_cannot_create_catalog_revision():
    first = current_price(PACKAGE)
    # A repeated confirmation of the displayed price is not a change.
    assert not change_price(PACKAGE, expected=first, rub=first.rub, xtr=first.xtr, changed_by=USER)
    assert current_price(PACKAGE) == first
    with get_db_ro() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM practice_package_price_history").fetchone()["n"] == 0

    # A second admin's preview was obtained before the first admin saved.
    assert change_price(PACKAGE, expected=first, rub=3100, xtr=1900, changed_by=USER)
    winner = current_price(PACKAGE)
    assert winner.revision == first.revision + 1
    assert (winner.rub, winner.xtr) == (3100, 1900)
    assert not change_price(PACKAGE, expected=first, rub=3200, xtr=2000, changed_by=USER + 1)
    assert current_price(PACKAGE) == winner
    with get_db_ro() as conn:
        rows = conn.execute(
            "SELECT revision, price_rub, price_xtr, changed_by FROM practice_package_price_history"
        ).fetchall()
    assert [tuple(row) for row in rows] == [(winner.revision, 3100, 1900, USER)]
    # Only the accepted new price is visible on the next public checkout.
    link = package_payment_links(user_id=USER + 1, platform="vk")[0]
    assert link.price_rub == 3100
    assert parse_qs(urlsplit(link.url).query)["amount_minor"] == ["310000"]


def test_new_links_stars_and_ads_agree_while_already_paid_keeps_its_quote():
    old_payload = build_stars_payload(buyer_user_id=USER, package_id=PACKAGE)
    old_link = package_payment_links(user_id=USER, platform="vk")[0]
    assert change_price(PACKAGE, expected=current_price(PACKAGE), rub=3199, xtr=1900, changed_by=USER)
    assert parse_stars_payload(build_stars_payload(buyer_user_id=USER, package_id=PACKAGE)).amount_xtr == 1900
    assert validate_stars_pre_checkout(payload=old_payload, user_id=USER, currency="XTR", total_amount=1500)
    assert record_successful_stars_payment(
        user_id=USER, payload=old_payload, total_amount=1500, currency="XTR", telegram_charge_id="old-quote-780012"
    ).completed

    for platform in ("vk", "max"):
        link = package_payment_links(user_id=USER, platform=platform)[0]
        query = parse_qs(urlsplit(link.url).query)
        assert link.price_rub == 3199 and query["amount_minor"] == ["319900"]
        verified = verify_checkout_intent(
            query["intent"][0], expected_user_id=USER, expected_package_id=PACKAGE,
            expected_source=platform, expected_amount_minor=319900,
        )
        assert verified["amount_minor"] == 319900
    web = sign_checkout_intent(user_id=USER, package_id=PACKAGE, source="web")
    assert verify_checkout_intent(
        web, expected_user_id=USER, expected_package_id=PACKAGE, expected_source="web"
    )["amount_minor"] == 319900
    with pytest.raises(CheckoutIntentError, match="amount_minor_mismatch"):
        verify_checkout_intent(
            parse_qs(urlsplit(old_link.url).query)["intent"][0],
            expected_user_id=USER, expected_package_id=PACKAGE, expected_source="vk",
        )
    body, visual = resolve_practice_price_refs(f"[[price:{PACKAGE}:rub]] / [[price:{PACKAGE}:xtr]]")
    assert body == "3199 ₽ / 1900 XTR"
    assert visual == "Стартовый пакет / Стартовый пакет"
