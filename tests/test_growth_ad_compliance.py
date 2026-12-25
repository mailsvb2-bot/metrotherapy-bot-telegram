from datetime import date, timedelta
import json
from unittest.mock import Mock

import pytest
from services import growth_ad_compliance as compliance
from services import growth_apply_gateway as gateway
from services import visual_creative_gateway as visual
from services.growth_apply_gateway_core import ApplyPolicy, evaluate_apply_policy


def test_minimal_rule_and_complete_policy_require_current_jurisdictions():
    today = date.today().isoformat()
    for provider, placement, advertiser, target in [('telegram_ads','external','US','RU'), ('direct_placement','telegram','RU','US')]:
        assert compliance.evaluate_ad_compliance(provider, placement, target, True, advertiser_country=advertiser,
                                                 verified_on=today, valid_until=today).reason == 'telegram_advertising_blocked_ru'
    assert not compliance.evaluate_ad_compliance('vk_ads','vk','RU',True).allowed
    assert compliance.evaluate_ad_compliance('vk_ads','vk','RU',True, advertiser_country='RU',
                                            verified_on=today, valid_until=today).allowed
    assert not compliance.evaluate_ad_compliance('vk_ads','vk','RU',True, advertiser_country='RU',
        verified_on=(date.today()-timedelta(days=100)).isoformat(), valid_until=today).allowed


def test_missing_or_changed_policy_blocks_review_and_provider_write(monkeypatch, verified_ad_policy):
    monkeypatch.setattr(gateway,'current_apply_policy',lambda: ApplyPolicy(kill_switch_enabled=False, allow_campaign_create=True))
    payload = {'intent':'direct_campaign_weekly_v2','account':'test-agency','risk':'high','policy_verified':True}
    monkeypatch.delenv('GROWTH_AD_COMPLIANCE_POLICY_JSON')
    row = gateway.create_apply_request(action_type='campaign_create', target_platform='yandex_direct', target_ref='0',payload=payload,requested_by=101)
    with pytest.raises(ValueError,match='apply_policy_blocked'):
        gateway.decide_apply_request(request_id=row['id'],decision='approve',decided_by=102,reason='test')
    monkeypatch.setenv('GROWTH_AD_COMPLIANCE_POLICY_JSON',json.dumps(verified_ad_policy))
    bound = gateway.create_apply_request(action_type='campaign_create',target_platform='yandex_direct',target_ref='0',payload=payload,requested_by=101)
    assert json.loads(bound['payload_json'])['compliance_fingerprint']
    verified_ad_policy[0]['evidence_reference'] += ' changed'
    monkeypatch.setenv('GROWTH_AD_COMPLIANCE_POLICY_JSON',json.dumps(verified_ad_policy))
    with pytest.raises(ValueError,match='apply_policy_blocked'):
        gateway.decide_apply_request(request_id=bound['id'], decision='approve', decided_by=102, reason='test')


def test_exact_region_scope_rejects_spoofing_and_safe_stop_remains_available(verified_ad_policy):
    assert compliance.compliance_for_scope(provider='yandex_direct',placement='yandex_search',account='test-agency',region_id=47).allowed
    assert not compliance.compliance_for_scope(provider='yandex_direct',placement='yandex_search',account='test-agency',region_id=999).allowed
    assert not compliance.compliance_for_action('campaign_launch','yandex_direct',{'account':'test-agency','ad_provider':'vk_ads'}).allowed
    assert compliance.compliance_for_action('campaign_pause','yandex_direct',{}).allowed
    assert compliance.compliance_for_action('budget_change','yandex_direct',{'previous_weekly_minor':100,'weekly_budget_minor':99}).allowed
    assert not compliance.compliance_for_action('budget_change','yandex_direct',{'delta_minor':-1}).allowed


def test_paid_generation_does_not_dispatch_without_legal_scope(monkeypatch, verified_ad_policy):
    send = Mock()
    monkeypatch.setattr(visual,'_json',send)
    monkeypatch.delenv('GROWTH_AD_COMPLIANCE_POLICY_JSON')
    with pytest.raises(visual.VisualCreativeGatewayError,match='compliance'):
        visual.submit_visual(visual.VisualCreativeBrief(kind='image',prompt='test',country_code='RU'),scope_id='tenant-1',idempotency_key='test-legal-1')
    send.assert_not_called()
    monkeypatch.setenv('GROWTH_AD_COMPLIANCE_POLICY_JSON',json.dumps(verified_ad_policy))
    with pytest.raises(visual.VisualCreativeGatewayError,match='compliance'):
        visual.submit_visual(visual.VisualCreativeBrief(kind='image',prompt='test',country_code='US'),scope_id='tenant-1',idempotency_key='test-legal-2')
    send.assert_not_called()
