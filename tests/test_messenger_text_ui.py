from services.messenger.text_ui import handle_incoming_text
from services.messenger.preferences import get_channel_snapshot
from services.messenger.menu_contract import MAIN_MENU_ACTIONS
from services.schema import init_db


def setup_module(module):
    init_db()


def test_platform_command_updates_preference():
    canonical_user_id, replies = handle_incoming_text(901001, platform='vk', external_user_id='901001', text='/platform max')
    assert canonical_user_id != 901001
    assert replies
    snapshot = get_channel_snapshot(canonical_user_id)
    assert snapshot['preferred_platform'] == 'max'


def test_share_command_returns_targets_text():
    canonical_user_id, replies = handle_incoming_text(901002, platform='max', external_user_id='901002', text='share')
    assert canonical_user_id != 901002
    assert replies
    assert 'Поделиться' in replies[0].text or 'пока не настроены' in replies[0].text


def test_continue_command_returns_next_audio_action():
    canonical_user_id, replies = handle_incoming_text(901003, platform='telegram', external_user_id='901003', text='continue')
    assert canonical_user_id == 901003
    assert replies[0].kind == 'next_audio'


def test_vk_and_max_accept_all_canonical_main_menu_titles():
    expected_fragments = {
        'demo': 'Бесплатная практика',
        'full': 'Полный маршрут',
        'pay': 'Тарифы Метротерапии',
        'gift': 'Подарить Метротерапию',
        'progress': 'прогресс',
        'settings': 'Настройки канала',
        'share': 'Поделиться',
        'weather': 'Погода',
    }

    for platform in ('vk', 'max'):
        for offset, action in enumerate(MAIN_MENU_ACTIONS, start=1):
            canonical_user_id = 902000 + offset + (100 if platform == 'max' else 0)
            _, replies = handle_incoming_text(
                canonical_user_id,
                platform=platform,
                external_user_id=str(canonical_user_id),
                text=action.title,
            )
            assert replies, (platform, action.command)
            assert expected_fragments[action.command].casefold() in replies[0].text.casefold(), (platform, action.command, replies[0].text)


def test_vk_and_max_accept_context_buttons_by_title():
    for platform in ('vk', 'max'):
        _, replies = handle_incoming_text(903001, platform=platform, external_user_id='903001', text='🎧 Получить аудио')
        assert replies[0].kind == 'text'
        assert 'Бесплатная практика' in replies[0].text or replies[0].kind == 'next_audio'

        _, replies = handle_incoming_text(903002, platform=platform, external_user_id='903002', text='✅ Прослушал')
        assert replies
        assert replies[0].kind in {'text', 'auto_post_score'}


def test_vk_max_invalid_commute_time_can_retry_then_schedule_saved_local_time(monkeypatch):
    from datetime import datetime, timezone
    from core.time_utils import normalize_utc_iso
    from services import delivery_preferences as delivery
    from services.db import db
    from services.pending import peek_pending

    monkeypatch.setattr(delivery, "utc_now", lambda: datetime(2027, 3, 27, 12, tzinfo=timezone.utc))
    monkeypatch.setattr(delivery.settings, "TIMEZONE", "UTC")
    for platform, external in (("vk", 903131), ("max", 903132)):
        def send(text):
            return handle_incoming_text(external, platform=platform, external_user_id=str(external), text=text)
        uid, _ = send("settings:time:work")
        original = peek_pending(uid)
        assert original and original.kind == "set_time"
        assert "HH:MM" in send("25:15")[1][0].text
        assert peek_pending(uid) is original
        assert "02:30" in send("02:30")[1][0].text
        assert peek_pending(uid) is None
        with db() as conn:
            assert conn.execute("SELECT work_time FROM users WHERE user_id=?", (uid,)).fetchone()[0] == "02:30"
        assert "Europe/Amsterdam" in send("timezone Europe/Amsterdam")[1][0].text
        reminder = send("remind_continue_tomorrow")[1][0].text
        assert "03:30" in reminder and "Europe/Amsterdam" in reminder
        with db() as conn:
            rows = conn.execute("SELECT run_at_utc FROM jobs WHERE user_id=? AND job_type='remind_continue' AND done_at IS NULL", (uid,)).fetchall()
            assert len(rows) == 1 and normalize_utc_iso(rows[0][0]) == "2027-03-28T01:30:00+00:00"
