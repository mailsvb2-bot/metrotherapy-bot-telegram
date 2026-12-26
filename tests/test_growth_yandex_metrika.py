from __future__ import annotations

from dataclasses import dataclass

import pytest
import requests

from services import growth_autopilot
from services.growth_conversion_runtime_report import build_metrika_admin_report
from services.growth_goal_mapping import desired_site_goals, external_delivery_policy
from services.growth_yandex_metrika import MetrikaBlocked, MetrikaUnavailable, YandexMetrika


@dataclass
class Reply:
    body: dict
    status_code: int = 200

    def json(self):
        return self.body


def adapter(*replies):
    calls = []
    queue = list(replies)

    def transport(url, **kwargs):
        calls.append((url, kwargs))
        response = queue.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    return YandexMetrika(123, "test-secret", transport=transport), calls


def test_reconcile_counter_and_exact_goals():
    goals = [
        {"id": 4, "status": "Active", **desired_site_goals()[0]},
        {"id": 5, "name": "pricing_view", "type": "url", "conditions": []},
        {"id": 6, "name": "other", "type": "action", "conditions": [{"type": "action", "url": "vk_click"}]},
        {"id": 7, "name": "private text", "type": "action", "conditions": []},
        {"id": 8, "name": "vk_click", "type": "action", "conditions": [{"type": "action", "url": "vk_click"}]},
    ]
    cabinet, calls = adapter(Reply({"counter": {"id": 123, "status": "Active", "permission": "own"}}), Reply({"goals": goals}))
    result = cabinet.reconcile_goals()
    assert result["goals"]["cta_click"] == {"status": "verified", "id": 4}
    assert result["goals"]["pricing_view"] == {"status": "conflict"}
    assert result["goals"]["vk_click"] == {"status": "conflict"}
    assert result["goals"]["max_click"] == {"status": "missing"}
    assert not result["writes_allowed"]
    assert "private text" not in repr(result)
    assert [url for url, _ in calls] == [
        "https://api-metrika.yandex.net/management/v1/counter/123",
        "https://api-metrika.yandex.net/management/v1/counter/123/goals",
    ]
    assert all(c["headers"]["Authorization"] == "OAuth test-secret" and not c["allow_redirects"] for _, c in calls)
    assert "test-secret" not in repr(cabinet)


def test_wrong_counter_no_second_request():
    cabinet, calls = adapter(Reply({"counter": {"id": 321}}))
    with pytest.raises(MetrikaUnavailable, match="identity_unverified"):
        cabinet.reconcile_goals()
    assert len(calls) == 1


@pytest.mark.parametrize("status", [301, 401, 403, 429])
def test_no_retry_nontransient_response(status):
    cabinet, calls = adapter(Reply({}, status))
    with pytest.raises(MetrikaUnavailable, match=f"http_{status}"):
        cabinet.get_counter()
    assert len(calls) == 1


def test_bounded_safe_retry_and_no_secret_leak():
    cabinet, calls = adapter(requests.Timeout("test-secret"), Reply({"counter": {"id": 123, "status": "Active", "permission": "own"}}))
    assert cabinet.get_counter()["oauth_verified"]
    assert len(calls) == 2
    cabinet, calls = adapter(requests.Timeout("test-secret"), requests.Timeout("test-secret"))
    with pytest.raises(MetrikaUnavailable, match="metrika_transport_unavailable") as exc:
        cabinet.get_counter()
    assert "test-secret" not in str(exc.value)
    assert len(calls) == 2


def test_report_is_aggregate_not_delivery_proof():
    cabinet, calls = adapter(Reply({"totals": [1, 2], "data": [{"metrics": [1, 2], "dimensions": [{"name": "private"}]}], "sampled": False}))
    query = {"date1": "2026-12-01", "date2": "2026-12-02", "metrics": "ym:s:users,ym:s:goal4reaches"}
    assert cabinet.get_report(query) == {
        "counter_id": 123, "metrics": ["ym:s:users", "ym:s:goal4reaches"], "totals": [1, 2], "sampled": False,
        "rows_returned": 1, "provider_report_only": True, "conversion_delivery_confirmed": False,
    }
    assert calls[0][0] == "https://api-metrika.yandex.net/stat/v1/data"
    assert calls[0][1]["params"]["ids"] == 123
    with pytest.raises(MetrikaBlocked):
        cabinet.get_report({**query, "dimensions": "ym:s:clientID"})
    with pytest.raises(MetrikaBlocked):
        cabinet.get_report({**query, "filters": "client"})
    with pytest.raises(MetrikaBlocked):
        cabinet.get_report({**query, "metrics": "ym:s:pageViews"})
    assert len(calls) == 1


