from unittest.mock import Mock

import pytest

from services import growth_telegram_campaigns as telegram
from services import growth_yandex_campaigns as direct
from services.growth_provider_capabilities import get_placement_capability


@pytest.mark.parametrize("flag", ["0", "1"])
def test_telegram_ads_flags_are_never_contract_or_jurisdiction_proof(flag, monkeypatch):
    monkeypatch.setenv("GROWTH_TELEGRAM_ADS_ENABLED", flag)
    monkeypatch.setenv("GROWTH_TELEGRAM_ADS_WRITES_ENABLED", flag)
    network = Mock(side_effect=AssertionError("no network"))
    monkeypatch.setattr(direct.requests, "post", network)
    status = telegram.configuration_status()
    assert status["enabled"] == (flag == "1") and status["writes_requested"] == (flag == "1")
    assert not status["contract_verified"] and not status["write_supported"] and not status["read_supported"]
    assert get_placement_capability("telegram_ads", "telegram", "RU").availability_reason == "telegram_advertising_blocked_ru"
    assert not get_placement_capability("yandex_direct", "telegram", "RU").create_supported
    result = get_placement_capability("telegram_ads", "telegram", "NL")
    assert not result.contract_verified and not result.create_supported
    with pytest.raises(direct.CampaignBlocked):
        telegram.require_verified_contract()
    network.assert_not_called()
