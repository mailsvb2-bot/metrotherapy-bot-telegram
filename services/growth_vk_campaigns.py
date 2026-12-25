"""VK Ads availability boundary. No undocumented wire calls or write fallbacks."""
from __future__ import annotations

import os
import re
from services.growth_yandex_campaigns import CampaignBlocked


# These are public documentation locations, never wire endpoints. A mirror,
# old VK community advertising API, or cabinet screenshot is not the new
# VK Ads account/auth/statistics contract.
OFFICIAL_DOC_URLS = (
    "https://ads.vk.com/doc/api",
    "https://ads.vk.ru/en/doc/api/info/Authorization",
)


def configuration_status() -> dict[str, object]:
    enabled = os.getenv("GROWTH_VK_ADS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
    token = os.getenv("GROWTH_VK_ADS_ACCESS_TOKEN", "").strip()
    account = os.getenv("GROWTH_VK_ADS_ACCOUNT_ID", "").strip()
    # Syntax checks are local configuration hygiene, NOT evidence of a valid
    # provider token or a verified cabinet/account identity. Treat ID as opaque.
    token_configured = bool(re.fullmatch(r"[!-~]{1,8192}", token))
    account_configured = bool(re.fullmatch(r"[!-~]{1,128}", account))
    configured = token_configured and account_configured
    if not enabled:
        state = "DISABLED"
        reason = "Интеграция VK Рекламы выключена."
    elif not token or not account:
        state = "NOT_CONFIGURED"
        reason = "Не настроены реквизиты кабинета VK Рекламы."
    elif not configured:
        state = "CONFIGURATION_INVALID"
        reason = "Некорректный формат реквизитов VK Рекламы."
    else:
        state = "CONTRACT_UNVERIFIED"
        reason = "Официальный контракт VK Рекламы не подтверждён; запросы и изменения заблокированы."
    return {
        "provider": "vk_ads",
        "enabled": enabled,
        "state": state,
        "credentials_configured": configured,
        "account_identity_configured": account_configured,
        "account_identity_verified": False,
        "contract_verified": False,
        "read_supported": False,
        "write_supported": False,
        "write_authorized": False,
        # No successful provider read means unknown, not an empty cabinet
        # and not zero actual spend or zero tax/fee.
        "inventory_verified": False,
        "campaigns": None,
        "spend_verified": False,
        "spend_minor": None,
        "currency": None,
        "vat_included": None,
        "fees_included": None,
        "reason": reason,
        "contract_blocker": "official_vk_ads_account_inventory_statistics_contract_unverified",
        "documentation_urls": OFFICIAL_DOC_URLS,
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
