from __future__ import annotations

import json
from typing import Any

from keyboards.inline import (
    kb_after_post_actions,
    kb_delivery_channel_select,
    kb_delivery_channel_slots,
    kb_demo_kind,
    kb_full_access_menu,
    kb_main,
    kb_mood_done,
    kb_mood_scale,
    kb_practice_rhythm,
    kb_ref_bonus_actions,
    kb_sales_offer,
    kb_settings_locked,
    kb_settings_menu,
    kb_state_period_menu,
    kb_state_rate_scale,
)
from runtime.telegram_button_parity import canonical_button_command, vk_keyboard_from_telegram
from services.messenger.menu_contract import CONTEXT_ACTIONS, MAIN_MENU_ACTIONS, main_menu_commands
from services.messenger.package_payment_ui import extract_labeled_urls

BACK_LABEL = "⬅️ Назад"
MENU_LABEL = "⬅️ Меню"
HOME_LABEL = "🏠 Меню"
MAIN_MENU_LABEL = "⬅️ Главное меню"
MENU_COMMAND = "start"
VK_MAX_BUTTONS_PER_ROW = 5
VK_MAX_BUTTON_ROWS = 6
VK_MAX_BUTTON_PAYLOAD_CHARS = 255
# VK rejects oversized inline callback keyboards, but regular text keyboards can
# carry the full Telegram-like score surface. Keep every -10..+10 button visible.
VK_SCORE_BUTTON_VALUES = tuple(range(-10, 11))
VK_MAX_INLINE_SCORE_BUTTONS = 10
VK_MAX_TEXT_SCORE_BUTTONS = len(VK_SCORE_BUTTON_VALUES) + 2


def _button(label: str, command: str, color: str = "secondary") -> dict[str, Any]:
    return {
        "action": {
            "type": "text",
            "label": label,
            "payload": json.dumps({"command": command}, ensure_ascii=False),
        },
        "color": color,
    }


def _open_link_button(label: str, url: str) -> dict[str, Any]:
    # VK validates open_link payload length separately from the actual link.
    # The long payment URL belongs in `link`; keep payload tiny and deterministic.
    payload = json.dumps({"command": "open_link"}, ensure_ascii=False)
    if len(payload) > VK_MAX_BUTTON_PAYLOAD_CHARS:  # pragma: no cover - constant guard
        raise ValueError("VK open_link payload exceeds provider limit")
    # VK rejects `color` on open_link buttons with error_code=911.
    # Keep colors only on text/callback buttons; link buttons are action-only.
    return {
        "action": {
            "type": "open_link",
            "label": str(label or "Открыть")[:40],
            "link": str(url or ""),
            "payload": payload,
        },
    }


def _keyboard(rows: list[list[dict[str, Any]]], *, inline: bool = False, one_time: bool | None = None) -> str:
    if one_time is None:
        # VK regular keyboards live at the bottom of the chat. Keep them one-time
        # so score/settings panels do not stick and hide fresh messages.
        one_time = not inline
    return json.dumps({"one_time": bool(one_time), "inline": bool(inline), "buttons": rows}, ensure_ascii=False, separators=(",", ":"))


def _score_label(value: int) -> str:
    return f"{int(value):+d}" if int(value) != 0 else "0"


def _chunks(items: list[dict[str, Any]], size: int) -> list[list[dict[str, Any]]]:
    return [items[index : index + size] for index in range(0, len(items), size)]


def button_command(button: Any) -> str:
    if not isinstance(button, dict):
        return ""
    action = button.get("action") or {}
    payload = action.get("payload")
    if isinstance(payload, str) and payload.strip():
        try:
            decoded = json.loads(payload)
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, dict):
            command = decoded.get("command") or decoded.get("cmd") or decoded.get("action")
            if isinstance(command, str) and command.strip():
                return command.strip()
    label = str(action.get("label") or "").strip().casefold().replace("ё", "е")
    aliases = {a.title.casefold().replace("ё", "е"): a.command for a in MAIN_MENU_ACTIONS + CONTEXT_ACTIONS}
    aliases.update({
        BACK_LABEL.casefold().replace("ё", "е"): MENU_COMMAND,
        MENU_LABEL.casefold().replace("ё", "е"): MENU_COMMAND,
        HOME_LABEL.casefold().replace("ё", "е"): MENU_COMMAND,
        MAIN_MENU_LABEL.casefold().replace("ё", "е"): MENU_COMMAND,
        "⬅️ меню": MENU_COMMAND,
        "⬅️ назад": MENU_COMMAND,
        "назад": MENU_COMMAND,
    })
    return aliases.get(label, "")


