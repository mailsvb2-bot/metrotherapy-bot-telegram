"""Disabled future integration boundary; no undocumented advertising endpoints."""
from __future__ import annotations

import os

from services.growth_yandex_campaigns import CampaignBlocked


def configuration_status() -> dict[str, object]:
    enabled = os.getenv("GROWTH_TELEGRAM_ADS_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
    writes_requested = os.getenv("GROWTH_TELEGRAM_ADS_WRITES_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
    return {
        "provider": "telegram_ads",
        "enabled": enabled,
        "writes_requested": writes_requested,
        "contract_verified": False,
        "read_supported": False,
        "write_supported": False,
        "reason": "telegram_ads_contract_unverified" if enabled else "telegram_ads_disabled",
    }


def require_verified_contract() -> None:
    """Feature flags cannot supply an official API contract or legal authority."""
    raise CampaignBlocked(str(configuration_status()["reason"]))
