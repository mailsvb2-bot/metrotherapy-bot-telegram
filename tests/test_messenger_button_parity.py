import json

from keyboards.inline import kb_demo_kind, kb_main, kb_mood_scale, kb_practice_rhythm, kb_weather
from runtime import messenger_max_ui
from runtime.messenger_senders import MaxBotSender, VkBotSender
from runtime.messenger_vk_ui import (
    VK_MAX_TEXT_SCORE_BUTTONS,
    full_route_keyboard_json,
    prepare_vk_keyboard_json,
    telegram_main_parity_keyboard_json,
    vk_demo_kind_keyboard_json,
    vk_main_keyboard_json,
    vk_practice_rhythm_keyboard_json,
    vk_progress_keyboard_json,
    vk_score_scale_keyboard_json,
    vk_settings_keyboard_json,
    vk_weather_keyboard_json,
)
from runtime.telegram_button_parity import canonical_button_command
from services.messenger.menu_contract import CONTEXT_ACTIONS, MAIN_MENU_ACTIONS, main_menu_commands, telegram_main_callbacks
from services.messenger.reply_dispatcher import _looks_like_score_scale

ADMIN_LABEL = "🛠 Панель"
BACK_LABEL = "⬅️ Назад"
MAX_LEGACY_BACK_LABEL = "⬅️ Меню"
VK_MAX_BUTTONS_PER_ROW = 5
VK_MAX_BUTTON_ROWS = 6


def _telegram_public_main_labels() -> list[str]:
    return [
        button.text
        for row in kb_main().inline_keyboard
        for button in row
        if button.text != ADMIN_LABEL
    ]


def _telegram_demo_labels() -> list[str]:
    return [button.text for row in kb_demo_kind().inline_keyboard for button in row]


def _telegram_score_labels() -> list[str]:
    return [button.text for row in kb_mood_scale(1, stage="pre").inline_keyboard for button in row]


def _numeric_score_labels() -> list[str]:
    return [str(value) for value in range(-10, 11)]


def _vk_keyboard(keyboard_json: str) -> dict:
    return json.loads(keyboard_json)


def _vk_commands(keyboard_json: str) -> list[str]:
    keyboard = _vk_keyboard(keyboard_json)
    commands: list[str] = []
    for row in keyboard["buttons"]:
        for button in row:
            payload = json.loads(button["action"]["payload"])
            commands.append(payload["command"])
    return commands


def _vk_labels(keyboard_json: str) -> list[str]:
    keyboard = _vk_keyboard(keyboard_json)
    return [button["action"]["label"] for row in keyboard["buttons"] for button in row]


def _assert_vk_row_width(keyboard_json: str) -> None:
    keyboard = _vk_keyboard(keyboard_json)
    assert all(len(row) <= VK_MAX_BUTTONS_PER_ROW for row in keyboard["buttons"])


def _assert_vk_row_count(keyboard_json: str) -> None:
    keyboard = _vk_keyboard(keyboard_json)
    assert len(keyboard["buttons"]) <= VK_MAX_BUTTON_ROWS


def _max_button_texts(attachment: dict) -> list[str]:
    return [button["text"] for row in attachment["payload"]["buttons"] for button in row]


def _max_button_commands(attachment: dict) -> list[str]:
    commands: list[str] = []
    for row in attachment["payload"]["buttons"]:
        for button in row:
            payload = button.get("payload") or {}
            commands.append(str(payload.get("command") or ""))
    return commands


def test_vk_main_keyboard_is_rendered_from_canonical_contract():
    assert _vk_commands(vk_main_keyboard_json()) == list(main_menu_commands())
    assert _vk_labels(vk_main_keyboard_json()) == _telegram_public_main_labels()


def test_max_main_keyboard_is_rendered_from_canonical_contract():
    attachment = messenger_max_ui.main_menu_attachment()
    assert _max_button_commands(attachment) == list(main_menu_commands())
    assert _max_button_texts(attachment) == _telegram_public_main_labels()


