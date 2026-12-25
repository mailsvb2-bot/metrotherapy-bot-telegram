"""Per-account funding capability boundary, fail closed without provider proof.

Official cabinet navigation is not a payment link or proof of account ownership.
Direct campaign API readiness does not establish financial permissions.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re

_CABINETS = {"yandex_direct": "https://direct.yandex.ru/", "vk_ads": "https://ads.vk.com/"}
_ACCOUNT = re.compile(r"[A-Za-z0-9._:@-]{1,128}")


@dataclass(frozen=True)
class AdvertisingFundingCapabilities:
    provider: str
    account_id: str
    balance_read_supported: bool = False
    transactions_read_supported: bool = False
    invoice_create_supported: bool = False
    payment_link_supported: bool = False
    provider_autotopup_supported: bool = False
    supported_currencies: tuple[str, ...] = ()
    minimum_amount_minor: int | None = None
    maximum_amount_minor: int | None = None
    verified: bool = False
    verified_at: datetime | None = None
    account_identity_verified: bool = False
    manual_provider_url: str | None = None
    official_cabinet_url: str | None = None


def official_cabinet_url(provider: str) -> str:
    """Official generic navigation, explicitly not a payment link."""
    if provider not in _CABINETS:
        raise ValueError("Unsupported advertising provider")
    return _CABINETS[provider]


def read_funding_account(provider: str, account_id: str) -> AdvertisingFundingCapabilities:
    if not isinstance(provider, str) or provider not in _CABINETS or not isinstance(account_id, str) or not _ACCOUNT.fullmatch(account_id):
        raise ValueError("Unsupported advertising account")
    # Existing verified account/campaign credentials are not sufficient for
    # documented financial permissions, currency, funding min/max or invoice
    # creation. Do not equate public cabinet root with a validated payment URL.
    return AdvertisingFundingCapabilities(provider, account_id, official_cabinet_url=official_cabinet_url(provider))
