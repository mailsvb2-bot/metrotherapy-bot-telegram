from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import growth_budget_reservations as budget, growth_apply_gateway as gateway
from services.db import db
from services.growth_yandex_campaigns import CampaignBlocked


def _claims(*accounts: str) -> list[int]:
    ids = []
    with db() as conn:
        for index, account in enumerate(accounts, 1):
            row = conn.execute("""INSERT INTO growth_apply_requests(
                    request_key,action_type,target_platform,target_ref,payload_json,policy_json,status,requested_by,requested_at)
                VALUES(?,?,?,?,?,?,'approved',?,?) RETURNING id""",
                (f"budget-native-{index}", "campaign_launch", "yandex_direct", str(index), "{}", "{}", 101, "2026-12-25T10:00:00+00:00")).fetchone()
            number = int(row[0])
            conn.execute("""INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,claimed_at)
                VALUES(?,?,?,'claimed',?)""",
                (number, 102, f"yandex_direct:{account}:{index}", "2026-12-25T10:00:00+00:00"))
            ids.append(number)
    return ids


def envelope(account="account-one", now=None):
    observed = now or datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
    return budget.SpendEnvelope(
        provider="yandex_direct", account_digest=budget.account_digest(account), scope="global",
        observed_day=observed.date().isoformat(), observed_at=observed,
        month_spent_minor=1000, day_spent_minor=100, month_required_minor=75200,
        day_required_minor=12300, weekly_gross_minor=12200, month_cap_minor=100000,
        day_cap_minor=20000, provider_evidence_digest=budget.evidence_digest({1: 1000}, {1: 100}, (), requested_weekly_minor=10000),
    )


def test_atomic_reservations_across_accounts_and_crash_unresolved_across_months():
    ids = _claims("account-one", "account-two")
    now = envelope().observed_at
    def try_reserve(index):
        account = ("account-one", "account-two")[index]
        try:
            budget.reserve_execution(request_id=ids[index], target_key=f"yandex_direct:{account}:{index+1}",
                                     envelope=envelope(account), now=now)
            return True
        except budget.BudgetAdmissionBlocked:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcome = list(pool.map(try_reserve, (0, 1)))
    assert outcome.count(True) == 1
    winner = outcome.index(True)
    loser = 1-winner
    now2 = datetime(2027, 1, 10, 10, tzinfo=timezone.utc)
    with db() as conn:
        conn.execute("UPDATE growth_apply_executions SET status='unknown' WHERE request_id=?", (ids[winner],))
    account = ("account-one", "account-two")[loser]
    with pytest.raises(budget.BudgetAdmissionBlocked, match="неподтверждённый"):
        budget.reserve_execution(request_id=ids[loser], target_key=f"yandex_direct:{account}:{loser+1}",
                                 envelope=envelope(account, now2), now=now2)
    assert budget.budget_snapshot()["active_reservations"] == 1
    # In production the existing provider reconciliation owns the transition.
    # This fixture represents its verified readback, not a time-based release.
    with db() as conn:
        conn.execute("UPDATE growth_apply_executions SET status='verified' WHERE request_id=?", (ids[winner],))
    budget.reserve_execution(request_id=ids[loser], target_key=f"yandex_direct:{account}:{loser+1}",
                             envelope=envelope(account, now2), now=now2)
    with db() as conn:
        rows = conn.execute("SELECT COUNT(*) FROM growth_budget_reservations").fetchone()
    assert rows[0] == 2 and budget.budget_snapshot()["active_reservations"] == 1


@pytest.mark.parametrize("changes", [
    {"provider": "vk_ads"}, {"month_cap_minor": 100}, {"day_cap_minor": 100},
    {"day_spent_minor": None}, {"provider_evidence_digest": "bad"}, {"weekly_gross_minor": 0},
    {"month_spent_minor": -1}, {"day_spent_minor": 2000},
    {"observed_day": "2026-12-24"}, {"scope": "unknown"},
])
def test_malformed_or_insufficient_budget_evidence_never_records(changes):
    request_id, = _claims("account-one")
    observed = envelope()
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.reserve_execution(request_id=request_id, target_key="yandex_direct:account-one:1",
                                 envelope=replace(observed, **changes), now=observed.observed_at)
    assert budget.budget_snapshot()["latest_observation"] is None


