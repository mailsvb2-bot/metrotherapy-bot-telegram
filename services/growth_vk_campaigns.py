"""VK Ads bounded read-only account, inventory and base-report observations; writes blocked."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import re
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests
from services.growth_yandex_campaigns import CampaignBlocked
from services.growth_yandex_oauth import OAuthBlocked
from services.growth_vk_oauth import VKCredential, load_vk_oauth, read_vk_json


# These are public documentation locations, never wire endpoints. A mirror,
# old VK community advertising API, or cabinet screenshot is not the new
# VK Ads account/auth/statistics contract.
OFFICIAL_DOC_URLS = (
    "https://ads.vk.com/doc/api",
    "https://ads.vk.ru/en/doc/api/info/Authorization",
    "https://ads.vk.ru/en/doc/api/resource/User",
    "https://ads.vk.ru/en/doc/api/resource/AdPlans",
    "https://ads.vk.ru/en/doc/api/object/User",
    "https://ads.vk.ru/en/doc/api/info/Statistics",
)


def configuration_status() -> dict[str, object]:
    enabled = os.getenv("GROWTH_VK_ADS_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
    token = os.getenv("GROWTH_VK_ADS_ACCESS_TOKEN", "").strip()
    account = os.getenv("GROWTH_VK_ADS_ACCOUNT_ID", "").strip()
    # Syntax checks are local configuration hygiene, NOT evidence of a valid
    # provider token or a verified cabinet/account identity. Treat ID as opaque.
    token_configured = bool(re.fullmatch(r"[!-~]{1,8192}", token))
    account_configured = bool(re.fullmatch(r"[!-~]{1,128}", account))
    protected = bool(os.getenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", "").strip())
    protected_configured = protected and bool(re.fullmatch(r"[1-9][0-9]{0,17}", account))
    configured = (token_configured and account_configured) or protected_configured
    if not enabled:
        state = "DISABLED"
        reason = "Интеграция VK Рекламы выключена."
    elif protected_configured:
        state = "READ_ONLY_CONFIGURED"
        reason = "Настроено защищённое подключение; требуется явная проверка владельцем."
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
        "read_supported": enabled and protected_configured,
        "readonly_contract_verified": enabled and protected_configured,
        "write_supported": False,
        "write_authorized": False,
        # No successful provider read means unknown, not an empty cabinet
        # and not zero actual spend or zero tax/fee.
        "inventory_verified": False,
        "campaigns": None,
        "balance": None,
        "statistics": None,
        "report_observation": None,
        "spend_verified": False,
        "spend_minor": None,
        "currency": None,
        "vat_included": None,
        "fees_included": None,
        "reason": reason,
        "contract_blocker": "vk_ads_statistics_and_writes_unverified" if protected_configured else "official_vk_ads_account_inventory_statistics_contract_unverified",
        "documentation_urls": OFFICIAL_DOC_URLS,
    }


_VK_ORIGIN = "https://ads.vk.ru"


def _money_minor(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"-?(?:0|[1-9][0-9]{0,16})(?:\.[0-9]{1,2})?", value):
        raise ValueError("vk_amount_unverified")
    return int(Decimal(value)*100)


def _nominal_balance(user: dict[str, Any]) -> dict[str, Any] | None:
    account = user.get("account")
    if (not isinstance(account, dict) or type(account.get("id")) is not int or account["id"] <= 0
            or user.get("currency") != "RUB" or account.get("currency") != "RUB"):
        return None
    try:
        nominal = _money_minor(account.get("balance"))
        held = _money_minor(account.get("currency_balance_hold"))
    except ValueError:
        return None
    if held < 0:
        return None
    return {"state": "OBSERVED", "amount_minor": nominal, "held_minor": held,
            "currency": "RUB", "observed_at": datetime.now(timezone.utc).isoformat(),
            "financial_write_authorized": False, "credited_request_proven": False}


def _report_summary(body: dict[str, Any], *, ids: frozenset[int], account_id: int,
                    since: str, until: str, currency: Any) -> dict[str, Any]:
    """Strict complete account-inventory report. Missing rows are never zero.

    This is reported base spend only, not verified gross cost, VAT, fees,
    payment evidence or budget admission. No user-level conversion data.
    """
    result = {"state": "NO_VERIFIED_ROWS", "since": since, "until": until,
              "reported_spend_minor": None, "impressions": None, "clicks": None, "currency": None,
              "vat_included": None, "fees_included": None, "spend_verified": False}
    items = body.get("items")
    if (not ids or currency != "RUB" or not isinstance(items, list) or type(body.get("count")) is not int
            or body["count"] != len(items) or type(body.get("offset")) is not int or body["offset"] != 0
            or len(items) != len(ids)):
        return result
    actual = set()
    impressions = clicks = spend = 0
    try:
        for item in items:
            if (not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] not in ids
                    or item["id"] in actual or type(item.get("user_id")) is not int or item["user_id"] != account_id):
                return result
            actual.add(item["id"])
            total = item.get("total")
            base = total.get("base") if isinstance(total, dict) else None
            if (not isinstance(base, dict) or type(base.get("shows")) is not int or type(base.get("clicks")) is not int
                    or not 0 <= base["clicks"] <= base["shows"] <= 10**15):
                return result
            amount = _money_minor(base.get("spent"))
            if amount < 0:
                return result
            impressions += base["shows"]; clicks += base["clicks"]; spend += amount
        if actual != ids or spend > 2**63-1 or impressions > 2**63-1 or clicks > 2**63-1:
            return result
        top = body.get("total")
        top_base = top.get("base") if isinstance(top, dict) else None
        if (not isinstance(top_base, dict) or type(top_base.get("shows")) is not int
                or type(top_base.get("clicks")) is not int or top_base["shows"] != impressions
                or top_base["clicks"] != clicks or _money_minor(top_base.get("spent")) != spend):
            return result
    except ValueError:
        return result
    return {**result, "state": "PROVIDER_REPORTED_TOTALS", "reported_spend_minor": spend,
            "impressions": impressions, "clicks": clicks, "currency": "RUB"}


def probe_vk_readonly(authorize: Callable[[], None], *, include_report: bool = False,
                      observe_balance: Callable[[str, int, dict[str, Any], VKCredential], dict[str, Any]] | None = None,
                      observe_report: Callable[[str, int, frozenset[int], dict[str, Any], VKCredential], str] | None = None) -> dict[str, Any]:
    """Explicit owner-only read: identity followed by complete bounded inventory.

    Official docs: /en/doc/api/resource/User, /en/doc/api/resource/AdPlans.
    A successful read does not authorize statistics or campaign changes.
    """
    authorize()
    status = configuration_status()
    if not status["read_supported"]:
        return status
    account = os.getenv("GROWTH_VK_ADS_ACCOUNT_ID", "").strip()
    path = os.getenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", "").strip()

    def current_scope() -> None:
        authorize()
        if (account != os.getenv("GROWTH_VK_ADS_ACCOUNT_ID", "").strip()
                or path != os.getenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", "").strip()
                or not configuration_status()["read_supported"]):
            raise PermissionError("Конфигурация изменилась.")

    try:
        credential = load_vk_oauth(refresh_if_expiring=True, authorize=current_scope)
        if not credential.read_allowed:
            raise OAuthBlocked("vk_token_expired")

        def read(endpoint: str, params: dict[str, int | str]) -> dict[str, Any]:
            current_scope()
            if load_vk_oauth() != credential:
                raise PermissionError("Конфигурация изменилась.")
            response = requests.get(_VK_ORIGIN + endpoint, params=params,
                                    headers={"Authorization": "Bearer " + credential.access_token},
                                    timeout=(3, 10), allow_redirects=False, stream=True)
            body = read_vk_json(response, limit=1024 * 1024)
            current_scope()
            if load_vk_oauth() != credential:
                raise PermissionError("Конфигурация изменилась.")
            return body

        user = read("/api/v3/user.json", {"fields": "id,currency,account"})
        if type(user.get("id")) is not int or user["id"] != int(account):
            return {**status, "state": "ACCOUNT_UNVERIFIED"}
        balance = _nominal_balance(user)
        report_account_id = user["account"]["id"] if balance is not None else None
        if balance is not None and observe_balance is not None:
            balance = observe_balance(account, user["account"]["id"], balance, credential)
            current_scope()
            if load_vk_oauth() != credential:
                raise PermissionError("Конфигурация изменилась.")
        status = {**status, "account_identity_verified": True, "balance": balance}
        inventory = read("/api/v2/ad_plans.json", {"limit": 100, "offset": 0})
        count, rows = inventory.get("count"), inventory.get("items")
        if (type(count) is not int or not 0 <= count <= 100 or type(inventory.get("offset")) is not int
                or inventory["offset"] != 0 or not isinstance(rows, list) or len(rows) != count
                or any(not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0 for row in rows)
                or len({row["id"] for row in rows}) != count):
            return {**status, "state": "INVENTORY_UNVERIFIED"}
        current_scope()
        status = {**status, "state": "READ_ONLY_VERIFIED", "inventory_verified": True, "campaigns": count}
        if include_report:
            ids = frozenset(row["id"] for row in rows)
            until = datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)
            since = until - timedelta(days=6)
            if ids:
                try:
                    report = read("/api/v3/statistics/campaigns/day.json", {"id": ",".join(str(i) for i in sorted(ids)),
                                  "date_from": since.isoformat(), "date_to": until.isoformat(), "fields": "base",
                                  "offset": 0, "limit": 100})
                except (OAuthBlocked, requests.RequestException, ValueError):
                    report = {}
            else:
                report = {}
            statistics = _report_summary(report, ids=ids, account_id=int(account),
                                         since=since.isoformat(), until=until.isoformat(), currency=user.get("currency"))
            status["statistics"] = statistics
            if (observe_report is not None and report_account_id is not None
                    and statistics["state"] == "PROVIDER_REPORTED_TOTALS"):
                current_scope()
                if load_vk_oauth() != credential:
                    raise PermissionError("Конфигурация изменилась.")
                status["report_observation"] = observe_report(account, report_account_id, ids, statistics, credential)
                if status["report_observation"] == "ACCOUNT_ID_CHANGED":
                    status.update(state="ACCOUNT_UNVERIFIED", account_identity_verified=False, balance=None,
                                  statistics=_report_summary({}, ids=ids, account_id=int(account),
                                                             since=since.isoformat(), until=until.isoformat(), currency=user.get("currency")))
        current_scope()
        if load_vk_oauth() != credential:
            raise PermissionError("Конфигурация изменилась.")
        return status
    except (OAuthBlocked, requests.RequestException, ValueError):
        return {**status, "state": "PROVIDER_UNAVAILABLE"}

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
