"""No verified VK Ads contract means no egress, no invented cabinet evidence."""
from unittest.mock import Mock

import pytest

from services import growth_apply_gateway as gateway
from services import growth_autopilot as autopilot
from services import growth_vk_campaigns as vk
from services.growth_yandex_campaigns import CampaignBlocked


@pytest.mark.parametrize(
    ("enabled", "token", "account", "state", "configured"),
    [
        ("false", "fixture-token", "fixture-cabinet", "DISABLED", True),
        ("true", "", "fixture-cabinet", "NOT_CONFIGURED", False),
        ("true", "fixture-token", "", "NOT_CONFIGURED", False),
        ("true", "fixture token", "fixture-cabinet", "CONFIGURATION_INVALID", False),
        ("true", "fixture-token", "fixture cabinet", "CONFIGURATION_INVALID", False),
        ("true", "fixture-token", "fixture-cabinet", "CONTRACT_UNVERIFIED", True),
    ],
)
def test_configuration_is_not_account_authority(monkeypatch, enabled, token, account, state, configured):
    monkeypatch.setenv("GROWTH_VK_ADS_ENABLED", enabled)
    monkeypatch.setenv("GROWTH_VK_ADS_ACCESS_TOKEN", token)
    monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID", account)
    status = vk.configuration_status()
    assert status["state"] == state and status["credentials_configured"] is configured
    for field in ("account_identity_verified", "contract_verified", "inventory_verified",
                  "spend_verified", "read_supported", "write_supported", "write_authorized"):
        assert status[field] is False
    for field in ("campaigns", "spend_minor", "currency", "vat_included", "fees_included"):
        assert status[field] is None
    for value in (token, account):
        if value:
            assert value not in repr(status)
    with pytest.raises(CampaignBlocked):
        vk.require_verified_contract()


@pytest.mark.parametrize("account", ["configured-cabinet", "foreign-cabinet"])
def test_account_and_insight_gateway_never_calls_unverified_provider(monkeypatch, account):
    monkeypatch.setenv("GROWTH_VK_ADS_ENABLED", "true")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCESS_TOKEN", "synthetic-token")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID", account)
    authorization = Mock(return_value=True)
    monkeypatch.setattr(autopilot, "_require_provider_report", authorization)
    direct_adapter = Mock(side_effect=AssertionError("must not fall back to another provider"))
    monkeypatch.setattr(gateway, "_campaign_adapter", direct_adapter)
    post = Mock(side_effect=AssertionError("unverified egress"))
    get = Mock(side_effect=AssertionError("unverified egress"))
    monkeypatch.setattr("requests.post", post)
    monkeypatch.setattr("requests.get", get)
    for operation in (lambda: gateway.read_provider_campaign_inventory(staff_id=1, provider="vk_ads"),
                      lambda: gateway.read_provider_campaign_insights(staff_id=1, provider="vk_ads", campaign_id=1)):
        with pytest.raises(CampaignBlocked, match="не подтверждён"):
            operation()
    assert authorization.call_count == 2
    for mock in (direct_adapter, post, get):
        mock.assert_not_called()


def test_max_cabinet_does_not_authorize_unverified_placement():
    status = vk.max_placement_status()
    assert status["cabinet_supported"] is True
    assert status["contract_verified"] is status["read_supported"] is status["write_supported"] is False
    with pytest.raises(CampaignBlocked):
        vk.require_max_placement_contract()
