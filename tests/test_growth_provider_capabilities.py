from dataclasses import FrozenInstanceError, asdict

import pytest

from services.commercial_funnel_contract import AD_PROVIDERS, AD_PLACEMENTS
from services.growth_provider_capabilities import get_placement_capability, list_placement_capabilities


def test_catalog_is_canonical_bounded_and_never_grants_live_access(monkeypatch):
    monkeypatch.delenv("GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED", raising=False)
    rows = list_placement_capabilities(" ru ")
    assert len({(row.provider, row.placement) for row in rows}) == len(rows)
    assert {row.provider for row in rows} == AD_PROVIDERS
    assert {row.placement for row in rows} == AD_PLACEMENTS
    assert all(row.country == "RU" and not row.account_availability_verified for row in rows)
    result = get_placement_capability("Yandex_Direct", "yandex_search", "ru")
    assert result.contract_verified and result.create_supported and result.read_supported and result.image_supported
    assert not result.video_supported and not result.bot_destination_supported and not result.channel_destination_supported
    assert result.website_destination_supported and not result.conversion_upload_supported
    assert "token" not in repr(asdict(result))
    with pytest.raises(FrozenInstanceError):
        result.create_supported = False
    assert not get_placement_capability("yandex_direct", "yandex_search", "NL").contract_verified


def test_network_capability_requires_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED", "0")
    result = get_placement_capability("yandex_direct", "yandex_network", "RU")
    assert result.read_supported and result.contract_verified and not result.create_supported and not result.video_supported
    monkeypatch.setenv("GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED", "1")
    result = get_placement_capability("yandex_direct", "yandex_network", "RU")
    assert result.create_supported and result.video_supported and not result.account_availability_verified


@pytest.mark.parametrize("provider,placement,country", [
    ("max_ads", "max", "RU"), ("vk_ads", "direct", "RU"), ("vk_ads", "max", ""),
    ("vk_ads", "max", "RUS"), ("vk_ads", "max", None), (None, "max", "RU"),
])
def test_bad_capability_identity_is_not_silently_normalized(provider, placement, country):
    with pytest.raises(ValueError):
        get_placement_capability(provider, placement, country)