def test_stale_wrong_account_or_replayed_reserve_denied():
    request_id, = _claims("account-one")
    observed = envelope()
    with pytest.raises(budget.BudgetAdmissionBlocked, match="устарели"):
        budget.reserve_execution(request_id=request_id, target_key="yandex_direct:account-one:1", envelope=observed,
                                 now=observed.observed_at + timedelta(seconds=121))
    with pytest.raises(budget.BudgetAdmissionBlocked, match="владеет"):
        budget.reserve_execution(request_id=request_id, target_key="yandex_direct:account-one:1",
                                 envelope=envelope("wrong"), now=observed.observed_at)
    budget.reserve_execution(request_id=request_id, target_key="yandex_direct:account-one:1", envelope=observed,
                             now=observed.observed_at)
    with pytest.raises(budget.BudgetAdmissionBlocked):
        budget.reserve_execution(request_id=request_id, target_key="yandex_direct:account-one:1", envelope=observed,
                                 now=observed.observed_at)
    result = budget.budget_snapshot()
    assert result["external_spend_verified_now"] is False
    assert result["latest_observation"]["month_spent_minor"] == 1000
    assert "account-one" not in repr(result)
    assert "Требуемый резерв на тот момент" in budget.format_budget_snapshot(result)


def test_production_no_global_budget_and_unknown_visual_are_not_implicitly_authorized(monkeypatch):
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.delenv("GROWTH_MONTHLY_BUDGET_MINOR", raising=False)
    monkeypatch.delenv("GROWTH_DAILY_BUDGET_MINOR", raising=False)
    assert budget.visual_budget_block_reason() == "visual_global_budget_reservation_unavailable"
    with monkeypatch.context() as missing:
        def unavailable(**kwargs):
            raise budget.BudgetAdmissionBlocked("missing weekly migration")
        missing.setattr(gateway, "current_budget_policy", unavailable)
        missing.setattr(budget, "current_budget_policy", unavailable)
        assert budget.visual_budget_block_reason() == "visual_global_budget_not_configured"
        with pytest.raises(CampaignBlocked, match="общий месячный"):
            gateway._global_spend_limits()
    assert gateway._global_spend_limits()[1] == 500000
    monkeypatch.setenv("GROWTH_MONTHLY_BUDGET_MINOR", "100000")
    monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "50000")
    assert budget.visual_budget_block_reason() == "visual_global_budget_reservation_unavailable"
    monkeypatch.setenv("GROWTH_TELEGRAM_ADS_ENABLED", "true")
    with pytest.raises(CampaignBlocked, match="провайдеров"):
        gateway._global_spend_limits()


