"""Stateless, private, display-only campaign configuration preview.

The existing Growth Autopilot owns the admin route. This module deliberately
never imports a provider transport, campaign gateway, or write adapter.
"""
from __future__ import annotations

import asyncio
import re
import sqlite3
from typing import Any

from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit_report

PREFIX = "admin:growth:autopilot:adcfg"
_COUNTRIES = {
    "RU": "Россия", "BY": "Беларусь", "KZ": "Казахстан", "AM": "Армения",
    "KG": "Кыргызстан", "UZ": "Узбекистан", "AZ": "Азербайджан", "GE": "Грузия",
    "TR": "Турция", "DE": "Германия", "NL": "Нидерланды", "US": "США",
}
_PROVIDERS = {"y": ("yandex_direct", "Яндекс Директ"),
              "v": ("vk_ads", "VK Реклама"), "t": ("telegram_ads", "Telegram Ads")}
_PLACEMENTS = {
    "s": ("yandex_search", "Поиск Яндекса"), "n": ("yandex_network", "РСЯ"),
    "m": ("max", "MAX"), "v": ("vk", "ВКонтакте"), "t": ("telegram", "Telegram"),
    "o": ("ok", "Одноклассники"), "z": ("dzen", "Дзен"), "e": ("external", "Внешние площадки"),
    "a": ("auto", "Автоматический выбор разрешённых площадок"),
}
_DESTINATIONS = {
    "t": ("telegram", "Бот Telegram"), "v": ("vk", "Бот ВКонтакте"), "m": ("max", "Бот MAX"),
    "c": ("messenger_choice", "Выбор мессенджера пользователем"), "w": ("website", "Сайт Метротерапии"),
}
_NOTICE = (
    "Демонстрационная конфигурация. Не создаёт кампанию, заявку, рекламу и не расходует бюджет. "
    "Выбор страны не меняет юрисдикцию рекламодателя или страну рекламного кабинета."
)


def menu_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="📣 Макет запуска рекламы · площадки", callback_data=PREFIX)


def _button(text: str, *parts: str) -> InlineKeyboardButton:
    callback = ":".join((PREFIX, *parts))
    if len(callback.encode()) > 64:
        raise ValueError("ad_configuration_callback_too_long")
    return InlineKeyboardButton(text=text, callback_data=callback)


def _screen(text: str, rows: list[list[InlineKeyboardButton]], *back: str) -> tuple[str, InlineKeyboardMarkup]:
    if back:
        rows.append([_button("⬅️ Предыдущий шаг", *back)])
    rows.append([InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data="admin:growth:autopilot:campaigns")])
    return text + "\n\n" + _NOTICE, InlineKeyboardMarkup(inline_keyboard=rows)


def _allowed_placement_codes(capabilities: tuple[Any, ...], provider: str) -> tuple[str, ...]:
    # The catalog, not this presentation layer, is the source of provider /
    # placement pairs. Include blocked inventory so the limitation is visible.
    names = {c.placement for c in capabilities if c.provider == provider}
    return tuple(code for code, (name, _) in _PLACEMENTS.items() if name in names) + ("a",)


def _placement_label(code: str, capability: Any | None) -> str:
    name = _PLACEMENTS[code][1]
    if capability is None:
        return name
    if capability.country == "RU" and (capability.provider == "telegram_ads" or capability.placement == "telegram"):
        return f"{name} · запрещено для РФ"
    if capability.availability_reason == "direct_network_drafts_disabled":
        return f"{name} · отключено настройкой"
    if capability.placement == "max" and not capability.create_supported:
        return f"{name} · API не подтверждён"
    if not capability.contract_verified or not capability.create_supported:
        return f"{name} · недоступно через API"
    return f"{name} · контракт API; запуск не проверен"


def _destination_contract(capability: Any, destination: str) -> bool:
    if destination in {"telegram", "vk", "max"}:
        # A generic bot-destination capability can establish only an API
        # contract; never platform-specific account/URL/legal readiness.
        return bool(capability.bot_destination_supported)
    return bool(capability.website_destination_supported)


