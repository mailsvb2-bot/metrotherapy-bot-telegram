from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re

from services import growth_click_tracking as growth
from services.accounts.identity import is_known_retired_account_in_conn
from services.accounts.merge import apply_account_merge
from services.acquisition_attribution import current_operational_attribution
from services.admin_ad_links import create_ad_link
from services.db import db, tx
from services.events import log_runtime_event
from services.funnel_analytics import direct_entry_breakdown
from services.growth_autopilot import _verified_acquisition_snapshot
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.growth_conversion_hub import _quote_attribution, conversion_hub_snapshot
from services.messenger.entrypoints import register_user_entry
from test_growth_direct_evidence_readback import direct_settings  # noqa:F401
from test_growth_direct_diagnosis import _direct_receipt
from test_growth_studio_experiment import _rub_purchase


def _account(platform, external):
    return int(register_user_entry(external, platform=platform, external_user_id=str(external)).user_id)


def _direct_token(uid, platform, link, *, now_epoch=None):
    prompt = growth.handle_direct_measurement_entry(uid, platform=platform, payload='acq_' + link['payload'], now_epoch=now_epoch)
    return re.search(r'/start (acq_d_[A-Za-z0-9_-]+)', prompt).group(1)


def _event_snapshot(uid):
    with db() as conn:
        return [tuple(row[index] for index in range(7)) for row in conn.execute(
            "SELECT id,user_id,name,meta,source,correlation_id,created_at FROM events WHERE user_id=? ORDER BY id", (uid,)
        ).fetchall()]


def test_retired_source_direct_consent_and_payment_attribution_do_not_survive_merge(direct_settings):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    started = now - timedelta(hours=48)
    link = create_ad_link('organic', campaign='old-source-only', creative='one')
    source = _account('vk', 9182002)
    target = _account('telegram', 9181001)
    stale_token = _direct_token(source, 'vk', link)
    token = _direct_token(source, 'vk', link)
    assert 'включён' in growth.handle_direct_measurement_entry(source, platform='vk', payload=token)
    with db() as conn, tx(conn):
        conn.execute('UPDATE events SET created_at=? WHERE user_id=?', (started.isoformat(), source))
    other = _direct_receipt(create_ad_link('organic', campaign='other', creative='one'), 'vk', 9182003, started)
    _rub_purchase(source, 'synthetic-retired-source-purchase', started, 'vk')
    run_event_conversion_bridge_once()
    before = direct_entry_breakdown()
    assert before['complete'] and before['platforms']['vk']['starts'] == 2
    assert before['platforms']['vk']['paid'] == 1
    old_rows = _event_snapshot(source)
    with db() as conn:
        assert _quote_attribution(conn, payment_id='synthetic-retired-source-purchase', user_id=source)['measurement_receipt']
        assert not is_known_retired_account_in_conn(conn, source)

    apply_account_merge(target, [source], reason='synthetic-owner-merge')
    assert _account('vk', 9182002) == target
    growth.withdraw_local_measurement(target, platform='vk')
    after = direct_entry_breakdown()
    assert after['complete'] and after['platforms']['vk']['starts'] == 1
    assert after['platforms']['vk']['paid'] == 0
    assert _event_snapshot(source) == old_rows  # no historical rewrite
    with db() as conn:
        assert is_known_retired_account_in_conn(conn, source)
        assert not is_known_retired_account_in_conn(conn, target)
        assert not is_known_retired_account_in_conn(conn, other)
        assert _quote_attribution(conn, payment_id='synthetic-retired-source-purchase', user_id=source) == {}
        current = current_operational_attribution(conn, {source, target, other}, as_of=now.isoformat())
        assert current[source]['source'] == current[target]['source'] == 'unknown'
        assert current[other]['campaign'] == 'other'
    assert conversion_hub_snapshot('all')['canonical_fulfilled']['providers']['yookassa']['products'] == 1
    # An unredeemed source capability cannot restore old consent after retirement.
    assert 'Не удалось' in growth.handle_direct_measurement_entry(source, platform='vk', payload=stale_token)
    log_runtime_event(source, event_type='sub_menu_open', source='vk', payload={})
    run_event_conversion_bridge_once()
    with db() as conn:
        assert conn.execute("SELECT measurement_receipt FROM growth_conversion_outbox WHERE user_id=? AND conversion_type='tariff_open'", (source,)).fetchone()[0] in ('', None)
        assert conn.execute('SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0').fetchone()[0] == 0

    # The current active owner remains free to explicitly consent again.
    fresh_epoch = int(datetime.now(timezone.utc).timestamp()) + 2
    fresh = _direct_token(target, 'vk', create_ad_link('organic', campaign='current-target', creative='one'), now_epoch=fresh_epoch)
    assert 'включён' in growth.handle_direct_measurement_entry(target, platform='vk', payload=fresh, now_epoch=fresh_epoch)
    run_event_conversion_bridge_once()
    assert direct_entry_breakdown()['platforms']['vk']['starts'] == 2


def test_retired_source_chooser_ticket_does_not_transfer_or_burn_fresh_ticket(direct_settings):
    source = _account('max', 9183002)
    target = _account('telegram', 9183001)
    other = _account('max', 9183003)
    link = create_ad_link('organic', campaign='chooser-retired', creative='one')
    prior = growth.issue_measurement_ticket(link['payload'], platform='max')
    assert growth.redeem_measurement_ticket(source, platform='max', token=prior)
    pending = growth.issue_measurement_ticket(link['payload'], platform='max')
    run_event_conversion_bridge_once()
    assert _verified_acquisition_snapshot('all')['starts'] == 1
    apply_account_merge(target, [source], reason='synthetic-owner-merge')
    assert _account('max', 9183002) == target
    growth.withdraw_local_measurement(target, platform='max')
    assert not growth.redeem_measurement_ticket(source, platform='max', token=prior)
    assert not growth.redeem_measurement_ticket(source, platform='max', token=pending)
    assert growth.redeem_measurement_ticket(other, platform='max', token=pending)
    run_event_conversion_bridge_once()
    # Gross site entries remain historical, but retired consent is excluded
    # from the eligible mature cohort exactly like a normal withdrawal.
    report = _verified_acquisition_snapshot('all', horizon_hours=24,
        as_of_utc=datetime.now(timezone.utc) + timedelta(hours=48))
    assert report['complete'] and report['withdrawn'] == 1 and report['starts'] == 2
    assert sum(row['mature_starts'] for row in report['items']) == 1
    assert report['paid'] == 0