@pytest.mark.asyncio
async def test_budget_button_is_read_only_private_and_rechecks_role(monkeypatch):
    from handlers.admin_inline_common import AdminCtx
    from handlers.admin_reports import growth_autopilot as ui
    from services import growth_autopilot

    ctx = AdminCtx(uid=101, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot"})
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(ui, "safe_answer_callback", answer)
    monkeypatch.setattr(growth_autopilot, "_require_provider_report", lambda uid: uid == 101)
    cb = SimpleNamespace(data="admin:growth:autopilot:spend", message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    assert await ui.run(cb, None, ctx, None)
    assert "Денежный резерв" in edit.await_args.args[1] or "денежный резерв" in edit.await_args.args[1]
    cb.message.chat.type = "group"
    assert await ui.run(cb, None, ctx, None)
    assert answer.await_count == 1 and edit.await_count == 1
    cb.message.chat.type = "private"
    def forbidden(*args):
        raise PermissionError
    monkeypatch.setattr(growth_autopilot, "_require_provider_report", forbidden)
    assert await ui.run(cb, None, ctx, None)
    assert answer.await_count == 2 and edit.await_count == 1


def test_unverified_disabled_provider_with_credentials_and_caps_reported_not_zero(monkeypatch):
    monkeypatch.setenv("GROWTH_VK_ADS_ENABLED", "0")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCESS_TOKEN", "synthetic-only")
    monkeypatch.setenv("GROWTH_MONTHLY_BUDGET_MINOR", "123400")
    monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "0")
    result = budget.budget_snapshot()
    assert result["global_month_cap_minor"] == 123400 and result["global_day_cap_minor"] is None
    assert "vk_ads" in result["unverified_provider_sources"]
    assert "Неподтверждённые обязательства: vk_ads" in budget.format_budget_snapshot(result)
    assert "Платная генерация/рендер: заблокированы" in budget.format_budget_snapshot(result)
    with pytest.raises(CampaignBlocked):
        gateway._global_spend_limits()


def test_reserve_missing_schema_does_not_dispatch_and_snapshot_unknown(monkeypatch):
    request_id, = _claims("account-one")
    observed = envelope()
    monkeypatch.setattr(budget, "table_exists", lambda *args: False)
    with pytest.raises(budget.BudgetAdmissionBlocked, match="миграция"):
        budget.reserve_execution(request_id=request_id, target_key="yandex_direct:account-one:1", envelope=observed,
                                 now=observed.observed_at)
    assert budget.budget_snapshot()["available"] is False
    assert budget.budget_snapshot()["active_reservations"] is None


def test_bad_request_id_legacy_scope_in_production_and_storage_failure_are_closed(monkeypatch):
    observed = envelope()
    with pytest.raises(budget.BudgetAdmissionBlocked, match="Нет действующей"):
        budget.reserve_execution(request_id=0, target_key="yandex_direct:account-one:1", envelope=observed,
                                 now=observed.observed_at)
    request_id, = _claims("account-one")
    monkeypatch.setenv("APP_ENV", "production")
    legacy = replace(observed, scope="direct_only", day_spent_minor=None, day_required_minor=None, day_cap_minor=None)
    with pytest.raises(budget.BudgetAdmissionBlocked, match="общий дневной"):
        budget.reserve_execution(request_id=request_id, target_key="yandex_direct:account-one:1", envelope=legacy,
                                 now=observed.observed_at)
    def failed_db():
        raise OSError("synthetic storage unavailable")
    monkeypatch.setattr(budget, "db", failed_db)
    result = budget.budget_snapshot()
    assert result["available"] is False and result["latest_observation"] is None


@pytest.mark.parametrize("reason", ["negative_month", "day_unconfirmed", "day_incomplete"])
def test_account_wide_provider_evidence_never_assumes_missing_spend_zero(monkeypatch, reason):
    from services.growth_yandex_campaigns import CampaignUnconfirmed
    monkeypatch.setenv("GROWTH_MONTHLY_BUDGET_MINOR", "10000000")
    monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "1000000")
    monkeypatch.setattr(gateway, "_require_no_other_budget_execution", lambda **kwargs: None)

    def daily(*args, **kwargs):
        if reason == "day_unconfirmed":
            raise CampaignUnconfirmed("synthetic incomplete")
        return ({2: 100}, frozenset({1, 2})) if reason == "day_incomplete" else ({1: 100}, frozenset({1}))
    adapter = SimpleNamespace(account="test", token="synthetic-budget-fixture-token",
                              monthly_spend_admission=lambda *args: ({1: -10 if reason == "negative_month" else 100}, frozenset({1}), ()),
                              weekly_budget_admission=lambda *args: ({1: 100}, {}), monthly_spend=daily)
    with pytest.raises(CampaignBlocked):
        gateway._check_monthly_spend_before_write("campaign_launch", {"weekly_budget_minor": 10000}, adapter,
                                                 "10000000", request_id=1, campaign_id=1)
    assert budget.budget_snapshot()["latest_observation"] is None
