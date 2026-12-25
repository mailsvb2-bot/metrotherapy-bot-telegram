from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from dataclasses import replace

import pytest
from services import growth_budget_reservations as budget, growth_apply_gateway as gateway
from services.db import db


def _claim(i: int) -> int:
    with db() as conn:
        row = conn.execute("""INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,payload_json,policy_json,status,requested_by,requested_at)
                VALUES(?,?,?,?,?,?,'approved',?,?) RETURNING id""", (f'weekly-test-{i}','campaign_launch','yandex_direct',str(i),'{}','{}',1,'2026-12-25T10:00:00+00:00')).fetchone()
        req = int(row[0])
        conn.execute("INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,claimed_at) VALUES(?,?,?,'claimed',?)", (req,2,f'yandex_direct:test-account:{i}','2026-12-25T10:00:00+00:00'))
    return req


def _evidence(now, *, version=1, spent=200000, commitment=300000, scopes=None):
    budget.record_weekly_observation(account='test-account', observed_at=now, confirmed_expenses_minor=spent,
                                      active_commitments_minor=commitment, digest='a'*64, proposed_commitments_minor=commitment,
                                      campaign_exposures_minor=scopes)
    day = now.astimezone(budget.ZoneInfo('Europe/Moscow')).date().isoformat()
    return budget.SpendEnvelope(provider='yandex_direct', account_digest=budget.account_digest('test-account'),scope='global',
        observed_day=day,observed_at=now,month_spent_minor=spent,day_spent_minor=0,month_required_minor=3000000,
        day_required_minor=commitment,weekly_gross_minor=500000,month_cap_minor=3000000,day_cap_minor=500000,
        provider_evidence_digest='b'*64,policy_version=version,week_start=budget.week_start(now),
        week_spent_minor=spent,week_commitments_minor=commitment,week_required_minor=spent+commitment,week_evidence_digest='a'*64)


def test_weekly_policy_version_history_lowering_and_unresolved_rollover(monkeypatch):
    monkeypatch.setattr(gateway,'require_campaign_operator',lambda actor, action: None)
    monkeypatch.setattr('services.admin.is_platform_admin',lambda actor: True)
    policy = budget.current_budget_policy()
    assert policy.weekly_limit_minor == 500000 and policy.timezone == 'Europe/Moscow' and policy.currency == 'RUB'
    assert not policy.automatic_budget_increase and not policy.emergency_stop
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first, second = _claim(1), _claim(2)
    e = _evidence(now)
    def reserve(data):
        req, i = data
        try:
            budget.reserve_execution(request_id=req, target_key=f'yandex_direct:test-account:{i}', envelope=e, now=now)
            return req
        except budget.BudgetAdmissionBlocked:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, ((first,1),(second,2))))
    winner, = [r for r in results if r is not None]
    loser = second if winner == first else first
    new = budget.change_budget_policy(expected_version=1, actor_id=1, weekly_limit_minor=400000)
    assert new['policy']['weekly_limit_minor'] == 400000 and new['policy']['version'] == 2
    assert new['needs_reduction'] is True and new['available_minor'] is None
    assert new['history'][0]['actor_id'] == 1 and len(new['history']) == 2
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.change_budget_policy(expected_version=1,actor_id=1,weekly_limit_minor=600000)
    # The uncertain prior hold survives a new week, regardless of expiry/date.
    with db() as conn:
        conn.execute("UPDATE growth_apply_executions SET status='unknown' WHERE request_id=?",(winner,))
    later = now + timedelta(days=7)
    new_e = _evidence(later,version=2,spent=0,commitment=100000)
    with pytest.raises(budget.BudgetAdmissionBlocked,match='неподтверждённый'):
        budget.reserve_execution(request_id=loser,target_key=f'yandex_direct:test-account:{2 if loser==second else 1}',envelope=new_e,now=later)
    # Only a verified reconciliation releases old unknown exposure.
    with db() as conn:
        conn.execute("UPDATE growth_apply_executions SET status='verified' WHERE request_id=?",(winner,))
    budget.reserve_execution(request_id=loser,target_key=f'yandex_direct:test-account:{2 if loser==second else 1}',envelope=new_e,now=later)
    stopped = budget.change_budget_policy(expected_version=2,actor_id=1,emergency_stop=True)
    assert stopped['policy']['emergency_stop'] is True
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.assert_current_policy(2)


def test_weekly_requires_fresh_observation_and_exact_policy(monkeypatch):
    monkeypatch.setattr(gateway,'require_campaign_operator',lambda actor, action: None)
    monkeypatch.setattr('services.admin.is_platform_admin',lambda actor: True)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    claim = _claim(1)
    e = _evidence(now,spent=200000,commitment=300001)
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.reserve_execution(request_id=claim,target_key='yandex_direct:test-account:1',envelope=e,now=now)
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.reserve_execution(request_id=claim,target_key='yandex_direct:test-account:1',envelope=replace(e,week_required_minor=500000),now=now)
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.record_weekly_observation(account='other',observed_at=now,confirmed_expenses_minor=0,active_commitments_minor=0,digest='c'*64)
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.change_budget_policy(expected_version=1,actor_id=1,weekly_limit_minor=0)


