from datetime import datetime, timezone

from services import auto_audio, delivery_preferences as preferences
from services.auto_audio_entitlement import eligible_user_ids, slot_time_for_user, slot_times_for_users
from services.db import db
from services.messenger.preferences import record_channel_identity
from services.practice_tokens import grant_tokens, set_delivery_mode


def test_bulk_discovery_preserves_point_owner_decisions_and_explicit_schedule(monkeypatch, isolated_job_db):
    monkeypatch.setenv('TOKEN_ECONOMY_ENABLED', '1')
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE', 'hard')
    now = datetime(2026, 12, 31, 8, 31, tzinfo=timezone.utc)
    users = [758001, 758002, 758003, 758004, 758005, 758006]
    with db() as conn:
        for uid, work, home in [(758001,'08:30','19:30'),(758002,'08:30','19:30'),(758003,None,'07:30'),(758004,'10:00','19:30'),(758005,'08:30',None),(758006,'08:30',None)]:
            conn.execute('INSERT INTO users(user_id,work_time,home_time) VALUES(?,?,?)',(uid,work,home))
    for i, uid in enumerate(users):
        preferences.set_user_timezone(uid, 'UTC' if uid != 758004 else 'Europe/Moscow')
        record_channel_identity(uid, 'max', str(800001+i))
        record_channel_identity(uid, 'vk', str(900001+i))
        preferences.set_slot_channel(uid, 'morning', 'max' if i%2 else 'telegram')
        preferences.set_slot_channel(uid, 'evening', 'vk')
        if uid != 758006:
            grant_tokens(uid, package_id='practice_start_7',amount=1,provider='probe',provider_payment_id=f'bulk-proof-{uid}',source='hermetic_test')
    set_delivery_mode(758001,'both')
    set_delivery_mode(758002,'paused')
    set_delivery_mode(758003,'single_daily')
    set_delivery_mode(758004,'morning_only')
    set_delivery_mode(758005,'evening_only')
    preferences.set_quiet_hours(758001, '08:00','09:00')
    for slot in ('morning','evening'):
        bulk = preferences.build_delivery_policy_decisions(users+[758000], slot, now_utc=now)
        assert bulk == {uid:preferences.build_delivery_policy_decision(uid,slot,now_utc=now) for uid in users+[758000]}
        assert slot_times_for_users(users+[758000],slot)=={uid:hm for uid in users if (hm:=slot_time_for_user(uid,slot))}
    expected=[]
    from zoneinfo import ZoneInfo
    for slot in ('morning','evening'):
        for uid in eligible_user_ids(slot):
            hm=slot_time_for_user(uid,slot)
            if hm:
                policy=preferences.build_delivery_policy_decision(uid,slot,now_utc=now)
                due=auto_audio._is_due_local_day(now.astimezone(ZoneInfo(policy.timezone)),hm)
                if due:
                    expected.append({'uid':uid,'slot':slot,'policy':policy,'hm':hm,'scheduled_now':due})
    actual=auto_audio._collect_due_candidates(now)
    assert actual==expected and len(actual)>0
    assert 758002 not in {i['uid'] for i in actual}
    assert 758006 not in {i['uid'] for i in actual}
    assert any(i['uid']==758001 and i['policy'].blocked_by_quiet_hours for i in actual)