def _yes(value: bool) -> str:
    return "подтверждён" if value else "не подтверждён"


def _render_preview(country: str, provider_code: str, placement_code: str, destination_code: str,
                    capabilities: tuple[Any, ...]) -> str:
    provider, provider_label = _PROVIDERS[provider_code]
    placement, placement_label = _PLACEMENTS[placement_code]
    destination, destination_label = _DESTINATIONS[destination_code]
    lines = [
        "📣 Макет запуска рекламной кампании",
        f"Страна показа: {_COUNTRIES[country]} ({country})",
        f"Выбранная конфигурация:\n{provider_label} → {placement_label} → {destination_label}",
        "Место показа рекламы и конечный мессенджер — разные параметры.",
        "Реальное исполнение: ЗАБЛОКИРОВАНО в демонстрационном интерфейсе.",
    ]
    if country == "RU" and (provider == "telegram_ads" or placement == "telegram"):
        lines.append("Рекламное размещение в Telegram для РФ запрещено. Выбор страны не обходит это ограничение.")
    if provider == "telegram_ads":
        lines.append("Telegram Ads отключён. В других странах требуется отдельная проверка политики и официального API.")
    if placement == "auto":
        candidates = [
            c for c in capabilities if c.provider == provider and c.contract_verified and c.create_supported
            and _destination_contract(c, destination)
            and not (country == "RU" and (c.provider == "telegram_ads" or c.placement == "telegram"))
        ]
        names = {name: label for name, label in _PLACEMENTS.values()}
        lines.append("Кандидаты по контракту API: " + (", ".join(names[c.placement] for c in candidates) if candidates else "нет"))
        lines.append("Разрешённых к фактическому запуску площадок не подтверждено: нужны проверка политики, кабинета и доступности.")
    else:
        matching = [c for c in capabilities if c.provider == provider and c.placement == placement]
        if len(matching) != 1:
            raise ValueError("ambiguous_placement_contract")
        capability = matching[0]
        lines.extend([
            f"Контракт API: {_yes(capability.contract_verified)}.",
            f"Создание по API: {_yes(capability.create_supported)}; чтение: {_yes(capability.read_supported)}.",
            f"Изображения: {_yes(capability.image_supported)}; видео: {_yes(capability.video_supported)}.",
            f"Управление бюджетом: {_yes(capability.budget_management_supported)}.",
            f"Формат выбранного назначения (общий контракт): {_yes(_destination_contract(capability, destination))}.",
            f"Поддержка через рекламный кабинет (по сведениям провайдера, не вашего аккаунта): {_yes(capability.cabinet_supported)}.",
            f"Фактическая доступность в подключённом кабинете: {_yes(capability.account_availability_verified)}.",
            "Индивидуальные конверсии наружу не отправляются.",
        ])
        if capability.availability_reason == "direct_network_drafts_disabled":
            lines.append("РСЯ: создание выключенных черновиков отключено текущей настройкой.")
        if placement == "max" and not capability.create_supported:
            lines.append("MAX: наличие размещения в кабинете не доказывает доступность отдельного API. Автоматическое создание и статистика MAX не подтверждены.")
    if destination in {"telegram", "vk", "max"}:
        lines.append("Прямое направление в бот требует отдельной проверки URL, формата объявления, правил провайдера и законодательства.")
    lines.append("Решение о правовой допустимости и разрешение расходования бюджета не получены.")
    return "\n".join(lines)