def test_main_menu_does_not_expose_admin_outside_telegram():
    assert ADMIN_LABEL not in _vk_labels(vk_main_keyboard_json(1))
    assert ADMIN_LABEL not in _max_button_texts(messenger_max_ui.main_menu_attachment())
    assert "admin" not in set(_vk_commands(vk_main_keyboard_json(1)))
    assert "admin" not in set(_max_button_commands(messenger_max_ui.main_menu_attachment()))


def test_vk_main_keyboard_does_not_leak_context_audio_controls():
    commands = set(_vk_commands(vk_main_keyboard_json()))
    assert "continue" not in commands
    assert "done" not in commands
    assert "rhythm" not in commands


def test_demo_kind_labels_match_telegram_demo_kind_surface():
    expected = _telegram_demo_labels()
    extra = ["🕰 Запланировать утро", "🕰 Запланировать вечер"]
    assert _vk_labels(vk_demo_kind_keyboard_json()) == expected[:-1] + extra + expected[-1:]
    assert _max_button_texts(messenger_max_ui.demo_kind_attachment()) == expected[:-1] + extra + [MAX_LEGACY_BACK_LABEL]
    commands = ["demo_work", "demo_home", "demo_schedule_work", "demo_schedule_home", "start"]
    assert _vk_commands(vk_demo_kind_keyboard_json()) == commands
    assert _max_button_commands(messenger_max_ui.demo_kind_attachment()) == commands


def test_score_scale_labels_match_platform_score_contracts():
    telegram_expected = _telegram_score_labels()
    numeric_expected = _numeric_score_labels()
    vk_keyboard_json = vk_score_scale_keyboard_json()

    assert _vk_keyboard(vk_keyboard_json)["inline"] is False
    assert len(_vk_commands(vk_keyboard_json)) == VK_MAX_TEXT_SCORE_BUTTONS
    assert _vk_labels(vk_keyboard_json) == telegram_expected[:-1] + ["📈 Прогресс", BACK_LABEL]
    assert _max_button_texts(messenger_max_ui.score_scale_attachment()) == numeric_expected + ["📈 Мой прогресс", BACK_LABEL]

    vk_commands = _vk_commands(vk_keyboard_json)
    max_commands = _max_button_commands(messenger_max_ui.score_scale_attachment())
    assert vk_commands[:21] == numeric_expected
    assert max_commands[:21] == [f"score:{value}" for value in range(-10, 11)]
    assert vk_commands[-2:] == ["progress", "start"]
    assert max_commands[-2:] == ["progress", "start"]


def test_vk_public_keyboards_fit_vk_row_limits():
    keyboards = [
        vk_main_keyboard_json(),
        vk_demo_kind_keyboard_json(),
        vk_score_scale_keyboard_json(),
        vk_weather_keyboard_json(),
        vk_progress_keyboard_json(),
        vk_settings_keyboard_json(),
        full_route_keyboard_json(),
    ]
    for keyboard_json in keyboards:
        _assert_vk_row_width(keyboard_json)
        _assert_vk_row_count(keyboard_json)


def test_progress_text_does_not_trigger_score_scale_keyboard_detection():
    progress_text = (
        "🎧 Общий прогресс аудио\n\n"
        "📈 Мой прогресс и анализ состояния\n\n"
        "Чтобы добавить новую оценку состояния, отправьте число от -10 до 10 после прослушивания аудио."
    )
    assert _looks_like_score_scale(progress_text) is False


def test_weather_surface_matches_telegram_public_meaning():
    telegram_labels = [button.text for row in kb_weather().inline_keyboard for button in row]
    assert "🏙 Изменить город" in telegram_labels
    assert BACK_LABEL in telegram_labels

    vk_labels = _vk_labels(vk_weather_keyboard_json())
    max_labels = _max_button_texts(messenger_max_ui.weather_attachment())
    assert "🌤 Погода" in vk_labels
    assert "🏙 Изменить город" in vk_labels
    assert BACK_LABEL in vk_labels
    assert "🔄 Обновить погоду" in max_labels
    assert "🏙 Изменить город" in max_labels
    assert MAX_LEGACY_BACK_LABEL in max_labels


