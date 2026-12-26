from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services import growth_apply_gateway as gateway
from services import growth_autopilot as autopilot
from services import growth_vk_campaigns as vk
from services import growth_yandex_campaigns as direct


@pytest.fixture
def provider(monkeypatch):
    cabinet = direct.YandexCampaigns("test", "token-unused", frozenset({17}), 100_000)
    monkeypatch.setattr(gateway, "_campaign_adapter", lambda: cabinet)
    monkeypatch.setattr(direct.YandexCampaigns, "from_env", lambda: cabinet)
    monkeypatch.setattr(autopilot, "_require_provider_report", lambda uid: uid == 1)
    campaign = {"Id": 17, "Name": "Campaign", "Currency": "RUB", "State": "ON", "Status": "ACCEPTED",
                "StatusPayment": "ALLOWED", "Type": "UNIFIED_CAMPAIGN"}
    calls = []

    def post(url, *, json, **kwargs):
        assert not kwargs["allow_redirects"]
        params = json["params"]
        calls.append((url, params))
        if url.endswith("/campaigns"):
            rows = [campaign]
            if "States" in params["SelectionCriteria"]:
                rows = [campaign, {**campaign, "Id": 18}]
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": rows}})
        if url.endswith("/adgroups"):
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"AdGroups": [
                {"Id": 21, "CampaignId": 17, "Name": "Group", "Type": "UNIFIED_AD_GROUP", "Status": "ACCEPTED"}]}})
        if url.endswith("/ads"):
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Ads": [
                {"Id": 31, "CampaignId": 17, "AdGroupId": 21, "Type": "TEXT_AD", "State": "ON", "Status": "ACCEPTED"}]}})
        assert url.endswith("/reports")
        fields = params["FieldNames"]
        assert params["SelectionCriteria"]["Filter"][0]["Values"] == ["17"]
        assert params["IncludeVAT"] == "YES"
        mapping = {"CampaignId": "17", "AdGroupId": "21", "AdId": "31", "CriteriaId": "41",
                   "CriteriaType": "KEYWORD", "AdNetworkType": "AD_NETWORK", "Placement": "example.org",
                   "Impressions": "100", "Clicks": "7", "Cost": "15.25"}
        return SimpleNamespace(status_code=200, content=("\t".join(fields) + "\n" +
                "\t".join(mapping[f] for f in fields) + "\n").encode())
    monkeypatch.setattr(direct.requests, "post", post)
    return cabinet, calls


def test_inventory_uses_owner_scope_without_granting_write_access(provider):
    _, calls = provider
    owner = gateway.read_provider_campaign_inventory(staff_id=1)
    assert owner["account_scope"] and owner["write_supported"] and not owner["write_authorized"]
    assert [(row["campaign_id"], row["manageable"]) for row in owner["campaigns"]] == [(17, True), (18, False)]
    limited = gateway.read_provider_campaign_inventory(staff_id=2)
    assert not limited["account_scope"] and len(limited["campaigns"]) == 1
    assert "States" in calls[0][1]["SelectionCriteria"]
    assert calls[1][1]["SelectionCriteria"] == {"Ids": [17]}


def test_read_inventory_insights_no_mutation_and_exact_dimensions(provider):
    _, calls = provider
    result = gateway.read_provider_campaign_insights(staff_id=1, campaign_id=17)
    assert result["totals"] == {"impressions": 100, "clicks": 7, "spend_minor": 1525, "ctr_pct": 7.0, "cpc_minor": 217.86}
    assert result["ads"][0]["ad_id"] == 31 and result["ad_performance"][0]["ad_id"] == 31
    assert result["keyword_performance"][0]["criterion_type"] == "KEYWORD"
    assert result["placement_performance"][0]["placement"] == "example.org"
    assert result["provider_conversions"] == "not_requested_privacy" and not result["write_authorized"]
    assert {params["ReportType"] for url, params in calls if url.endswith("/reports")} == {
        "CAMPAIGN_PERFORMANCE_REPORT", "AD_PERFORMANCE_REPORT", "CRITERIA_PERFORMANCE_REPORT", "CUSTOM_REPORT"}
    with pytest.raises(direct.CampaignBlocked):
        gateway.read_provider_campaign_insights(staff_id=1, campaign_id=18)


def test_reports_reject_foreign_duplicate_or_pending(provider, monkeypatch):
    cabinet, _ = provider
    original = direct.requests.post
    header = b"CampaignId\tAdGroupId\tAdId\tImpressions\tClicks\tCost\n"
    for content, code in [(header + b"18\t21\t31\t10\t1\t1\n", 200),
                          (header + b"17\t21\t31\t10\t1\t1\n17\t21\t31\t10\t1\t1\n", 200),
                          (header, 202)]:
        def post(url, **kwargs):
            return SimpleNamespace(status_code=code, content=content) if url.endswith("/reports") else original(url, **kwargs)
        monkeypatch.setattr(direct.requests, "post", post)
        with pytest.raises(direct.CampaignUnconfirmed):
            cabinet.get_ad_performance(17, date(2026, 12, 1), date(2026, 12, 2))


def test_revoked_scope_and_vk_never_queries_provider(provider, monkeypatch):
    _, calls = provider
    monkeypatch.setenv("GROWTH_VK_ADS_ENABLED", "true")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCESS_TOKEN", "secret")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID", "42")
    status = vk.configuration_status()
    assert status["credentials_configured"] and not status["contract_verified"] and not status["write_supported"]
    assert "secret" not in repr(status)
    with pytest.raises(direct.CampaignBlocked):
        gateway.read_provider_campaign_inventory(staff_id=1, provider="vk_ads")
    assert calls == []
    monkeypatch.setattr(autopilot, "_require_provider_report", Mock(side_effect=[True, False]))
    with pytest.raises(PermissionError):
        gateway.read_provider_campaign_inventory(staff_id=1)
    assert len(calls) == 1


def test_global_budget_admission_daily_monthly_and_unknown_sources(monkeypatch):
    monkeypatch.setenv("GROWTH_MONTHLY_BUDGET_MINOR", "100000")
    monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "20000")
    monkeypatch.setattr(gateway, "_require_no_other_budget_execution", lambda **kw: None)
    # August 2026 spans six Moscow calendar weeks; never depend on the date CI runs.
    monkeypatch.setattr(gateway, "_utc_now", lambda: datetime(2026, 8, 1, 12, tzinfo=timezone.utc))
    adapter = SimpleNamespace(account="test", token="synthetic-budget-fixture-token",
                              monthly_spend_admission=lambda *a: ({17: 100}, frozenset({17}), ()),
                              weekly_budget_admission=lambda *a: ({17: 100}, {}),
                              monthly_spend=lambda *a, **k: ({17: 100}, frozenset({17})))
    def admit():
        return gateway._check_monthly_spend_before_write("campaign_launch", {"weekly_budget_minor": 10000},
                                                        adapter, "100000", request_id=1, campaign_id=17)
    receipt = admit()
    assert receipt.week_spent_minor == 100
    assert receipt.week_commitments_minor == 12100
    assert receipt.day_required_minor == 12200  # no double counting today's confirmed expense
    assert receipt.month_required_minor == 73300
    monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "12199")
    with pytest.raises(direct.CampaignBlocked, match="дневного"):
        admit()
    monkeypatch.setenv("GROWTH_MONTHLY_BUDGET_MINOR", "73299")
    with pytest.raises(direct.CampaignBlocked, match="месячный"):
        admit()
    monkeypatch.setenv("VISUAL_GATEWAY_URL", "https://example.invalid")
    with pytest.raises(direct.CampaignBlocked, match="провайдеров"):
        admit()
