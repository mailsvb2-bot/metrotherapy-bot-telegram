"""Check action meaning, not merely button label parity, across VK/MAX."""

import json
from types import SimpleNamespace

import pytest

from runtime import messenger_max_ui, messenger_vk_ui
from runtime.messenger_payloads import normalise_messenger_text
from services.messenger import text_ui


SETTINGS_ACTIONS = (
    ("⏰ Время: дорога на работу", "settings:time:work", ("settings_time", "work")),
    ("⏰ Время: дорога домой", "settings:time:home", ("settings_time", "home")),
    ("🎁 Мои бонусы за приглашения", "settings:ref", ("settings_ref", None)),
    ("💬 Предпочтительный мессенджер", "settings:platform:menu", ("settings_platform_menu", None)),
    ("📨 Каналы по времени дня", "settings:delivery:channels", ("settings_delivery_channels", None)),
)


def _entries(platform, keyboard):
    rows = keyboard['payload']['buttons'] if platform == 'max' else json.loads(keyboard)['buttons']
    for row in rows:
        for button in row:
            if platform == 'max':
                yield button['text'], (button.get('payload') or {}).get('command', '')
            else:
                yield button['action']['label'], json.loads(button['action']['payload']).get('command', '')


@pytest.mark.parametrize('platform', ('vk', 'max'))
def test_settings_buttons_reach_intended_handlers(platform):
    keyboard = messenger_max_ui.settings_attachment() if platform == 'max' else messenger_vk_ui.vk_settings_keyboard_json()
    actions = dict(_entries(platform, keyboard))
    for label, source_command, expected in SETTINGS_ACTIONS:
        assert actions[label] == source_command
        assert text_ui._parse_command(normalise_messenger_text(actions[label])) == expected


@pytest.mark.parametrize('platform', ('vk', 'max'))
def test_delivery_slot_buttons_open_channel_picker(platform):
    keyboard = messenger_max_ui.delivery_slots_attachment() if platform == 'max' else messenger_vk_ui.vk_delivery_slots_keyboard_json()
    actions = dict(_entries(platform, keyboard))
    for label, slot in (("🌅 Утренние отправки", "morning"), ("🌙 Вечерние отправки", "evening")):
        assert text_ui._parse_command(normalise_messenger_text(actions[label])) == ('settings_delivery_slot', slot)
        select = (messenger_max_ui.delivery_channel_select_attachment(slot) if platform == 'max'
                  else messenger_vk_ui.vk_delivery_channel_select_keyboard_json(slot))
        choices = dict(_entries(platform, select))
        for value in ('auto', 'telegram', 'max', 'vk'):
            label = '♻️ Авто' if value == 'auto' else value
            assert text_ui._parse_command(normalise_messenger_text(choices[label])) == ('channel', f'{slot} {value}')


@pytest.mark.parametrize('platform', ('vk', 'max'))
def test_preferred_messenger_picker_has_working_choices(platform):
    keyboard = (messenger_max_ui.platform_select_attachment() if platform == 'max'
                else messenger_vk_ui.vk_platform_select_keyboard_json())
    actions = dict(_entries(platform, keyboard))
    for label, key in (('Telegram', 'telegram'), ('MAX', 'max'), ('ВКонтакте', 'vk')):
        assert text_ui._parse_command(normalise_messenger_text(actions[label])) == ('platform', key)
    assert text_ui._parse_command(actions['⬅️ Назад']) == ('settings', None)


def test_preferred_messenger_button_returns_real_picker(monkeypatch):
    monkeypatch.setattr(text_ui, 'register_user_entry', lambda *_a, **_k: SimpleNamespace(user_id=71, linked_via_bridge=False))
    monkeypatch.setattr(text_ui, 'parse_score_text', lambda *_a: None)
    monkeypatch.setattr(text_ui, 'peek_pending', lambda *_a: None)
    monkeypatch.setattr(text_ui, '_settings_text', lambda *_a: 'SETTINGS')
    user, replies = text_ui.handle_incoming_text(71, platform='max', external_user_id='71', text='settings:platform:menu')
    assert user == 71
    assert len(replies) == 1
    assert replies[0].meta['vk_keyboard'] == 'platform_select'
    assert 'Предпочтительный мессенджер' in replies[0].text
    assert messenger_max_ui.attachment_for_reply_kind(replies[0].meta['vk_keyboard'])['type'] == 'inline_keyboard'
    assert messenger_vk_ui.keyboard_for_reply_kind(replies[0].meta['vk_keyboard'])
