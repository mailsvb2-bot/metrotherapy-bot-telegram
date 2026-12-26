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


def test_dynamic_scope_legacy_month_cap_and_corrupt_persisted_policy_fail_closed(monkeypatch):
    _admin(monkeypatch)
    with db() as conn:
        conn.execute("UPDATE growth_budget_policy SET monthly_limit_minor=1000000 WHERE id=1")
    saved=budget.change_budget_limit(expected_version=1,actor_id=1,selector="month",limit_minor=1500000)
    assert saved["policy"]["monthly_limit_minor"]==1000000
    assert saved["local_limits"]["month"]==1500000
    cleared=budget.change_budget_limit(expected_version=2,actor_id=1,selector="month",limit_minor=None)
    assert cleared["policy"]["monthly_limit_minor"]==1000000
    assert cleared["local_limits"]=={}
    for selector,limit in (("bad",10),("day",0),("day",True),("day",10**12+1)):
        with pytest.raises(budget.BudgetAdmissionBlocked,match="Некорректный"):
            budget.change_budget_limit(expected_version=3,actor_id=1,selector=selector,limit_minor=limit)
    with pytest.raises(budget.BudgetAdmissionBlocked,match="запрошенном состоянии"):
        budget.change_budget_limit(expected_version=3,actor_id=1,selector="day",limit_minor=None)
    with db() as conn:
        conn.execute("INSERT INTO growth_budget_limits VALUES(?,?,?)",("unsupported_scope",1000,3))
    with pytest.raises(budget.BudgetAdmissionBlocked,match="конфигурация"):
        budget.current_budget_policy()
    assert budget.read_budget_admin_snapshot()["available"] is False
    with db() as conn:
        conn.execute("DELETE FROM growth_budget_limits WHERE selector='unsupported_scope'")
        conn.execute("DROP TABLE growth_budget_limits")
    monkeypatch.setenv("GROWTH_EXECUTION_MODE","approval_required")
    with pytest.raises(budget.BudgetAdmissionBlocked,match="миграция"):
        budget.current_budget_policy()
    assert budget.read_budget_admin_snapshot()["available"] is False


@pytest.mark.parametrize("tamper",["invalid_json","wrong_total","foreign_account"])
def test_scoped_budget_refuses_incomplete_or_corrupt_observations(monkeypatch,tamper):
    _admin(monkeypatch)
    now=datetime.now(timezone.utc).replace(microsecond=0)
    claim=_claim(1)
    account=budget.account_digest("foreign-account" if tamper=="foreign_account" else "test-account")
    selector="campaign:yandex_direct:"+account+":1"
    budget.change_budget_limit(expected_version=1,actor_id=1,selector=selector,limit_minor=300000)
    e=_evidence(now,version=2,scopes={1:250000,2:250000})
    if tamper!="foreign_account":
        with db() as conn:
            conn.execute("UPDATE growth_budget_scope_observation SET campaign_exposures_json=?",
                         ("{invalid" if tamper=="invalid_json" else '{"1":100,"2":100}',))
    with pytest.raises(budget.BudgetAdmissionBlocked,match="отдельных|отсутствует"):
        budget.reserve_execution(request_id=claim,target_key="yandex_direct:test-account:1",envelope=e,now=now)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_budget_reservations").fetchone()[0]==0


def test_weekly_observation_rejects_bad_inputs_stale_replay_and_unknown_available(monkeypatch):
    _admin(monkeypatch)
    now=datetime.now(timezone.utc).replace(microsecond=0)
    args=dict(account="test-account",observed_at=now,confirmed_expenses_minor=100000,
              active_commitments_minor=200000,digest="a"*64,proposed_commitments_minor=200000)
    for overrides in ({"observed_at":now.replace(tzinfo=None)}, {"digest":"bad"}, {"active_commitments_minor":-1},
                      {"campaign_exposures_minor":{"1":300000}}, {"campaign_exposures_minor":{1:-1}}):
        with pytest.raises(budget.BudgetAdmissionBlocked):
            budget.record_weekly_observation(**{**args,**overrides})
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "test-account")
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN", "weekly-fixture-token")
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN_SCOPE", "direct:api")
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", raising=False)
    args["credential_digest"] = budget.budget_credential_digest("test-account", "weekly-fixture-token")
    budget.record_weekly_observation(**args)
    assert budget.read_budget_admin_snapshot()["available_minor"]==200000
    with pytest.raises(budget.BudgetAdmissionBlocked,match="более свежее"):
        budget.record_weekly_observation(**{**args,"observed_at":now-timedelta(seconds=1)})
    claim=_claim(1)
    envelope=_evidence(now,spent=100000,commitment=200000,scopes={1:300000})
    with pytest.raises(budget.BudgetAdmissionBlocked,match="заявк"):
        budget.reserve_execution(request_id=0,target_key="yandex_direct:test-account:1",envelope=envelope,now=now)
    with pytest.raises(budget.BudgetAdmissionBlocked,match="резервом"):
        budget.reserve_execution(request_id=claim,target_key="yandex_direct:foreign:1",envelope=envelope,now=now)
    snap=budget.read_budget_admin_snapshot()
    assert snap["pending_without_reservation"]==1 and snap["available_minor"] is None


