"""Separate advertiser, placement, and jurisdiction; no network or writes here."""
from __future__ import annotations

from dataclasses import dataclass
import re

from services.commercial_funnel_contract import AD_PROVIDERS, AD_PLACEMENTS
from services import growth_yandex_campaigns as direct
from services import growth_vk_campaigns as vk
from services import growth_telegram_campaigns as telegram


@dataclass(frozen=True)
class PlacementCapability:
    provider: str
    placement: str
    country: str
    read_supported: bool = False
    create_supported: bool = False
    image_supported: bool = False
    video_supported: bool = False
    bot_destination_supported: bool = False
    channel_destination_supported: bool = False
    website_destination_supported: bool = False
    budget_management_supported: bool = False
    conversion_upload_supported: bool = False
    contract_verified: bool = False
    cabinet_supported: bool = False
    account_availability_verified: bool = False
    availability_reason: str = "provider_placement_contract_unverified"
    evidence_urls: tuple[str, ...] = ()


# Display combinations, including blocked paths; not a legal authorization or
# an assertion that the entire direct_placement network is an advertising API.
_PROVIDER_PLACEMENTS = {
    "yandex_direct": ("yandex_search", "yandex_network", "max", "telegram"),
    "vk_ads": ("vk", "max", "ok", "dzen", "external"),
    "telegram_ads": ("telegram",),
    "direct_placement": ("external", "telegram", "vk", "max", "ok", "dzen"),
    "organic": ("unknown",), "referral": ("unknown",), "unknown": ("unknown",),
}


def _identity(provider: str, placement: str, country: str) -> tuple[str, str, str]:
    if any(not isinstance(value, str) for value in (provider, placement, country)):
        raise ValueError("invalid_placement_identity")
    provider, placement, country = provider.strip().lower(), placement.strip().lower(), country.strip().upper()
    if provider not in AD_PROVIDERS or placement not in AD_PLACEMENTS or not re.fullmatch(r"[A-Z]{2}", country):
        raise ValueError("invalid_placement_identity")
    return provider, placement, country


def get_placement_capability(provider: str, placement: str, country: str) -> PlacementCapability:
    """Catalog of implemented and verified contracts, not actual account access.

    A country key does not prove advertiser jurisdiction/authorization. RUB,
    Moscow-time Direct adapter proof currently covers only RU. For other
    countries return a blocked result until the contract is confirmed there.
    """
    provider, placement, country = _identity(provider, placement, country)
    base = (provider, placement, country)
    if provider == "telegram_ads":
        status = telegram.configuration_status()
        return PlacementCapability(*base,
            availability_reason="telegram_advertising_blocked_ru" if country == "RU" else str(status["reason"]),
            evidence_urls=("https://ads.telegram.org/getting-started/",))
    if provider == "yandex_direct" and placement == "telegram" and country == "RU":
        return PlacementCapability(*base, availability_reason="telegram_advertising_blocked_ru")
    if placement == "max" and provider in {"yandex_direct", "vk_ads"}:
        adapter = direct if provider == "yandex_direct" else vk
        status = adapter.max_placement_status()
        return PlacementCapability(*base,
            cabinet_supported=country == "RU", availability_reason=str(status["reason"]),
            evidence_urls=adapter.MAX_PLACEMENT_EVIDENCE_URLS)
    if provider == "vk_ads":
        return PlacementCapability(*base, availability_reason="vk_ads_contract_unverified")
    if provider == "yandex_direct" and placement in {"yandex_search", "yandex_network"}:
        if country != "RU":
            return PlacementCapability(*base, availability_reason="country_adapter_contract_unverified")
        is_network = placement == "yandex_network"
        enabled = not is_network or direct.direct_network_drafts_enabled()
        return PlacementCapability(*base, read_supported=True, create_supported=enabled, image_supported=enabled,
            video_supported=is_network and enabled, website_destination_supported=True,
            budget_management_supported=enabled, contract_verified=True, cabinet_supported=True,
            availability_reason="direct_contract_verified_account_not_verified" if enabled else "direct_network_drafts_disabled",
            evidence_urls=("https://yandex.ru/dev/direct/doc/en/campaigns/add-unified-campaign",
                           "https://yandex.ru/dev/direct/doc/en/ads/get",
                           "https://yandex.ru/dev/direct/doc/ru/reports"))
    return PlacementCapability(*base)


def list_placement_capabilities(country: str) -> tuple[PlacementCapability, ...]:
    return tuple(get_placement_capability(provider, placement, country)
                 for provider, placements in _PROVIDER_PLACEMENTS.items() for placement in placements)
