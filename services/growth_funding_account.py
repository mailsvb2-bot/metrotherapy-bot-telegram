"""Per-account funding capability boundary, fail closed without provider proof.

Official cabinet navigation is not a payment link or proof of account ownership.
Direct campaign API readiness does not establish financial permissions.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
import sqlite3
from typing import Any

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


def official_cabinet_links_in_report(text: str) -> tuple[tuple[str, str], ...]:
    """Only exact official roots already present in an authenticated funding report."""
    links = []
    for provider, label in (("yandex_direct", "Открыть Директ"), ("vk_ads", "Открыть VK Рекламу")):
        url = official_cabinet_url(provider)
        if re.search(r"(?<!\S)" + re.escape(url) + r"(?!\S)", text):
            links.append((label, url))
    return tuple(links)


def read_funding_account_identity(actor_id: int, provider: str, account_id: str, *, conn: Any = None, now: datetime | None = None) -> dict[str, object]:
    """Observed identity is strictly separate from the provider funding contract."""
    from services.growth_funding_requests import _actor

    _actor(actor_id)
    if provider == "yandex_direct" and isinstance(account_id, str) and _ACCOUNT.fullmatch(account_id):
        from services.growth_yandex_balance import read_direct_account_identity
        try:
            return read_direct_account_identity(actor_id, account_id, conn=conn, now=now)
        except (sqlite3.Error, OSError):
            pass
    if provider == "vk_ads" and isinstance(account_id, str) and _ACCOUNT.fullmatch(account_id):
        from services.growth_vk_balance import read_vk_account_identity
        return read_vk_account_identity(actor_id, account_id, conn=conn, now=now)
    return {"state": "ACCOUNT_UNVERIFIED", "account_currency": None,
            "observed_at": None, "identity_digest": None, "observation_digest": None}


def lock_funding_account_observation(conn: Any, provider: str, now: datetime) -> None:
    if provider == "yandex_direct":
        from services.growth_yandex_balance import _observation_lock
        _observation_lock(conn, now)
    elif provider == "vk_ads":
        from services.growth_vk_balance import observation_lock
        observation_lock(conn, now)
    else:
        raise ValueError("Unsupported advertising provider")


def read_funding_account(provider: str, account_id: str) -> AdvertisingFundingCapabilities:
    if not isinstance(provider, str) or provider not in _CABINETS or not isinstance(account_id, str) or not _ACCOUNT.fullmatch(account_id):
        raise ValueError("Unsupported advertising account")
    # Existing verified account/campaign credentials are not sufficient for
    # documented financial permissions, currency, funding min/max or invoice
    # creation. Do not equate public cabinet root with a validated payment URL.
    return AdvertisingFundingCapabilities(provider, account_id, official_cabinet_url=official_cabinet_url(provider))