def test_weekly_budget_projection_requires_current_sealed_credential_and_never_refreshes(monkeypatch):
    from services.growth_autopilot_core import budget_admission_context, diagnose_growth_snapshot
    from services.admin_growth_budget_ui import format_snapshot
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "test-account")
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN", "weekly-fixture-token")
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN_SCOPE", "direct:api")
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", raising=False)
    monkeypatch.setattr("requests.post", lambda *a, **k: pytest.fail("read-only projection made a network request"))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    values = dict(account="test-account", observed_at=now, confirmed_expenses_minor=400000,
                  active_commitments_minor=50000, digest="a"*64, proposed_commitments_minor=50000)
    budget.record_weekly_observation(**values)
    legacy = budget.read_budget_admin_snapshot()
    assert legacy["observation_scope"] == "UNSEALED_HISTORICAL" and legacy["available_minor"] is None
    assert legacy["confirmed_expenses_minor"] == 400000 and legacy["thresholds"]["spent_percent"] is None
    binding = budget.budget_credential_digest("test-account", "weekly-fixture-token")
    budget.record_weekly_observation(**values, credential_digest=binding)
    current = budget.read_budget_admin_snapshot()
    assert current["observation_scope"] == "CURRENT_BINDING" and current["available_minor"] == 50000
    assert current["thresholds"] == {"spent_percent": 80, "allocated_percent": 90, "spent_band": 80, "allocated_band": 90}
    rendered = format_snapshot(current)
    assert "расходы 80%, расходы и обязательства 90%" in rendered and binding not in rendered
    context = budget_admission_context(current)
    assert any(row["kind"] == "advertising_budget_threshold" and not row["autopilot_can_apply_now"]
               for row in diagnose_growth_snapshot({"budget_readiness": context}))
    for key, value, expected in (("GROWTH_YANDEX_TOKEN", "different-token", "CREDENTIAL_CHANGED"),
                                 ("GROWTH_YANDEX_CLIENT_LOGIN", "other-account", "ACCOUNT_CHANGED"),
                                 ("GROWTH_YANDEX_TOKEN_SCOPE", "metrika:read", "CURRENT_CREDENTIAL_UNAVAILABLE")):
        with monkeypatch.context() as m:
            m.setenv(key, value)
            view = budget.read_budget_admin_snapshot()
            assert view["observation_scope"] == expected and view["available_minor"] is None
            assert view["thresholds"]["spent_band"] is None
            assert budget_admission_context(view)["state"] == "EVIDENCE_UNAVAILABLE"
            assert "Пороги 80/90/100%: совокупные расходы или обязательства не подтверждены" in format_snapshot(view)
    with monkeypatch.context() as m:
        m.setenv("GROWTH_VK_ADS_ENABLED", "1")
        view = budget.read_budget_admin_snapshot()
        assert view["available_minor"] is None and view["thresholds"]["allocated_percent"] is None
    with db() as conn:
        assert conn.execute("SELECT credential_digest FROM growth_budget_weekly_observation WHERE id=1").fetchone()[0] == binding


@pytest.mark.parametrize("spent,committed,spent_band,allocated_band", [
    (399999,0,0,0), (400000,49999,80,80), (400000,50000,80,90),
    (449999,50000,80,90), (450000,50000,90,100), (500000,0,100,100), (501000,0,100,100),
])
def test_exact_budget_utilization_thresholds_do_not_round_up(spent, committed, spent_band, allocated_band):
    snapshot = {"available":True,"observation_scope":"CURRENT_BINDING","policy":{"weekly_limit_minor":500000},
                "confirmed_expenses_minor":spent,"active_commitments_minor":committed}
    result=budget.budget_thresholds(snapshot)
    assert result["spent_band"]==spent_band and result["allocated_band"]==allocated_band
    assert result["spent_percent"]==100*spent//500000 and result["allocated_percent"]==100*(spent+committed)//500000
    for changes in ({"observation_scope":"STALE_HISTORICAL"},{"unverified_provider_sources":["vk_ads"]},
                    {"confirmed_expenses_minor":None},{"active_commitments_minor":-1}):
        assert all(value is None for value in budget.budget_thresholds({**snapshot,**changes}).values())