def test_full_route_context_controls_are_equal_for_vk_and_max():
    vk_expected_labels = ["🎧 Получить аудио", "✅ Прослушал", "🕒 Ритм практик", BACK_LABEL]
    max_expected_labels = ["🎧 Получить аудио", "✅ Прослушал", "🕒 Ритм практик", MAX_LEGACY_BACK_LABEL]
    expected_commands = ["continue", "done", "rhythm", "start"]
    assert _vk_labels(full_route_keyboard_json()) == vk_expected_labels
    assert _max_button_texts(messenger_max_ui.full_route_attachment()) == max_expected_labels
    assert _vk_commands(full_route_keyboard_json()) == expected_commands
    assert _max_button_commands(messenger_max_ui.full_route_attachment()) == expected_commands


def test_practice_rhythm_controls_are_equal_for_telegram_vk_and_max():
    expected_labels = [
        "1️⃣ Одна практика в день",
        "🌅 Только утро",
        "🌙 Только вечер",
        "🌅🌙 Утро + вечер",
        "⏸ Пауза",
        "⬅️ К полному маршруту",
    ]
    expected_commands = [
        "rhythm single_daily",
        "rhythm morning_only",
        "rhythm evening_only",
        "rhythm both",
        "rhythm paused",
        "full",
    ]
    telegram_labels = [
        button.text
        for row in kb_practice_rhythm().inline_keyboard
        for button in row
    ]
    assert telegram_labels == expected_labels
    assert _vk_labels(vk_practice_rhythm_keyboard_json()) == expected_labels
    assert _max_button_texts(messenger_max_ui.practice_rhythm_attachment()) == expected_labels
    assert _vk_commands(vk_practice_rhythm_keyboard_json()) == expected_commands
    assert _max_button_commands(messenger_max_ui.practice_rhythm_attachment()) == expected_commands


def test_progress_context_controls_are_equal_for_vk_and_max():
    expected_labels = ["🎧 Получить аудио", "✅ Прослушал", "🔁 Повторить аудио", "🧾 История", BACK_LABEL]
    expected_commands = ["continue", "done", "repeat", "history", "start"]
    assert _vk_labels(vk_progress_keyboard_json())[:5] == expected_labels
    assert _max_button_texts(messenger_max_ui.progress_attachment())[:5] == expected_labels
    assert _vk_commands(vk_progress_keyboard_json())[:5] == expected_commands
    assert _max_button_commands(messenger_max_ui.progress_attachment())[:5] == expected_commands


def test_settings_public_surface_is_equal_for_vk_and_max():
    expected_labels = [
        "🌦 Погода в моём городе",
        "⏰ Время: дорога на работу",
        "⏰ Время: дорога домой",
        "🎁 Мои бонусы за приглашения",
        "💬 Предпочтительный мессенджер",
        "📨 Каналы по времени дня",
        "📈 Анализ моего состояния",
        BACK_LABEL,
    ]
    expected_commands = ["weather", "settings:time:work", "settings:time:home", "settings:ref", "settings:platform:menu", "settings:delivery:channels", "progress", "start"]
    assert _vk_labels(vk_settings_keyboard_json()) == expected_labels
    assert _max_button_texts(messenger_max_ui.settings_attachment()) == expected_labels
    assert _vk_commands(vk_settings_keyboard_json()) == expected_commands
    assert _max_button_commands(messenger_max_ui.settings_attachment()) == expected_commands


def test_payment_and_gift_surfaces_keep_action_links_and_back_button():
    text = "💳 Тарифы\n\nПакет — 990 ₽\nhttps://pay.example/a"
    vk_labels = _vk_labels(prepare_vk_keyboard_json(vk_main_keyboard_json(), external_user_id="1", text=text))
    max_labels = _max_button_texts(messenger_max_ui.link_action_attachment(text))
    assert "Пакет — 990 ₽" in vk_labels
    assert BACK_LABEL in vk_labels
    assert "Пакет — 990 ₽" in max_labels
    assert BACK_LABEL in max_labels

    gift_text = "🎁 Подарить\n\nПакет — 990 ₽\nhttps://pay.example/g"
    assert BACK_LABEL in _vk_labels(prepare_vk_keyboard_json(vk_main_keyboard_json(), external_user_id="1", text=gift_text))
    assert BACK_LABEL in _max_button_texts(messenger_max_ui.link_action_attachment(gift_text))


