from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from services import growth_yandex_campaigns as direct
from services import growth_vk_campaigns as vk
from services.growth_provider_capabilities import get_placement_capability


@pytest.mark.parametrize("adapter", [direct, vk])
def test_max_cabinet_proof_never_authorizes_provider_api(adapter, monkeypatch):
    network = Mock(side_effect=AssertionError("no network"))
    monkeypatch.setattr(direct.requests, "post", network)
    monkeypatch.setenv("GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED", "1")
    monkeypatch.setenv("GROWTH_VK_ADS_ENABLED", "1")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCESS_TOKEN", "fake-token")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID", "123")
    status = adapter.max_placement_status()
    capability = get_placement_capability(status["provider"], "max", "RU")
    assert status["cabinet_supported"] and capability.cabinet_supported
    assert capability.evidence_urls and not capability.contract_verified
    assert not any((capability.read_supported, capability.create_supported, capability.image_supported,
                    capability.video_supported, capability.bot_destination_supported, capability.channel_destination_supported,
                    capability.website_destination_supported, capability.budget_management_supported,
                    capability.conversion_upload_supported))
    with pytest.raises(direct.CampaignBlocked, match="max_cabinet_only_api_unverified"):
        adapter.require_max_placement_contract()
    network.assert_not_called()


def test_max_cannot_be_substituted_with_network_strategy(monkeypatch):
    network = Mock(side_effect=AssertionError("no external operation"))
    monkeypatch.setattr(direct.requests, "post", network)
    monkeypatch.setenv("GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED", "1")
    cabinet = direct.YandexCampaigns("test", "token", frozenset({17}), 100000)
    with pytest.raises(direct.CampaignBlocked, match="max_cabinet_only_api_unverified"):
        cabinet.create_draft(42, {"draft_name": "MAX", "start_date": datetime.now(ZoneInfo("Europe/Moscow")).date().isoformat(),
                                  "weekly_budget_minor": 100000, "placement": "max", "bid_ceiling_minor": 1000},
                              authorize=lambda: None)
    with pytest.raises(direct.CampaignBlocked):
        cabinet._bidding_strategy(100000, placement="max", bid_ceiling_minor=1000)
    network.assert_not_called()