@pytest.mark.parametrize("status", ["PREPARED", "UPLOADED", "PROCESSED", "LINKAGE_FAILURE"])
def test_upload_readback_never_confirms_individual_conversion(status):
    cabinet, calls = adapter(Reply({"uploading": {"id": 37, "status": status}}))
    assert cabinet.get_upload_status(37) == {
        "upload_id": 37, "provider_status": status, "individual_conversion_confirmed": False,
    }
    assert calls[0][0].endswith("/offline_conversions/uploading/37")


def test_mutations_and_all_external_events_fail_closed(monkeypatch):
    cabinet, calls = adapter()
    monkeypatch.setenv("GROWTH_METRIKA_ENABLED", "true")
    monkeypatch.setenv("GROWTH_METRIKA_UPLOAD_ENABLED", "true")
    with pytest.raises(MetrikaBlocked):
        cabinet.create_goal(desired_site_goals()[0])
    with pytest.raises(MetrikaBlocked):
        cabinet.update_goal(12, desired_site_goals()[0])
    with pytest.raises(MetrikaBlocked):
        cabinet.upload_offline_conversions([{"event": "payment_success", "consent": True}])
    for event in ("demo_ack", "mood_score", "first_purchase", "payment_success", "bot_start", "cta_click"):
        for provider in ("yandex_metrika", "yandex_direct", "vk_ads"):
            assert external_delivery_policy(event, provider)[0] == "blocked"
    assert external_delivery_policy("mood_score", "yandex_metrika")[1] == "internal_only_sensitive_event"
    assert calls == []


def test_admin_explicit_readback_and_reauthorization(monkeypatch):
    cabinet, calls = adapter(
        Reply({"counter": {"id": 123, "status": "Active", "permission": "own"}}),
        Reply({"goals": [{"id": 4, "status": "Active", **desired_site_goals()[0]}]}),
        Reply({"totals": [7, 5, 2], "data": [], "sampled": False}),
    )
    monkeypatch.setattr(YandexMetrika, "from_env", lambda: cabinet)
    checks = []

    def authorize(staff_id):
        checks.append(staff_id)
        return True

    monkeypatch.setattr(growth_autopilot, "_require_provider_report", authorize)
    report = build_metrika_admin_report("all", staff_id=7)
    assert "cta_click: достижений 2" in report
    assert "blocked" in report
    assert len(checks) == 4 and len(calls) == 3


def test_admin_revoked_before_report_prevents_next_transport(monkeypatch):
    cabinet, calls = adapter(Reply({"counter": {"id": 123, "status": "Active", "permission": "own"}}), Reply({"goals": []}))
    monkeypatch.setattr(YandexMetrika, "from_env", lambda: cabinet)
    outcomes = iter([True, True, False])
    monkeypatch.setattr(growth_autopilot, "_require_provider_report", lambda _: next(outcomes))
    with pytest.raises(PermissionError):
        build_metrika_admin_report(staff_id=7)
    assert len(calls) == 2


def test_provider_owner_permission_is_verified_without_exposing_other_fields():
    cabinet, calls = adapter(Reply({"counter": {"id": 123, "status": "Active", "permission": "own", "owner_login": "private-owner", "measurement_tokens": ["private-token"]}}))
    result = cabinet.get_counter()
    assert result == {"counter_id": 123, "oauth_verified": True, "counter_status": "active", "counter_permission": "own", "owner_permission_verified": True}
    assert len(calls) == 1 and "private" not in repr(result)
    cabinet, _ = adapter(Reply({"counter": {"id": 123, "status": "Active", "permission": "view"}}))
    assert not cabinet.get_counter()["owner_permission_verified"]
    cabinet, calls = adapter(Reply({"counter": {"id": 123, "status": "Deleted", "permission": "own"}}))
    with pytest.raises(MetrikaUnavailable, match="counter_deleted"):
        cabinet.reconcile_goals()
    assert len(calls) == 1