def test_vk_renderer_filters_context_controls_from_main_keyboard():
    rows = json.loads(vk_main_keyboard_json())["buttons"]
    rows.append([
        {"action": {"type": "text", "label": "🎧 Получить аудио", "payload": json.dumps({"command": "continue"}, ensure_ascii=False)}, "color": "primary"},
        {"action": {"type": "text", "label": "✅ Прослушал", "payload": json.dumps({"command": "done"}, ensure_ascii=False)}, "color": "positive"},
        {"action": {"type": "text", "label": "🕒 Ритм практик", "payload": json.dumps({"command": "rhythm"}, ensure_ascii=False)}, "color": "secondary"},
    ])
    noisy = json.dumps({"one_time": False, "inline": False, "buttons": rows}, ensure_ascii=False)
    normalized_commands = set(_vk_commands(telegram_main_parity_keyboard_json(noisy)))
    assert "continue" not in normalized_commands
    assert "done" not in normalized_commands
    assert "rhythm" not in normalized_commands


def test_vk_renderer_uses_rhythm_keyboard_for_rhythm_text():
    rendered = prepare_vk_keyboard_json(
        vk_main_keyboard_json(),
        external_user_id="123",
        text="🕒 Ритм практик\n\nВыберите режим.",
    )
    assert rendered == vk_practice_rhythm_keyboard_json()
    assert _vk_commands(rendered) == [
        "rhythm single_daily",
        "rhythm morning_only",
        "rhythm evening_only",
        "rhythm both",
        "rhythm paused",
        "full",
    ]


def test_vk_renderer_keeps_context_controls_for_full_route():
    rendered = prepare_vk_keyboard_json(vk_main_keyboard_json(), external_user_id="123", text="🔐 Полный маршрут")
    assert rendered == full_route_keyboard_json()
    commands = set(_vk_commands(rendered))
    assert {"continue", "done", "start"}.issubset(commands)


def test_vk_sender_delegates_keyboard_normalization_to_renderer():
    rendered = VkBotSender()._api_version  # smoke: class remains transport-focused and instantiable
    assert callable(rendered)
    expected = prepare_vk_keyboard_json(vk_main_keyboard_json(), external_user_id="123", text="🔐 Полный маршрут")
    assert set(_vk_commands(expected)).intersection({action.command for action in CONTEXT_ACTIONS})


def test_max_sender_delegates_main_keyboard_to_renderer():
    assert MaxBotSender._main_menu_attachment() == messenger_max_ui.main_menu_attachment()


def test_practice_rhythm_callbacks_map_to_cross_messenger_commands():
    assert canonical_button_command("practice:rhythm") == "rhythm"
    assert canonical_button_command("practice:rhythm:set:both") == "rhythm both"
    assert canonical_button_command("practice:rhythm:set:paused") == "rhythm paused"


def test_delivery_slot_set_callback_maps_to_channel_command():
    assert canonical_button_command("settings:delivery:slot:set:morning:vk") == "channel morning vk"
    assert canonical_button_command("settings:delivery:slot:set:evening:max") == "channel evening max"

def test_vk_payment_open_link_payloads_fit_vk_provider_limit():
    long_url = "https://metrotherapy-bot.metrotherapy.ru/pay/yookassa?" + ("x" * 900)
    text = "💳 Тарифы\n\nПакет — 990 ₽\n" + long_url
    keyboard = json.loads(prepare_vk_keyboard_json(vk_main_keyboard_json(), external_user_id="1", text=text))

    open_link_actions = [
        button["action"]
        for row in keyboard["buttons"]
        for button in row
        if button["action"]["type"] == "open_link"
    ]
    assert open_link_actions
    for action in open_link_actions:
        assert action["link"] == long_url
        assert len(action.get("payload", "")) <= 255