def telegram_main_parity_keyboard_json(keyboard_json: str) -> str:
    try:
        keyboard = json.loads(keyboard_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return keyboard_json
    if not isinstance(keyboard, dict) or not isinstance(keyboard.get("buttons"), list):
        return keyboard_json

    row_commands: list[tuple[list[Any], set[str]]] = []
    all_commands: set[str] = set()
    for row in keyboard["buttons"]:
        if not isinstance(row, list):
            row_commands.append((row, set()))
            continue
        commands = {button_command(button) for button in row}
        commands.discard("")
        all_commands.update(commands)
        row_commands.append((row, commands))

    if not set(main_menu_commands()).issubset(all_commands):
        return keyboard_json
    context_commands = {action.command for action in CONTEXT_ACTIONS}
    if not context_commands.intersection(all_commands):
        return keyboard_json
    normalized = dict(keyboard)
    normalized["buttons"] = [
        row
        for row, commands in row_commands
        if not commands or not commands.issubset(context_commands)
    ]
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))


def _snapshot(snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    return snapshot or {"identities": [], "morning_channel": None, "evening_channel": None}


def _looks_like_main_menu_text(text: str) -> bool:
    raw = str(text or "")
    head = raw.lstrip()[:700]
    compact = raw.casefold().replace("ё", "е")
    return "Главное меню" in head and (
        "выберите маршрут" in compact or "попробовать бесплатно" in compact or "полный маршрут" in compact
    )


def vk_funding_cabinet_keyboard_json(links: tuple[tuple[str, str], ...]) -> str:
    """Staff-only navigation buttons, never consumer checkout actions."""
    return _keyboard([[_open_link_button(label, url)] for label, url in links], inline=True) if links else vk_clear_keyboard_json()


def vk_payment_keyboard_json(text: str) -> str | None:
    rows = [[_open_link_button(label, url)] for label, url in extract_labeled_urls(text)]
    if not rows:
        return None
    rows.append([_button(BACK_LABEL, MENU_COMMAND, "secondary")])
    return _keyboard(rows, inline=True)


def prepare_vk_keyboard_json(keyboard_json: str, *, external_user_id: str, text: str) -> str:
    _ = external_user_id
    payment_keyboard = vk_payment_keyboard_json(text)
    if payment_keyboard is not None:
        return payment_keyboard
    if str(text or "").lstrip().startswith("🎁 Кому подарить"):
        return _keyboard([[_button(BACK_LABEL, MENU_COMMAND, "secondary")]])
    stripped = str(text or "").lstrip()
    if stripped.startswith("🕒 Ритм практик") or stripped.startswith("✅ Ритм обновлён"):
        return vk_practice_rhythm_keyboard_json()
    if stripped.startswith("🔐 Полный маршрут"):
        return full_route_keyboard_json()
    return telegram_main_parity_keyboard_json(keyboard_json)


def full_route_keyboard_json() -> str:
    return _keyboard([
        [_button("🎧 Получить аудио", "continue", "primary")],
        [_button("✅ Прослушал", "done", "positive")],
        [_button("🕒 Ритм практик", "rhythm", "secondary")],
        [_button(BACK_LABEL, MENU_COMMAND, "secondary")],
    ])


def vk_practice_rhythm_keyboard_json() -> str:
    return vk_keyboard_from_telegram(kb_practice_rhythm())


def vk_main_keyboard_json(user_id: int | None = None) -> str:
    _ = user_id
    return vk_keyboard_from_telegram(kb_main(None))


def vk_default_keyboard_json() -> str:
    return vk_main_keyboard_json()


def vk_clear_keyboard_json() -> str:
    """Hide VK regular bottom keyboard for ordinary non-menu messages."""
    return _keyboard([], inline=False, one_time=True)


def vk_demo_kind_keyboard_json() -> str:
    keyboard = json.loads(vk_keyboard_from_telegram(kb_demo_kind()))
    keyboard["buttons"].insert(-1, [
        _button("🕰 Запланировать утро", "demo_schedule_work"),
        _button("🕰 Запланировать вечер", "demo_schedule_home"),
    ])
    return json.dumps(keyboard, ensure_ascii=False, separators=(",", ":"))


def vk_weather_keyboard_json() -> str:
    return _keyboard([
        [_button("🌤 Погода", "weather", "primary")],
        [_button("🏙 Изменить город", "weather_city", "secondary")],
        [_button(BACK_LABEL, MENU_COMMAND, "secondary")],
    ])


def vk_weather_city_keyboard_json() -> str:
    return _keyboard([[_button(BACK_LABEL, MENU_COMMAND, "secondary")]])


def vk_score_scale_keyboard_json(session_id: int = 0, *, stage: str = "pre") -> str:
    clean_stage = "post" if str(stage or "").strip().lower() == "post" else "pre"
    try:
        sid = int(session_id or 0)
    except (TypeError, ValueError):
        sid = 0

    def score_command(value: int) -> str:
        if sid > 0:
            return f"mood:{clean_stage}:{sid}:{int(value)}"
        return str(int(value))

    controls = [
        _button("📈 Прогресс", "progress", "primary"),
        _button(BACK_LABEL, MENU_COMMAND, "secondary"),
    ]
    score_buttons = [_button(_score_label(value), score_command(value), "secondary") for value in VK_SCORE_BUTTON_VALUES]
    total_buttons = len(score_buttons) + len(controls)
    if total_buttons != VK_MAX_TEXT_SCORE_BUTTONS:  # pragma: no cover - hard guard for future edits
        raise ValueError("VK score keyboard lost its full -10..+10 score surface")
    rows = _chunks(score_buttons, VK_MAX_BUTTONS_PER_ROW)
    rows[-1].extend(controls)
    if len(rows) > VK_MAX_BUTTON_ROWS or any(len(row) > VK_MAX_BUTTONS_PER_ROW for row in rows):  # pragma: no cover
        raise ValueError("VK full score text keyboard exceeds provider row limits")
    return _keyboard(rows, inline=False)


def vk_progress_keyboard_json() -> str:
    return _keyboard([
        [_button("🎧 Получить аудио", "continue", "primary")],
        [_button("✅ Прослушал", "done", "positive")],
        [_button("🔁 Повторить аудио", "repeat", "secondary")],
        [_button("🧾 История", "history", "secondary")],
        [_button(BACK_LABEL, MENU_COMMAND, "secondary")],
    ])


def vk_post_audio_keyboard_json(session_id: int = 0) -> str:
    return vk_keyboard_from_telegram(kb_mood_done(int(session_id)))


def vk_settings_keyboard_json() -> str:
    return vk_keyboard_from_telegram(kb_settings_menu())


def vk_platform_select_keyboard_json() -> str:
    return _keyboard([
        [_button("Telegram", "platform telegram")],
        [_button("MAX", "platform max")],
        [_button("ВКонтакте", "platform vk")],
        [_button(BACK_LABEL, "settings")],
    ])


def vk_delivery_slots_keyboard_json(snapshot: dict[str, Any] | None = None) -> str:
    _ = _snapshot(snapshot)
    return _keyboard([
        [_button("🌅 Утренние отправки", "settings:delivery:slot:morning", "secondary")],
        [_button("🌙 Вечерние отправки", "settings:delivery:slot:evening", "secondary")],
        [_button(BACK_LABEL, "settings", "secondary")],
    ])


def vk_delivery_channel_select_keyboard_json(slot: str = "morning", snapshot: dict[str, Any] | None = None) -> str:
    _ = _snapshot(snapshot)
    slot = "evening" if str(slot).strip().lower() == "evening" else "morning"
    return _keyboard([
        [_button("♻️ Авто", f"channel {slot} auto", "secondary")],
        [_button("telegram", f"channel {slot} telegram", "secondary")],
        [_button("max", f"channel {slot} max", "secondary")],
        [_button("vk", f"channel {slot} vk", "secondary")],
        [_button(BACK_LABEL, "time", "secondary")],
    ])


def vk_state_period_keyboard_json() -> str:
    return vk_keyboard_from_telegram(kb_state_period_menu())


def vk_state_rate_scale_keyboard_json() -> str:
    return vk_score_scale_keyboard_json()


def vk_post_actions_keyboard_json() -> str:
    return _keyboard([
        [_button("📈 Посмотреть изменение состояния", "progress", "primary")],
        [_button("🔐 Открыть полный маршрут", "pay", "primary")],
        [_button("🎧 Ещё одна бесплатная практика", "demo", "secondary")],
        [_button("🎁 Подарить подписку", "gift", "secondary")],
        [_button(MAIN_MENU_LABEL, MENU_COMMAND, "secondary")],
    ])


def vk_sales_offer_keyboard_json() -> str:
    return vk_keyboard_from_telegram(kb_sales_offer(0))


def vk_full_access_keyboard_json() -> str:
    return vk_keyboard_from_telegram(kb_full_access_menu())


def vk_settings_locked_keyboard_json() -> str:
    return vk_keyboard_from_telegram(kb_settings_locked())


def vk_ref_bonus_actions_keyboard_json() -> str:
    return vk_keyboard_from_telegram(kb_ref_bonus_actions())


def vk_text_send_kwargs(platform: str, text: str = "", *, user_id: int | None = None) -> dict[str, Any]:
    if platform != "vk":
        return {}
    payment_keyboard = vk_payment_keyboard_json(text)
    if payment_keyboard is not None:
        return {"keyboard_json": payment_keyboard}
    if str(text or "").lstrip().startswith("🎁 Кому подарить"):
        return {"keyboard_json": _keyboard([[_button(BACK_LABEL, MENU_COMMAND, "secondary")]])}
    if _looks_like_main_menu_text(text):
        return {"keyboard_json": vk_main_keyboard_json(user_id)}
    return {"keyboard_json": vk_clear_keyboard_json()}


def with_vk_keyboard(platform: str, kwargs: dict[str, Any], *, user_id: int | None = None) -> dict[str, Any]:
    if platform != "vk":
        return kwargs
    enriched = dict(kwargs)
    text = str(enriched.pop("_text_for_keyboard", "") or "")
    payment_keyboard = vk_payment_keyboard_json(text)
    if payment_keyboard is not None:
        enriched["keyboard_json"] = payment_keyboard
    elif str(text or "").lstrip().startswith("🎁 Кому подарить"):
        enriched.setdefault("keyboard_json", _keyboard([[_button(BACK_LABEL, MENU_COMMAND, "secondary")]]))
    elif _looks_like_main_menu_text(text):
        enriched.setdefault("keyboard_json", vk_main_keyboard_json(user_id))
    elif text.lstrip().startswith("🎧 Общий прогресс") or text.lstrip().startswith("🎧 Вы ещё не запускали") or "📈 Мой прогресс" in text or "📈 Анализ состояния" in text:
        enriched.setdefault("keyboard_json", vk_progress_keyboard_json())
    elif text.lstrip().startswith("⚙️ Настройки канала"):
        enriched.setdefault("keyboard_json", vk_settings_keyboard_json())
    elif text.lstrip().startswith("🕒 Ритм практик") or text.lstrip().startswith("✅ Ритм обновлён"):
        enriched.setdefault("keyboard_json", vk_practice_rhythm_keyboard_json())
    elif text.lstrip().startswith("🕒 Правила отправки") or "Каналы по времени дня" in text:
        enriched.setdefault("keyboard_json", vk_delivery_slots_keyboard_json())
    elif text.lstrip().startswith("📨 Канал для утренних"):
        enriched.setdefault("keyboard_json", vk_delivery_channel_select_keyboard_json("morning"))
    elif text.lstrip().startswith("📨 Канал для вечерних"):
        enriched.setdefault("keyboard_json", vk_delivery_channel_select_keyboard_json("evening"))
    elif text.lstrip().startswith("🎁 Мои бонусы за приглашения"):
        enriched.setdefault("keyboard_json", vk_ref_bonus_actions_keyboard_json())
    else:
        # Do not attach the main menu to every ordinary message. It makes the
        # VK bottom panel sticky ("🧠 Настройки") and slows down the chat UI.
        enriched.setdefault("keyboard_json", vk_clear_keyboard_json())
    return enriched


def keyboard_for_reply_kind(kind: str | None, meta: dict[str, Any] | None = None) -> str | None:
    meta = meta or {}
    if kind == "main":
        return vk_main_keyboard_json()
    if kind == "demo_kind":
        return vk_demo_kind_keyboard_json()
    if kind == "score_scale":
        return vk_score_scale_keyboard_json(int(meta.get("session_id") or 0), stage=str(meta.get("stage") or "pre"))
    if kind == "weather":
        return vk_weather_keyboard_json()
    if kind == "weather_city":
        return vk_weather_city_keyboard_json()
    if kind == "progress":
        return vk_progress_keyboard_json()
    if kind == "post_audio":
        return vk_post_audio_keyboard_json(int(meta.get("session_id") or 0))
    if kind == "settings":
        return vk_settings_keyboard_json()
    if kind == "platform_select":
        return vk_platform_select_keyboard_json()
    if kind == "practice_rhythm":
        return vk_practice_rhythm_keyboard_json()
    if kind == "delivery_slots":
        return vk_delivery_slots_keyboard_json()
    if kind == "delivery_morning":
        return vk_delivery_channel_select_keyboard_json("morning")
    if kind == "delivery_evening":
        return vk_delivery_channel_select_keyboard_json("evening")
    if kind == "state_period":
        return vk_state_period_keyboard_json()
    if kind == "state_rate_scale":
        return vk_state_rate_scale_keyboard_json()
    if kind == "post_actions":
        return vk_post_actions_keyboard_json()
    if kind == "sales_offer":
        return vk_sales_offer_keyboard_json()
    if kind == "full_access":
        return vk_full_access_keyboard_json()
    if kind == "settings_locked":
        return vk_settings_locked_keyboard_json()
    if kind == "ref_bonus":
        return vk_ref_bonus_actions_keyboard_json()
    return None
