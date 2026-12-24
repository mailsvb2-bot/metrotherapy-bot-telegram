from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from handlers.admin_reports import growth_autopilot as ui
from services import growth_autopilot, growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.growth_conversion_runtime_report import build_local_creative_review
from services.growth_creative_diagnostics import format_local_creative_review
from services.roles import grant_role, revoke_role

MARKETER = 876021


def _choices(campaign: str, creative: str, platform: str, *, total: int, starts: int, uid: int, mature: bool = True):
    link = create_ad_link("yandex_direct", campaign=campaign, creative=creative)
    tokens = []
    for index in range(total):
        token = growth.issue_measurement_ticket(link["payload"], platform=platform)
        assert token
        if index < starts:
            assert growth.redeem_measurement_ticket(uid+index, platform=platform, token=token)
        tokens.append(token)
    if mature:
        old = (datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
        with db() as conn:
            conn.execute("UPDATE events SET created_at=? WHERE name='messenger_choice' AND meta LIKE ?",
                         (old, f'%"{creative}"%'))
    return tokens


def test_real_qualified_comparison_keeps_messengers_distinct_and_withdrawals_removed():
    grant_role(MARKETER, "marketing")
    secret = _choices("comparison", "strong_variant", "telegram", total=20, starts=20, uid=877000)[0]
    _choices("comparison", "weak_variant", "telegram", total=20, starts=1, uid=878000)
    _choices("comparison", "other_variant", "vk", total=20, starts=20, uid=879000)
    _choices("comparison", "recent_variant", "telegram", total=20, starts=20, uid=880000, mature=False)
    text, more = build_local_creative_review("all", staff_id=MARKETER)
    assert more and "comparison / telegram" in text
    assert "«strong_variant» и «weak_variant»" in text
    assert "Проверить переход /start" in text
    assert "Проверить доставку демо" in text
    assert "other_variant" not in text and "recent_variant" not in text
    assert secret not in text and "877000" not in text and "не случайный A/B-тест" in text
    next_page, more = build_local_creative_review("all", staff_id=MARKETER, page=1)
    assert not more and "comparison / vk" in next_page and "other_variant" in next_page
    assert "для сравнения нужна пара" in next_page and "strong_variant" not in next_page
    growth.record_measured_start_safe(877000, platform="telegram", payload="acq_none")
    text, _ = build_local_creative_review("all", staff_id=MARKETER)
    assert "выбор 19; вход 19" in text and "наблюдаемый разрыв" not in text
    assert "для сравнения нужна пара" in text
    revoke_role(MARKETER, "marketing")
    with pytest.raises(PermissionError):
        build_local_creative_review("all", staff_id=MARKETER)


def _row(creative: str, choices: int, starts: int, *, demo: int = 0, tariff: int = 0, paid: int = 0, platform: str = "telegram"):
    return {"source":"yandex_direct", "campaign":"trial", "creative":creative, "platform":platform,
            "mature_choices":choices, "mature_starts":starts, "mature_demo_ack":demo, "mature_tariff_open":tariff, "mature_paid":paid, "mature_paid_yookassa":paid, "mature_paid_stars":0}


def test_paginates_bounded_variants_and_never_ranks_many_or_unknown():
    rows = [_row(str(index), 20, 20-index, demo=1, paid=1) for index in range(7)]
    rows.append(_row("unknown", 40, 40))
    summary = {"complete":True, "items":rows}
    first, more = format_local_creative_review(summary, period="all", page=0)
    second, more2 = format_local_creative_review(summary, period="all", page=1)
    assert more and not more2 and first.count("• ") == 4 and second.count("• ") == 3
    assert "не случайный A/B-тест" in first and "наблюдаемый разрыв" not in first
    assert "unknown" not in second
    with pytest.raises(ValueError, match="Страница изменилась"):
        format_local_creative_review(summary, period="all", page=2)
    with pytest.raises(ValueError, match="Некорректная страница"):
        format_local_creative_review(summary, period="all", page=-1)


@pytest.mark.parametrize("summary", [
    {"complete":False, "items":[_row("secret", 20, 20)]},
    {"complete":True, "items":[_row("secret", 20, 21)]},
    {"complete":True, "items":[_row("secret", 20, 5, paid=6)]},
    {"complete":True, "items":[dict(_row("secret", 20, 15), mature_starts="15")]},
])
def test_review_fails_closed_on_missing_or_inconsistent_evidence(summary):
    text, more = format_local_creative_review(summary, period="week", page=0)
    assert not more and ("заблокированы" in text or "заблокировано" in text)
    assert "secret" not in text


def test_even_no_mature_data_is_not_zero_effectiveness_and_checks_permissions(monkeypatch):
    grant_role(MARKETER, "marketing")
    text, more = build_local_creative_review("all", staff_id=MARKETER)
    assert not more and "не доказательство нулевой эффективности" in text
    with pytest.raises(ValueError, match="Некорректный период"):
        build_local_creative_review("tomorrow", staff_id=MARKETER)
    original = growth_autopilot._verified_acquisition_snapshot

    def revoked(period):
        result = original(period)
        revoke_role(MARKETER, "marketing")
        return result

    monkeypatch.setattr(growth_autopilot, "_verified_acquisition_snapshot", revoked)
    with pytest.raises(PermissionError):
        build_local_creative_review("all", staff_id=MARKETER)


def test_separate_paid_visit_and_start_denominators_and_zero_denominator():
    summary = {"complete":True, "items":[_row("a", 30, 30, demo=1, tariff=0, paid=25), _row("b", 30, 30, demo=2, tariff=1, paid=0)]}
    text, _ = format_local_creative_review(summary, period="month", page=0)
    assert "Проверить доступность тарифа" in text
    assert "Вход/выбор: наблюдаемые интервалы пересекаются" in text
    assert "Оплата/выбор: наблюдаемый разрыв" in text
    zero, _ = format_local_creative_review({"complete":True, "items":[_row("zero", 20, 0)]}, period="week", page=0)
    assert "нет знаменателя" in zero and "Проверить переход /start" in zero


@pytest.mark.asyncio
async def test_real_private_owner_ui_navigation_and_denial(monkeypatch):
    grant_role(MARKETER, "marketing")
    _choices("ui_creative", "one", "max", total=1, starts=1, uid=881001)
    _choices("ui_creative", "two", "vk", total=1, starts=1, uid=881002)
    button = next(b for row in ui._conversion_kb("all").inline_keyboard for b in row if "creativereview" in b.callback_data)
    cb = SimpleNamespace(data=button.callback_data, message=SimpleNamespace(chat=SimpleNamespace(type="private")),
                         from_user=SimpleNamespace(id=MARKETER))
    ctx = SimpleNamespace(uid=MARKETER, allowed_perms={"admin:visual:creative"})
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(ui, "safe_answer_callback", answer)
    assert await ui.run(cb, None, ctx, None)
    text = edit.call_args.args[1]
    markup = edit.call_args.kwargs["reply_markup"]
    assert "ui_creative / max" in text
    assert any(b.callback_data == "admin:visual:creative" for row in markup.inline_keyboard for b in row)
    assert all(len(b.callback_data.encode()) <= 64 for row in markup.inline_keyboard for b in row)
    next_button = next(b for row in markup.inline_keyboard for b in row if b.text == "Далее →")
    cb.data = next_button.callback_data
    assert await ui.run(cb, None, ctx, None)
    assert "ui_creative / vk" in edit.call_args.args[1]
    cb.message.chat.type = "group"
    assert await ui.run(cb, None, ctx, None)
    assert "личном чате" in answer.call_args.args[1]
    assert edit.call_count == 2
    cb.message.chat.type = "private"
    cb.from_user.id = MARKETER+1
    assert await ui.run(cb, None, ctx, None)
    assert edit.call_count == 2
    cb.from_user.id = MARKETER
    cb.data = "admin:growth:autopilot:creativereview:forged:0"
    assert await ui.run(cb, None, ctx, None)
    assert "Некорректная" in answer.call_args.args[1]
    cb.data = button.callback_data
    revoke_role(MARKETER, "marketing")
    assert await ui.run(cb, None, ctx, None)
    assert "Нет доступа" in answer.call_args.args[1]
    assert edit.call_count == 2


def test_reverse_observation_and_plain_text_legacy_labels():
    report, _ = format_local_creative_review({"complete":True, "items":[
        _row("<a>", 30, 30, paid=0), _row("b&", 30, 30, paid=25),
    ]}, period="week", page=0)
    assert "«b＆» и «‹a›»" in report and "<a>" not in report and "b&" not in report


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [
    (OSError("private diagnostics"), "Не удалось прочитать"),
    (RuntimeError("private diagnostics"), "временно недоступен"),
    (ValueError("Страница изменилась"), "Страница изменилась"),
])
async def test_ui_read_failure_is_not_published_as_a_report(monkeypatch, error, expected):
    from services import growth_conversion_runtime_report

    def unavailable(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(growth_conversion_runtime_report, "build_local_creative_review", unavailable)
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(ui, "safe_answer_callback", answer)
    cb = SimpleNamespace(data="admin:growth:autopilot:creativereview:week:0",
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")),
                         from_user=SimpleNamespace(id=MARKETER))
    assert await ui.run(cb, None, SimpleNamespace(uid=MARKETER), None)
    assert expected in answer.call_args.args[1] and "private diagnostics" not in answer.call_args.args[1]
    edit.assert_not_awaited()