@pytest.mark.parametrize("condition,status", [("action", "Active"), ("contain", "Active"), ("exact", "Archived"), ("exact", "Deleted"), ("exact", None)])
def test_nonexact_or_nonactive_goal_is_not_verified_and_never_mutated(condition, status):
    goal = {"id": 4, "name": "cta_click", "type": "action", "conditions": [{"type": condition, "url": "cta_click"}]}
    if status is not None:
        goal["status"] = status
    cabinet, calls = adapter(Reply({"counter": {"id": 123, "status": "Active", "permission": "own"}}), Reply({"goals": [goal]}))
    result = cabinet.reconcile_goals()
    assert result["goals"]["cta_click"] == {"status": "conflict"}
    assert not result["writes_allowed"] and len(calls) == 2
    assert desired_site_goals()[0]["conditions"] == [{"type": "exact", "url": "cta_click"}]


@pytest.mark.parametrize("rows,reason", [
    (None, "goals_unverified"), (["invalid"], "goal_unverified"),
    ([{"id": 0, "name": "x", "type": "action"}], "goal_identity_unverified"),
    ([{"id": 1, "name": "x", "type": "action"}, {"id": 1, "name": "y", "type": "action"}], "goal_inventory_ambiguous"),
])
def test_invalid_goal_inventory_never_permits_creation(rows, reason):
    cabinet, calls = adapter(Reply({"goals": rows}))
    with pytest.raises(MetrikaUnavailable, match=reason):
        cabinet.list_goals(strict_mutation=True)
    assert len(calls) == 1


@pytest.mark.parametrize("conditions,conflicts", [
    (None, "all"), ([], "all"), (["invalid"], "all"), ([{"type": "exact"}], "all"),
    ([{"type": "regexp", "url": "provider-private-pattern"}], "all"),
    ([{"type": "unknown", "url": "unconfirmed"}], "all"),
    ([{"type": "contain", "url": "click"}], "click"),
    ([{"type": "start", "url": "vk"}], "vk"),
])
def test_strict_goal_conflict_is_conservative_without_exposing_provider_names(conditions, conflicts):
    from services.growth_goal_mapping import SITE_GOALS

    row = {"id": 82, "name": "provider private goal", "type": "action", "status": "Active", "conditions": conditions}
    cabinet, calls = adapter(Reply({"counter": {"id": 123, "status": "Active", "permission": "own"}}), Reply({"goals": [row]}))
    result = cabinet.reconcile_goals(strict_mutation=True)
    for code in SITE_GOALS:
        expected = "conflict" if conflicts == "all" or conflicts in code else "missing"
        assert result["goals"][code]["status"] == expected
    assert "provider private" not in repr(result) and "provider-private-pattern" not in repr(result)
    assert len(calls) == 2


def test_read_retries_transient_http_but_rejects_malformed_and_nonretryable_errors():
    cabinet, calls = adapter(Reply({}, 503), Reply({"counter": {"id": 123, "status": "Active", "permission": "own"}}))
    assert cabinet.get_counter()["owner_permission_verified"] and len(calls) == 2
    cabinet, calls = adapter(requests.RequestException("fixture-secret"))
    with pytest.raises(MetrikaUnavailable, match="transport_unavailable") as exc:
        cabinet.get_counter()
    assert "fixture-secret" not in str(exc.value) and len(calls) == 1
    class InvalidJson:
        status_code = 200
        def json(self):
            raise ValueError("fixture-secret")
    cabinet, calls = adapter(InvalidJson())
    with pytest.raises(MetrikaUnavailable, match="invalid_json"):
        cabinet.get_counter()
    cabinet, calls = adapter(Reply({"errors": ["fixture-secret"]}))
    with pytest.raises(MetrikaUnavailable, match="response_unverified"):
        cabinet.get_counter()
    with pytest.raises(MetrikaBlocked, match="invalid_id"):
        YandexMetrika("123", "fixture")
    with pytest.raises(MetrikaBlocked, match="invalid_token"):
        YandexMetrika(123, "fixture token")