def test_global_policy_owner_requires_platform_admin_even_with_budget_permission(monkeypatch):
    monkeypatch.setattr(gateway, 'require_campaign_operator', lambda actor, action: None)
    monkeypatch.setattr('services.admin.is_platform_admin', lambda actor: False)
    with pytest.raises(PermissionError):
        budget.change_budget_policy(expected_version=1, actor_id=1, weekly_limit_minor=600000)
    assert budget.current_budget_policy().weekly_limit_minor == 500000


def _admin(monkeypatch):
    monkeypatch.setattr(gateway, 'require_campaign_operator', lambda actor, action: None)
    monkeypatch.setattr('services.admin.is_platform_admin', lambda actor: True)


@pytest.mark.parametrize("selector,low,exact,reason", [
    ("day", 299999, 300000, "Дневной"),
    ("month", 2999999, 3000000, "Недельный"),
    ("provider:yandex_direct", 499999, 500000, "площадки"),
    ("campaign:yandex_direct:" + budget.account_digest("test-account") + ":1", 249999, 250000, "кампании"),
])
def test_dynamic_scope_limit_enforced_inside_same_atomic_reservation(monkeypatch, selector, low, exact, reason):
    _admin(monkeypatch)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    claim = _claim(1)
    first = budget.change_budget_limit(expected_version=1, actor_id=1, selector=selector, limit_minor=low)
    assert first["policy"]["weekly_limit_minor"] == 500000 and first["local_limits"][selector] == low
    assert first["local_limits_history"][0]["previous_limit_minor"] is None
    envelope = _evidence(now, version=2, scopes={1:250000, 2:250000})
    with pytest.raises(budget.BudgetAdmissionBlocked, match=reason):
        budget.reserve_execution(request_id=claim,target_key="yandex_direct:test-account:1",envelope=envelope,now=now)
    second=budget.change_budget_limit(expected_version=2, actor_id=1, selector=selector, limit_minor=exact)
    assert second["local_limits_history"][0]["previous_limit_minor"] == low
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.reserve_execution(request_id=claim,target_key="yandex_direct:test-account:1",envelope=envelope,now=now)
    envelope = _evidence(now, version=3, scopes={1:250000,2:250000})
    budget.reserve_execution(request_id=claim,target_key="yandex_direct:test-account:1",envelope=envelope,now=now)
    saved=budget.read_budget_admin_snapshot()
    assert saved["policy"]["weekly_limit_minor"]==500000 and saved["available_minor"] is None
    assert saved["local_limits"][selector] == exact and saved["active_reservations"] == 1


def test_product_scope_unknown_blocks_and_can_be_explicitly_removed_without_increasing_global_budget(monkeypatch):
    _admin(monkeypatch)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    claim = _claim(1)
    saved=budget.change_budget_limit(expected_version=1,actor_id=1,selector="product:audio",limit_minor=100000)
    assert saved["local_limits"] == {"product:audio":100000}
    envelope=_evidence(now,version=2,scopes={1:250000,2:250000})
    with pytest.raises(budget.BudgetAdmissionBlocked,match="привязки"):
        budget.reserve_execution(request_id=claim,target_key="yandex_direct:test-account:1",envelope=envelope,now=now)
    saved=budget.change_budget_limit(expected_version=2,actor_id=1,selector="product:audio",limit_minor=None)
    assert saved["local_limits"] == {}
    assert saved["local_limits_history"][0]["new_limit_minor"] is None
    budget.change_budget_limit(expected_version=3,actor_id=1,selector="generation",limit_minor=1)
    envelope=_evidence(now,version=4,scopes={1:250000,2:250000})
    budget.reserve_execution(request_id=claim,target_key="yandex_direct:test-account:1",envelope=envelope,now=now)
    assert budget.current_budget_policy().weekly_limit_minor == 500000


def test_scope_missing_or_drift_and_concurrent_owner_edits_fail_closed(monkeypatch):
    _admin(monkeypatch)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    claim = _claim(1)
    selector="campaign:yandex_direct:"+budget.account_digest("test-account")+":1"
    def edit(n):
        try:
            budget.change_budget_limit(expected_version=1, actor_id=1, selector=selector, limit_minor=n)
            return True
        except budget.BudgetAdmissionBlocked:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(edit, (300000,400000))) == 1
    assert budget.current_budget_policy().version == 2
    with pytest.raises(budget.BudgetAdmissionBlocked,match="разбивка"):
        _evidence(now,version=2,scopes={1:1})
    for scopes in (None,{2:500000}):
        envelope = _evidence(now,version=2,scopes=scopes)
        with pytest.raises(budget.BudgetAdmissionBlocked):
            budget.reserve_execution(request_id=claim,target_key="yandex_direct:test-account:1",envelope=envelope,now=now)
    envelope = _evidence(now,version=2,scopes={1:250000,2:250000})
    with db() as conn:
        conn.execute("UPDATE growth_budget_scope_observation SET evidence_digest=?",("c"*64,))
    with pytest.raises(budget.BudgetAdmissionBlocked,match="отдельных"):
        budget.reserve_execution(request_id=claim,target_key="yandex_direct:test-account:1",envelope=envelope,now=now)
    monkeypatch.setattr('services.admin.is_platform_admin', lambda actor: False)
    with pytest.raises(PermissionError):
        budget.change_budget_limit(expected_version=2, actor_id=1, selector=selector, limit_minor=None)
