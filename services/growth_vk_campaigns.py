"""VK Ads availability boundary. No undocumented wire calls or write fallbacks."""
from __future__ import annotations

import os
from services.growth_yandex_campaigns import CampaignBlocked


def configuration_status() -> dict[str, object]:
    enabled = os.getenv("GROWTH_VK_ADS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
    configured = bool(os.getenv("GROWTH_VK_ADS_ACCESS_TOKEN", "").strip() and
                      os.getenv("GROWTH_VK_ADS_ACCOUNT_ID", "").strip())
    return {
        "provider": "vk_ads",
        "enabled": enabled,
        "credentials_configured": configured,
        "contract_verified": False,
        "read_supported": False,
        "write_supported": False,
        "reason": "Официальный контракт VK Рекламы не подтверждён; запросы и изменения заблокированы.",
    }


def require_verified_contract() -> None:
    raise CampaignBlocked(str(configuration_status()["reason"]))


MAX_PLACEMENT_EVIDENCE_URLS = (
    "https://vk.company.ru/ru/press/releases/12430/",
    "https://dev.max.ru/help/advertising/",
    "https://www.target.my.com/help/general/network/promotion_in_max",
)


def max_placement_status() -> dict[str, object]:
    """Published cabinet format is not evidence of an automatable API route."""
    return {
        "provider": "vk_ads",
        "placement": "max",
        "cabinet_supported": True,
        "contract_verified": False,
        "read_supported": False,
        "write_supported": False,
        "reason": "max_cabinet_only_api_unverified",
        "evidence_urls": MAX_PLACEMENT_EVIDENCE_URLS,
    }


def require_max_placement_contract() -> None:
    raise CampaignBlocked(str(max_placement_status()["reason"]))