def _build(data: str, *, uid: int) -> tuple[str, InlineKeyboardMarkup]:
    from services.growth_autopilot import _require_provider_report
    from services.growth_provider_capabilities import list_placement_capabilities

    owner = _require_provider_report(uid)
    if data == PREFIX:
        rows = []
        countries = list(_COUNTRIES.items())
        for i in range(0, len(countries), 2):
            rows.append([_button(f"{label} · {country}", "country", country) for country, label in countries[i:i+2]])
        result = _screen("📣 Макет запуска рекламной кампании\nВыберите страну показа. Доступны указанные страны для демонстрации; для иной страны конфигурация не подтверждена.", rows)
    else:
        parts = data.removeprefix(PREFIX + ":").split(":")
        step, *selected = parts
        expected = {"country": 1, "provider": 2, "placement": 3, "view": 4}
        if (len(data.encode()) > 64 or step not in expected or len(selected) != expected[step]
                or selected[0] not in _COUNTRIES):
            raise ValueError("invalid_ad_configuration")
        country = selected[0]
        if step == "country":
            rows = [[_button(
                label + (" — отключено для РФ" if key == "t" and country == "RU" else
                         " — отключено" if key == "t" else ""),
                "provider", country, key,
            )] for key, (_, label) in _PROVIDERS.items()]
            result = _screen(f"Страна: {_COUNTRIES[country]} ({country})\nВыберите рекламную систему.", rows, "root")
        else:
            provider_code = selected[1]
            if provider_code not in _PROVIDERS:
                raise ValueError("invalid_ad_provider")
            provider, provider_label = _PROVIDERS[provider_code]
            capabilities = list_placement_capabilities(country)
            allowed = _allowed_placement_codes(capabilities, provider)
            if step == "provider":
                by_placement = {c.placement: c for c in capabilities if c.provider == provider}
                rows = [[_button(_placement_label(key, by_placement.get(_PLACEMENTS[key][0])),
                                 "placement", country, provider_code, key)] for key in allowed]
                result = _screen(f"{provider_label} · {_COUNTRIES[country]}\nВыберите место размещения рекламы, а не мессенджер назначения.", rows,
                                 "country", country)
            else:
                placement_code = selected[2]
                if placement_code not in allowed:
                    raise ValueError("invalid_ad_placement")
                if step == "placement":
                    rows = [[_button(label, "view", country, provider_code, placement_code, key)]
                            for key, (_, label) in _DESTINATIONS.items()]
                    result = _screen(f"{provider_label} → {_PLACEMENTS[placement_code][1]}\nКуда направлять пользователей?", rows,
                                     "provider", country, provider_code)
                else:
                    destination_code = selected[3]
                    if destination_code not in _DESTINATIONS:
                        raise ValueError("invalid_ad_destination")
                    result = _screen(_render_preview(country, provider_code, placement_code, destination_code, capabilities),
                                     [[_button("Выбрать заново", "root")]], "placement", country, provider_code, placement_code)
    if _require_provider_report(uid) != owner:
        raise PermissionError("Права изменились во время проверки.")
    return result


async def run(cb: CallbackQuery, ctx: AdminCtx) -> bool:
    data = str(getattr(cb, "data", "") or "")
    if getattr(getattr(getattr(cb, "message", None), "chat", None), "type", None) != "private":
        await safe_answer_callback(cb, "Конфигурация рекламы доступна только в личном чате.", show_alert=True)
        return True
    if getattr(getattr(cb, "from_user", None), "id", None) != ctx.uid:
        await safe_answer_callback(cb, "Нет доступа к конфигурации.", show_alert=True)
        return True
    if data == PREFIX + ":root":
        data = PREFIX
    try:
        # Only exact internal syntax; arbitrary strings never become provider
        # names, destination URLs, scripts, or mutation requests.
        if data != PREFIX and not re.fullmatch(re.escape(PREFIX) + r":[a-z]+:[A-Z]{2}(?::[a-z]){0,3}", data):
            raise ValueError("invalid_ad_configuration")
        text, keyboard = await asyncio.to_thread(_build, data, uid=ctx.uid)
    except PermissionError:
        await safe_answer_callback(cb, "Нет доступа к конфигурации.", show_alert=True)
        return True
    except (ValueError, sqlite3.Error, OSError):
        await safe_answer_callback(cb, "Конфигурация не подтверждена. Начните выбор заново.", show_alert=True)
        return True
    await safe_edit_report(cb, text, reply_markup=keyboard)
    return True
