from __future__ import annotations

import base64
from calendar import monthrange
import csv
import io
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal
from hashlib import sha256
from typing import Any, Callable

import requests

from services.growth_yandex_oauth import OAuthBlocked, OAuthCredential, load_yandex_oauth

# Official Direct Campaigns API; personal credentials and URLs never come from a request.
_ENDPOINT = "https://api.direct.yandex.com/json/v501/campaigns"
_CLIENTS_ENDPOINT = "https://api.direct.yandex.com/json/v501/clients"
_IMAGES_ENDPOINT = "https://api.direct.yandex.com/json/v501/adimages"
_REPORTS_ENDPOINT = "https://api.direct.yandex.com/json/v501/reports"
_FIELDS = ["Id", "Name", "Type", "Currency", "State", "Status", "StatusPayment"]
_DICTIONARIES_ENDPOINT = "https://api.direct.yandex.com/json/v501/dictionaries"
_GROUPS_ENDPOINT = "https://api.direct.yandex.com/json/v501/adgroups"
_KEYWORDS_ENDPOINT = "https://api.direct.yandex.com/json/v501/keywords"
_KEYWORD_BIDS_ENDPOINT = "https://api.direct.yandex.com/json/v501/keywordbids"
_AUDIENCE_ENDPOINT = "https://api.direct.yandex.com/json/v501/audiencetargets"
_AUTO_KEYWORD = "---autotargeting"
_AUTO_CATEGORIES = ("Exact", "Narrow", "Alternative", "Accessory", "Broader")
_AUTO_BRANDS = ("WithoutBrands", "WithAdvertiserBrand", "WithCompetitorsBrand")
_VIDEOS_ENDPOINT = "https://api.direct.yandex.com/json/v501/advideos"
_CREATIVES_ENDPOINT = "https://api.direct.yandex.com/json/v501/creatives"
_ADS_ENDPOINT = "https://api.direct.yandex.com/json/v501/ads"
_DIRECT_MINOR_RATIO = 10_000  # ruble millionths per kopeck

DIRECT_VIDEO_SEARCH_NOTE = "Поиск Директа не показывает видеодополнения. Для видео нужна реклама в сетях."


class CampaignBlocked(ValueError):
    """No mutation was attempted, or a provider returned an explicit item rejection."""


class CampaignAuthorizationDenied(CampaignBlocked):
    """Provider explicitly rejected OAuth; an HTTP 200 envelope is not readiness."""


class CampaignUnconfirmed(RuntimeError):
    """The provider did not return verifiable evidence. Never retry the mutation blindly."""


class CampaignReadbackUnconfirmed(CampaignUnconfirmed):
    """Direct returned an identity, but the follow-up read did not verify it."""

    def __init__(self, message: str, **observation: str | int):
        super().__init__(message)
        self.observation = observation


class CampaignSelectionRequired(CampaignBlocked):
    """The operator must pick one of the configured campaigns."""


MODERATION_MATERIAL_FIELDS = (
    "ad_id", "group_id", "keyword_id", "region_id", "keyword", "bid_minor", "placement", "bid_ceiling_minor",
    "targeting", "ad_title", "ad_text", "landing_url", "image_hash", "video_creative_id", "weekly_budget_minor",
)
OPTIONAL_MODERATION_FIELDS = frozenset({"placement", "bid_ceiling_minor", "video_creative_id"})


def direct_network_drafts_enabled() -> bool:
    """Explicit opt-in to verified, network-only click-budget drafts."""
    return os.getenv("GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED", "").lower() in {"true", "1"}


def placement_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: payload[key] for key in ("placement", "bid_ceiling_minor") if key in payload}


PRECISE_SEARCH_PROFILE = "precise_search_v1"


def targeting_profile_payload(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if value != PRECISE_SEARCH_PROFILE:
        raise CampaignBlocked("Неизвестный профиль настройки Поиска.")
    return {"targeting_profile": PRECISE_SEARCH_PROFILE}


def precise_search_settings() -> dict[str, dict[str, str]]:
    # Official Keywords.update: send ALL values; omitted categories may
    # default to YES. This is query matching, not audience/user profiling.
    return {
        "Categories": {key: ("YES" if key in {"Exact", "Narrow"} else "NO") for key in _AUTO_CATEGORIES},
        "BrandOptions": {key: ("NO" if key == "WithCompetitorsBrand" else "YES") for key in _AUTO_BRANDS},
    }


def require_prepared_targeting_profile(payload: dict[str, Any], proof: Any) -> None:
    if not targeting_profile_payload(payload.get("targeting_profile")):
        return
    if placement_payload(payload):
        raise CampaignBlocked("Этот профиль доступен только на Поиске.")
    auto = proof.get("autotargeting") if isinstance(proof, dict) else None
    if (not isinstance(auto, dict) or auto.get("state") != "ON"
            or auto.get("settings") != precise_search_settings()
            or auto.get("search_bid_auto") != "NO"
            or auto.get("search_bid_minor") != bounded_int(payload.get("bid_minor"))):
        raise CampaignBlocked("Согласованный точный профиль или ручная ставка автотаргетинга изменились.")


def targeting_profile_summary(payload: dict[str, Any]) -> str:
    if payload.get("targeting_profile") == PRECISE_SEARCH_PROFILE:
        return ("Поиск: только целевые и узкие запросы, без брендов конкурентов. "
                "Ручная ставка автотаргетинга равна выбранной ставке.")
    return "Автотаргетинг: текущие настройки Директа, без изменения."


def targeting_summary(payload: dict[str, Any]) -> str:
    """One bounded, provider-observed explanation for requester and reviewer."""
    evidence = payload.get("targeting")
    if not isinstance(evidence, dict) or not isinstance(evidence.get("autotargeting"), dict):
        return "Таргетинг ещё не подтверждён."
    auto = evidence["autotargeting"]
    status = auto.get("state")
    label = {"ON": "включён (может расширять охват)", "OFF": "неактивен",
             "SUSPENDED": "остановлен", "not_returned": "API не вернул условие; это не подтверждает выключение"}
    lines = [f"Автотаргетинг: {label.get(status, 'не подтверждён')}",
             "Дополнительные сегменты: не обнаружены (проверка API)"]
    categories = {"Exact": "целевые", "Narrow": "узкие", "Alternative": "альтернативные",
                  "Accessory": "сопутствующие", "Broader": "широкие"}
    brands = {"WithoutBrands": "без брендов", "WithAdvertiserBrand": "наш бренд",
              "WithCompetitorsBrand": "бренды конкурентов"}
    for key, names in (("Categories", categories), ("BrandOptions", brands)):
        rows = (auto.get("settings") or {}).get(key)
        if isinstance(rows, dict):
            lines.append(("Категории: " if key == "Categories" else "Бренды: ")
                         + (", ".join(title for name, title in names.items() if rows.get(name) == "YES") or "нет"))
    if type(auto.get("search_bid_minor")) is int:
        lines.append(f"Ставка автотаргетинга: {auto['search_bid_minor']} коп.")
    return "\n".join(lines)


def _minor_units(value: Any) -> int:
    return value // _DIRECT_MINOR_RATIO if type(value) is int and value > 0 and value % _DIRECT_MINOR_RATIO == 0 else 0


def require_direct_moderation_placement(video_creative_id: int | None) -> None:
    # Current budget/strategy validation only permits Search with Network OFF.
    # An attached video is not eligible delivery on that execution path.
    if video_creative_id is not None:
        raise CampaignBlocked(f"{DIRECT_VIDEO_SEARCH_NOTE} Модерация через бот заблокирована. "
                              "Для Поиска подготовьте отдельный черновик без видео.")


def bounded_int(value: Any) -> int:
    text = str(value or "")
    if not re.fullmatch(r"[1-9][0-9]{0,17}", text):
        raise CampaignBlocked("Некорректный номер кампании или сумма.")
    return int(text)


def normalized_video_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", value):
        raise CampaignBlocked("Некорректный ID видео в Директе.")
    return value


def validate_ad_copy(keyword: Any, title: Any, text: Any) -> tuple[str, str, str]:
    phrase, headline, description = (" ".join(str(value or "").split()) for value in (keyword, title, text))
    if not re.fullmatch(r"[А-Яа-яЁёA-Za-z0-9]{1,35}(?: [А-Яа-яЁёA-Za-z0-9]{1,35}){0,6}", phrase):
        raise CampaignBlocked("Ключевая фраза: 1–7 слов без операторов.")
    for value, limit, word_limit in ((headline, 56, 22), (description, 81, 23)):
        if not 1 <= len(value) <= limit or any(len(word) > word_limit for word in value.split()):
            raise CampaignBlocked("Заголовок — до 56, текст — до 81 символа; проверьте длину слов.")
    if any(char in headline + description for char in "<>#{}"):
        raise CampaignBlocked("В заголовке и тексте нельзя использовать HTML и шаблоны подстановки.")
    return phrase, headline, description


def validate_ad_draft(
    *, region_id: Any, bid_minor: Any, keyword: Any, title: Any, text: Any,
) -> dict[str, Any]:
    region, bid = bounded_int(region_id), bounded_int(bid_minor)
    phrase, headline, description = validate_ad_copy(keyword, title, text)
    return {"region_id": region, "bid_minor": bid, "keyword": phrase, "ad_title": headline, "ad_text": description}


def direct_landing_url() -> str:
    url = os.getenv("GROWTH_YANDEX_LANDING_URL", "").strip()
    if not re.fullmatch(r"https://(?:www[.])?metrotherapy[.]ru/[A-Za-z0-9/_-]{0,160}", url):
        raise CampaignBlocked("Укажите разрешённую HTTPS-страницу Метротерапии для объявления.")
    if "/pay/r/" in url:
        from services.admin_ad_links import build_click_tracking_url, manual_tracking_link
        import sqlite3

        match = re.fullmatch(r"https://(?:www[.])?metrotherapy[.]ru/pay/r/(ad_[1-9][0-9]{0,17})", url)
        try:
            manual = match and manual_tracking_link(match[1])
        except (sqlite3.Error, OSError):
            manual = None
        if not manual or not match or build_click_tracking_url(match[1]) != url:
            raise CampaignBlocked("Нужна зарегистрированная ручная ссылка или точная привязка кампании.")
    return url


@dataclass(frozen=True)
class MonthlySpendEnvelope:
    weeks_remaining: int
    gross_weekly_minor: int
    current_month_minor: int
    future_month_minor: int

    @property
    def required_minor(self) -> int:
        return max(self.current_month_minor, self.future_month_minor)


def monthly_spend_envelope(*, today: date, spent_minor: int, net_weekly_minor: int = 0,
                           other_net_weekly_minor: tuple[int, ...] = ()) -> MonthlySpendEnvelope:
    """Conservative RUB planning reserve, not a provider-side hard limit.

    Direct weekly budgets exclude VAT; reports include VAT. For the Russian
    22% rate effective in 2026, round up, never deduct already spent money
    from the partial current week. A calendar month may span six weeks.
    See https://yandex.ru/support/direct/ru/payments/faq and /strategies/week-budget.
    """
    last = monthrange(today.year, today.month)[1]
    weeks = (today.weekday() + last - today.day) // 7 + 1
    limits = (net_weekly_minor, *other_net_weekly_minor)
    if any(type(value) is not int or value < 0 for value in (spent_minor, *limits)):
        raise CampaignBlocked("Некорректный расход или недельный лимит.")
    # Round each campaign's gross reserve upward, not their aggregate:
    # merging fractional kopecks must never make an otherwise blocked
    # multi-campaign request pass the spending guard.
    gross = sum((value * 122 + 99) // 100 for value in limits)
    return MonthlySpendEnvelope(weeks, gross, spent_minor + gross * weeks, gross * 6)


@dataclass(frozen=True)
class YandexCampaigns:
    account: str
    token: str = field(repr=False)
    allowed_ids: frozenset[int]
    max_weekly_minor: int
    credential: OAuthCredential | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, *, refresh_if_expiring: bool = True) -> YandexCampaigns:
        account = os.getenv("GROWTH_YANDEX_CLIENT_LOGIN", "").strip()
        raw_ids = os.getenv("GROWTH_YANDEX_CAMPAIGN_IDS", "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", account):
            raise CampaignBlocked("Кабинет Директа не настроен.")
        try:
            credential = load_yandex_oauth(refresh_if_expiring=refresh_if_expiring)
        except OAuthBlocked:
            raise CampaignBlocked("OAuth Директа не настроен или недоступен.") from None
        if not credential.read_allowed:
            raise CampaignBlocked("Срок OAuth Директа истёк или требуется проверка авторизации.")
        from services.growth_apply_gateway import verified_managed_campaign_ids

        configured_ids = frozenset(bounded_int(part.strip()) for part in raw_ids.split(",")) if raw_ids else frozenset()
        ids = configured_ids | verified_managed_campaign_ids(account)
        from services.growth_budget_reservations import BudgetAdmissionBlocked, current_budget_policy

        raw_cap = os.getenv("GROWTH_YANDEX_MAX_WEEKLY_MINOR", "").strip()
        independent_cap = bounded_int(raw_cap) if raw_cap and raw_cap != "0" else None
        try:
            policy = current_budget_policy()
        except BudgetAdmissionBlocked:
            # Read-only inventory and reductions remain possible. The durable
            # admission gate must verify the policy before increasing spend.
            max_weekly = independent_cap or 0
        else:
            # The canonical policy includes VAT; Direct's weekly budget does not.
            max_weekly = policy.weekly_limit_minor * 100 // 122
            if independent_cap is not None:
                max_weekly = min(max_weekly, independent_cap)
        return cls(account, credential.access_token, ids, max_weekly, credential)

    def _oauth_access(self, *, write: bool = False) -> str:
        # A manually constructed adapter is never a way to bypass write lifecycle.
        if self.credential is None:
            if write:
                raise CampaignBlocked("Срок действия OAuth для изменений не подтверждён.")
            return self.token
        try:
            current = load_yandex_oauth(refresh_if_expiring=False)
        except OAuthBlocked:
            raise CampaignBlocked("OAuth Директа недоступен.") from None
        if current.access_token != self.token or not current.read_allowed:
            raise CampaignBlocked("OAuth Директа изменился или недействителен; откройте операцию заново.")
        if write and (not current.write_lifecycle_ready or "direct:api" not in current.scopes):
            raise CampaignBlocked("OAuth Директа доступен только для чтения; срок действия или обновление не подтверждены.")
        return self.token

    def connection_readiness(self) -> dict[str, Any]:
        """Actual account identity read; never claims provider financial write authorization."""
        local = self.credential.safe_status() if self.credential is not None else {
            "configured": True, "state": "READ_ONLY", "access_mode": "READ_ONLY",
            "provider_verified": False, "read_allowed": True, "write_lifecycle_ready": False,
        }
        try:
            result = self._call("get", {"FieldNames": ["Login", "ClientId"]}, endpoint=_CLIENTS_ENDPOINT,
                                include_client_login=False)
            rows = result.get("Clients")
            if (not isinstance(rows, list) or len(rows) != 1 or result.get("LimitedBy") is not None
                    or not isinstance(rows[0], dict) or rows[0].get("Login") != self.account
                    or type(rows[0].get("ClientId")) is not int or rows[0]["ClientId"] <= 0):
                return {**local, "state": "ACCOUNT_UNVERIFIED", "access_mode": "READ_ONLY",
                        "provider_verified": False, "write_lifecycle_ready": False}
        except CampaignAuthorizationDenied:
            return {**local, "state": "REAUTHORIZATION_REQUIRED", "access_mode": "READ_ONLY",
                    "provider_verified": False, "write_lifecycle_ready": False}
        except (CampaignBlocked, CampaignUnconfirmed):
            return {**local, "state": "PROVIDER_UNAVAILABLE", "access_mode": "READ_ONLY",
                    "provider_verified": False, "write_lifecycle_ready": False}
        scope_ready = bool(self.credential and "direct:api" in self.credential.scopes
                           and self.credential.write_lifecycle_ready)
        return {**local, "provider_verified": True, "write_authorized": False,
                "access_mode": "WRITE_READY" if scope_ready else "READ_ONLY",
                "write_lifecycle_ready": scope_ready, "managed_campaigns_count": len(self.allowed_ids)}

    def require_target(self, campaign_id: int) -> None:
        if campaign_id not in self.allowed_ids:
            raise CampaignBlocked("Кампания не входит в список разрешённых.")

    def _call(self, method: str, params: dict[str, Any], *, endpoint: str = _ENDPOINT,
              include_client_login: bool = True) -> dict[str, Any]:
        token = self._oauth_access(write=method != "get")
        headers = {"Authorization": f"Bearer {token}", "Accept-Language": "ru"}
        if include_client_login:
            headers["Client-Login"] = self.account
        try:
            response = requests.post(
                endpoint, json={"method": method, "params": params}, headers=headers,
                timeout=(3, 10), allow_redirects=False,
            )
        except requests.RequestException:
            raise CampaignUnconfirmed("Ответ Директа не подтверждён.") from None
        if response.status_code == 401:
            raise CampaignAuthorizationDenied("Директ отклонил OAuth.")
        if response.status_code != 200:
            raise CampaignUnconfirmed("Ответ Директа не подтверждён.")
        try:
            result = response.json()
        except ValueError:
            raise CampaignUnconfirmed("Ответ Директа не подтверждён.") from None
        if not isinstance(result, dict):
            raise CampaignUnconfirmed("Директ вернул неизвестный формат.")
        if isinstance(result.get("error"), dict):
            if result["error"].get("error_code") == 53:
                raise CampaignAuthorizationDenied("Директ отклонил OAuth.")
            raise CampaignBlocked("Директ отклонил запрос.")
        data = result.get("result")
        if not isinstance(data, dict):
            raise CampaignUnconfirmed("Директ не вернул результат.")
        return data

    def read(self, campaign_id: int) -> dict[str, Any]:
        self.require_target(campaign_id)
        return self._read_campaign(campaign_id)

    def campaign_choices(self, offset: int) -> tuple[list[tuple[int, str]], bool]:
        page_size = 8
        ids = sorted(self.allowed_ids)[offset:offset + page_size]
        if not ids:
            return [], False
        result = self._call("get", {"SelectionCriteria": {"Ids": ids}, "FieldNames": ["Id", "Name"]})
        rows = result.get("Campaigns")
        if not isinstance(rows, list) or result.get("LimitedBy") is not None:
            raise CampaignUnconfirmed("Список кампаний Директа не подтверждён.")
        names: dict[int, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise CampaignUnconfirmed("Список кампаний Директа не подтверждён.")
            campaign_id, name = row.get("Id"), row.get("Name")
            if type(campaign_id) is not int or campaign_id not in ids or campaign_id in names or not isinstance(name, str):
                raise CampaignUnconfirmed("Список кампаний Директа не подтверждён.")
            names[campaign_id] = " ".join(name.split())[:50]
        return [(campaign_id, names[campaign_id]) for campaign_id in ids if campaign_id in names], (
            offset + page_size < len(self.allowed_ids)
        )

    def active_pause_candidates(self) -> list[dict[str, Any]]:
        """Strict complete read of allowlisted campaigns; never infer absent as OFF."""
        ids = sorted(self.allowed_ids)
        if not ids or len(ids) > 24:
            raise CampaignBlocked("Нет ограниченного списка разрешённых кампаний. Используйте отдельные заявки на остановку.")
        active = []
        for offset in range(0, len(ids), 8):
            selected = ids[offset:offset + 8]
            result = self._call("get", {"SelectionCriteria": {"Ids": selected}, "FieldNames": ["Id", "Name", "State"]})
            rows = result.get("Campaigns")
            if not isinstance(rows, list) or result.get("LimitedBy") is not None:
                raise CampaignUnconfirmed("Неполный список состояний кампаний Директа.")
            observed: set[int] = set()
            for row in rows:
                if (not isinstance(row, dict) or type(row.get("Id")) is not int or row["Id"] not in selected
                        or row["Id"] in observed or not isinstance(row.get("Name"), str)
                        or row.get("State") not in {"ON", "OFF", "SUSPENDED", "ENDED", "ARCHIVED", "CONVERTED"}):
                    raise CampaignUnconfirmed("Не подтверждены точные состояния разрешённых кампаний.")
                observed.add(row["Id"])
                if row["State"] == "ON":
                    active.append({"account": self.account, "campaign_id": row["Id"],
                                   "name": " ".join(row["Name"].split())[:120]})
            if observed != set(selected):
                raise CampaignUnconfirmed("Не все разрешённые кампании подтверждены Директом.")
        return sorted(active, key=lambda row: row["campaign_id"])

    def target_regions(self, query: str) -> list[tuple[int, str]]:
        def key(value: str) -> str:
            return " ".join(value.casefold().replace("ё", "е").split())

        search = key(query)
        if not 2 <= len(search) <= 64 or not any(char.isalpha() for char in search):
            raise CampaignBlocked("Введите название региона или города, от 2 до 64 символов.")
        data = self._call("get", {"DictionaryNames": ["GeoRegions"]}, endpoint=_DICTIONARIES_ENDPOINT)
        rows = data.get("GeoRegions")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 50000:
            raise CampaignUnconfirmed("Справочник регионов Директа не подтверждён.")
        index: dict[int, tuple[str, int | None]] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise CampaignUnconfirmed("Справочник регионов Директа не подтверждён.")
            rid, name, parent = row.get("GeoRegionId"), row.get("GeoRegionName"), row.get("ParentId")
            if type(rid) is not int or rid in index or not isinstance(name, str) or not name.strip():
                raise CampaignUnconfirmed("Справочник регионов Директа не подтверждён.")
            index[rid] = (" ".join(name.split()), parent if type(parent) is int else None)
        matches = []
        for rid, (name, parent) in index.items():
            n = key(name)
            if rid > 0 and search in n:
                parent_name = index.get(parent, ("", None))[0]
                label = f"{name} · {parent_name}" if parent_name and parent_name != name else name
                matches.append((n != search, not n.startswith(search), label, rid))
        return [(rid, label[:70]) for _, _, label, rid in sorted(matches)[:8]]

    @staticmethod
    def _preparation_group_query(campaign_id: int) -> dict[str, Any]:
        return {"SelectionCriteria": {"CampaignIds": [campaign_id]},
                "FieldNames": ["Id", "CampaignId", "Name", "RegionIds", "Type"],
                "UnifiedAdGroupFieldNames": ["OfferRetargeting"], "Page": {"Limit": 2}}

    def _require_empty_ad_groups(self, group_query: dict[str, Any]) -> None:
        existing = self._call("get", group_query, endpoint=_GROUPS_ENDPOINT)
        if existing.get("LimitedBy") is not None or existing.get("AdGroups") != []:
            raise CampaignBlocked("Подготовка допускается только в черновике без групп.")

    def _preparation_budget(self, campaign: dict[str, Any], *, observe_only: bool = False) -> int:
        cap = self._budget_minor(campaign)
        self._require_placement(campaign, observe_only=observe_only)
        self._check_budget(campaign, cap, cap, expected_state="OFF")
        if campaign.get("Status") != "DRAFT":
            raise CampaignBlocked("Группу можно подготовить только в выключенном черновике.")
        return cap

    def registered_measurement_link(self, campaign_id: int, *, create: bool = False) -> dict[str, Any] | None:
        from urllib.parse import urlsplit
        from services.admin_ad_links import direct_campaign_link, growth_measurement_origin
        import sqlite3

        self.require_target(campaign_id)
        if create and urlsplit(growth_measurement_origin()).netloc != urlsplit(direct_landing_url()).netloc:
            return None
        try:
            link = direct_campaign_link(self.account, campaign_id, create=create)
        except (sqlite3.Error, OSError, ValueError) as exc:
            if create:
                raise CampaignBlocked("Не удалось создать подтверждённую ссылку кампании.") from exc
            return None
        if link and urlsplit(link["tracking_url"]).netloc != urlsplit(direct_landing_url()).netloc:
            return None
        return link

    def preparation_landing(self, campaign_id: int, *, create: bool = False) -> str:
        # Configuration is opt-in. The operator sees the exact link in the
        # existing preparation/approval UI; never rewrite already served ads.
        landing = direct_landing_url()
        if os.getenv("GROWTH_YANDEX_CAMPAIGN_MEASUREMENT_ENABLED", "").lower() not in {"1", "true"}:
            return landing
        link = self.registered_measurement_link(campaign_id, create=create)
        if not link:
            raise CampaignBlocked("Не настроена подтверждённая HTTPS-ссылка для учёта переходов кампании.")
        return str(link["tracking_url"])

    def _require_campaign_landing(self, campaign_id: int, actual: Any) -> str:
        if actual == direct_landing_url():
            return actual
        link = self.registered_measurement_link(campaign_id)
        if link and actual == link["tracking_url"]:
            return str(actual)
        raise CampaignBlocked("Страница объявления не соответствует кампании или кабинету.")

    def observed_measurement_link(self, campaign_id: int) -> dict[str, Any] | None:
        """Read only: a copied/manual label or foreign campaign cannot prove the binding."""
        link = self.registered_measurement_link(campaign_id)
        if not link:
            return None
        ad = self._single_ad(campaign_id, None, with_copy=True)
        creative = ad.get("ResponsiveAd")
        if ad.get("Type") == "RESPONSIVE_AD" and isinstance(creative, dict) and creative.get("Href") == link["tracking_url"]:
            return link
        return None

    def preparation_candidate(self, campaign_id: int) -> dict[str, Any]:
        campaign = self.read(campaign_id)
        cap = self._preparation_budget(campaign)
        self._require_empty_ad_groups(self._preparation_group_query(campaign_id))
        name = campaign.get("Name")
        return {"account": self.account, "campaign_id": campaign_id, "weekly_budget_minor": cap,
                "campaign_name": " ".join(name.split())[:120] if isinstance(name, str) else "",
                "landing_url": self.preparation_landing(campaign_id, create=True), **self._require_placement(campaign)}

    def _read_campaign(self, campaign_id: int, *, draft_fields: bool = False) -> dict[str, Any]:
        result = self._call("get", {
            "SelectionCriteria": {"Ids": [campaign_id]},
            "FieldNames": [*_FIELDS, "StartDate", "TimeZone"] if draft_fields else _FIELDS,
            "UnifiedCampaignFieldNames": ["BiddingStrategy", "PackageBiddingStrategy", "WeeklyBudgetRollover"],
        })
        rows = result.get("Campaigns")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise CampaignBlocked("Кампания не найдена в указанном кабинете.")
        row = rows[0]
        if type(row.get("Id")) is not int or row["Id"] != campaign_id:
            raise CampaignBlocked("Ответ не соответствует выбранной кампании.")
        return row

    def validate_draft(self, name: Any, start_date: Any, weekly_minor: Any, *,
                       placement: str | None = None, bid_ceiling_minor: Any = None) -> dict[str, Any]:
        text = " ".join(str(name or "").split())
        if not 1 <= len(text) <= 120:
            raise CampaignBlocked("Название черновика должно быть от 1 до 120 символов.")
        try:
            start = date.fromisoformat(str(start_date))
        except ValueError as exc:
            raise CampaignBlocked("Укажите дату начала как ГГГГ-ММ-ДД.") from exc
        today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        if not 0 <= (start - today).days <= 31:
            raise CampaignBlocked("Дата начала должна быть в пределах ближайших 32 дней.")
        minor = bounded_int(weekly_minor)
        if minor > min(self.max_weekly_minor, 10**12):
            raise CampaignBlocked("Бюджет превышает разрешённый лимит.")
        binding: dict[str, Any] = {}
        if placement == "max":
            require_max_placement_contract()
        if placement == "network":
            if not direct_network_drafts_enabled():
                raise CampaignBlocked("Черновики для РСЯ отключены.")
            ceiling = bounded_int(bid_ceiling_minor)
            if ceiling > minor:
                raise CampaignBlocked("Максимум за клик не может превышать недельный бюджет.")
            binding = {"placement": "network", "bid_ceiling_minor": ceiling}
        elif placement not in (None, "search") or bid_ceiling_minor is not None:
            raise CampaignBlocked("Недопустимый режим размещения или лимит клика.")
        return {"draft_name": text, "start_date": start.isoformat(), "weekly_budget_minor": minor, **binding}

    def create_draft(
        self, request_id: int, payload: dict[str, Any], *, authorize: Callable[[], None],
    ) -> dict[str, Any]:
        draft = self.validate_draft(payload.get("draft_name"), payload.get("start_date"), payload.get("weekly_budget_minor"), **placement_payload(payload))
        name = f"{draft['draft_name']} [Metro #{request_id}]"
        authorize()
        try:
            reply = self._call("add", {"Campaigns": [{
                "Name": name, "StartDate": draft["start_date"], "TimeZone": "Europe/Moscow",
                "UnifiedCampaign": self._bidding_strategy(draft["weekly_budget_minor"], **placement_payload(draft)),
            }]})
        except CampaignUnconfirmed as exc:
            raise CampaignReadbackUnconfirmed(
                "Ответ на создание черновика не подтверждён.", draft_lookup=1,
            ) from exc
        rows = reply.get("AddResults")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise CampaignReadbackUnconfirmed("Нет подтверждения создания черновика.", draft_lookup=1)
        if rows[0].get("Errors"):
            raise CampaignBlocked("Директ отклонил создание черновика.")
        campaign_id = rows[0].get("Id")
        if type(campaign_id) is not int or not 0 < campaign_id < 10**18:
            raise CampaignReadbackUnconfirmed("Не получен номер черновика Директа.", draft_lookup=1)
        try:
            proof = self._created_draft_state(request_id, campaign_id, draft)
        except (CampaignBlocked, CampaignUnconfirmed) as exc:
            # There is a provider ID; later read it in the same account. Do
            # not search by name or repeat Campaigns.add after an uncertain read.
            raise CampaignReadbackUnconfirmed(
                "Новый черновик не подтверждён повторным чтением.", created_campaign_id=campaign_id,
            ) from exc
        return {**proof, "changed": True}

    def _created_draft_state(
        self, request_id: int, campaign_id: int, payload: dict[str, Any],
    ) -> dict[str, Any]:
        observed = self._read_campaign(campaign_id, draft_fields=True)
        budget = bounded_int(payload.get("weekly_budget_minor"))
        if (
            observed.get("Status") != "DRAFT" or observed.get("State") != "OFF"
            or observed.get("Type") != "UNIFIED_CAMPAIGN"
            or observed.get("Name") != f"{payload['draft_name']} [Metro #{request_id}]"
            or observed.get("StartDate") != payload["start_date"] or observed.get("TimeZone") != "Europe/Moscow"
            or observed.get("Currency") != "RUB" or self._budget_minor(observed) != budget
            or self._placement_binding(observed) != placement_payload(payload)
        ):
            raise CampaignUnconfirmed("Директ не подтвердил выключенный черновик с заданными датой и бюджетом.")
        return {"campaign_id": campaign_id, "state": "OFF", "weekly_budget_minor": budget, "draft": True, **placement_payload(payload)}

    def reconcile_created_draft(self, request_id: int, campaign_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        # A past start date does not prevent verifying an already created draft.
        return {**self._created_draft_state(request_id, campaign_id, payload), "observed_only": True}

    def find_created_draft(
        self, request_id: int, payload: dict[str, Any], *, authorize: Callable[[], None],
    ) -> dict[str, Any]:
        # Only the owner can initiate this account-wide lookup. Never publish,
        # re-create, disclose other drafts, or accept a partial selection.
        page_size = 100
        authorize()
        result = self._call("get", {
            "SelectionCriteria": {"Types": ["UNIFIED_CAMPAIGN"], "Statuses": ["DRAFT"], "States": ["OFF"]},
            "FieldNames": ["Id", "Name"], "Page": {"Limit": page_size},
        })
        rows = result.get("Campaigns")
        if not isinstance(rows, list) or len(rows) > page_size or "LimitedBy" in result:
            raise CampaignUnconfirmed("Не удалось проверить полный список выключенных черновиков.")
        wanted = f"{payload['draft_name']} [Metro #{request_id}]"
        seen: set[int] = set()
        candidates: list[int] = []
        for row in rows:
            if not isinstance(row, dict):
                raise CampaignUnconfirmed("Директ вернул непроверяемый список черновиков.")
            campaign_id, name = row.get("Id"), row.get("Name")
            if type(campaign_id) is not int or not 0 < campaign_id < 10**18 or campaign_id in seen or not isinstance(name, str):
                raise CampaignUnconfirmed("Директ вернул непроверяемый список черновиков.")
            seen.add(campaign_id)
            if name == wanted:
                candidates.append(campaign_id)
        if len(candidates) != 1:
            raise CampaignUnconfirmed("Однозначный черновик не найден. Повторного создания не будет.")
        authorize()
        return {**self.reconcile_created_draft(request_id, candidates[0], payload), "found_by": "draft_marker"}

    def report_landing_url(self, campaign_id: int) -> str:
        """Read the exact current link of a single accepted responsive ad."""
        self.require_target(campaign_id)
        ad = self._single_ad(campaign_id, None, with_copy=True)
        creative = ad.get("ResponsiveAd")
        if (ad.get("Type") != "RESPONSIVE_AD" or ad.get("Status") != "ACCEPTED"
                or not isinstance(creative, dict) or not isinstance(creative.get("Href"), str)):
            raise CampaignUnconfirmed("Посадочная ссылка объявления не подтверждена.")
        return creative["Href"]

    def results(self, campaign_id: int, since: date, until: date) -> dict[str, int | str]:
        campaign = self.read(campaign_id)
        if campaign.get("Currency") != "RUB":
            raise CampaignBlocked("Отчёт поддерживает только рубли.")
        totals = self._report_totals((campaign_id,), since, until).get(campaign_id)
        return {**(totals or {"impressions": 0, "clicks": 0, "spend_minor": 0, "row_count": 0}),
                "state": str(campaign.get("State") or ""), "moderation": str(campaign.get("Status") or "")}

    def _monthly_campaign_inventory(
        self, *, account_scope: bool, with_limits: bool = False, with_identity: bool = False,
    ) -> dict[int, dict[str, Any]]:
        if len(self.allowed_ids) > 50:
            raise CampaignBlocked("Для сводного отчёта настройте не более 50 разрешённых кампаний.")
        if not self.allowed_ids and not account_scope:
            if with_identity and not with_limits:
                return {}
            raise CampaignBlocked("Для сводного отчёта выберите разрешённые кампании.")
        # Direct omits CONVERTED campaigns unless their state or IDs are
        # requested explicitly. The write guard's spend scope is wider than
        # its campaign allowlist; it does not gain write access to more IDs.
        selection: dict[str, Any] = (
            {"States": ["ARCHIVED", "CONVERTED", "ENDED", "OFF", "ON", "SUSPENDED"]}
            if account_scope else {"Ids": sorted(self.allowed_ids)}
        )
        params: dict[str, Any] = {"SelectionCriteria": selection, "FieldNames": ["Id", "Currency"]}
        if account_scope:
            params["Page"] = {"Limit": 51}
        if with_identity:
            params["FieldNames"] += ["Name", "State", "Status", "StatusPayment", "Type"]
        if with_limits:
            params["FieldNames"] = list(dict.fromkeys([*params["FieldNames"], "State", "Status", "Type", "TimeZone"]))
            params["UnifiedCampaignFieldNames"] = ["BiddingStrategy", "PackageBiddingStrategy", "WeeklyBudgetRollover"]
        result = self._call("get", params)
        rows = result.get("Campaigns")
        if (not isinstance(rows, list) or len(rows) > 50 or result.get("LimitedBy") is not None
                or (not rows and (self.allowed_ids or not with_identity or with_limits))):
            raise CampaignUnconfirmed("Не удалось подтвердить полный список кампаний.")
        verified: dict[int, dict[str, Any]] = {}
        for row in rows:
            if (
                not isinstance(row, dict) or type(row.get("Id")) is not int or row["Id"] <= 0
                or row["Id"] in verified or row.get("Currency") != "RUB"
            ):
                raise CampaignUnconfirmed("Не удалось подтвердить валюту всех кампаний.")
            verified[row["Id"]] = row
        if not self.allowed_ids <= verified.keys() or (not account_scope and verified.keys() != self.allowed_ids):
            raise CampaignUnconfirmed("Не подтверждён полный список кампаний для отчёта.")
        return verified

    def _monthly_costs(self, ids: frozenset[int], since: date, until: date) -> dict[int, int]:
        aggregates = self._report_totals(tuple(sorted(ids)), since, until)
        return {cid: totals["spend_minor"] for cid, totals in aggregates.items()}

    def monthly_spend(
        self, since: date, until: date, *, account_scope: bool = False,
    ) -> tuple[dict[int, int], frozenset[int]]:
        ids = frozenset(self._monthly_campaign_inventory(account_scope=account_scope))
        return self._monthly_costs(ids, since, until), ids

    def _ongoing_weekly_limits_by_campaign(self, inventory: dict[int, dict[str, Any]], *, exclude: int | None = None) -> dict[int, int]:
        limits: dict[int, int] = {}
        for cid, row in inventory.items():
            state, status = row.get("State"), row.get("Status")
            if state not in ("ARCHIVED", "CONVERTED", "ENDED", "OFF", "ON", "SUSPENDED"):
                raise CampaignUnconfirmed("Не подтверждено состояние кампаний для месячной проверки.")
            if cid == exclude:
                if row.get("TimeZone") != "Europe/Moscow":
                    raise CampaignUnconfirmed("Часовой пояс кампании для недельного резерва не подтверждён.")
                continue
            if state in {"ARCHIVED", "CONVERTED", "ENDED", "SUSPENDED"}:
                continue
            if state == "OFF" and status in ("DRAFT", "REJECTED"):
                continue
            if state == "OFF" and status not in ("ACCEPTED", "MODERATION"):
                raise CampaignUnconfirmed("Не подтверждён статус выключенной кампании.")
            if row.get("TimeZone") != "Europe/Moscow":
                raise CampaignUnconfirmed("Часовой пояс активной кампании не подтверждён.")
            limit = self._budget_minor(row) if row.get("Type") == "UNIFIED_CAMPAIGN" else 0
            if limit <= 0:
                raise CampaignUnconfirmed("Недельный лимит другой кампании не подтверждён.")
            limits[cid] = limit
        return limits

    def _ongoing_weekly_limits(self, inventory: dict[int, dict[str, Any]], *, exclude: int | None = None) -> tuple[int, ...]:
        return tuple(self._ongoing_weekly_limits_by_campaign(inventory, exclude=exclude).values())

    def weekly_budget_admission(self, campaign_id: int, since: date, until: date) -> tuple[dict[int, int], dict[int, int]]:
        self.require_target(campaign_id)
        inventory = self._monthly_campaign_inventory(account_scope=True, with_limits=True)
        if campaign_id not in inventory or inventory[campaign_id].get("TimeZone") != "Europe/Moscow":
            raise CampaignUnconfirmed("Недельный часовой пояс не подтверждён.")
        limits = self._ongoing_weekly_limits_by_campaign(inventory)
        costs = self._monthly_costs(frozenset(inventory), since, until)
        if set(costs) != set(inventory) or any(type(n) is not int or n < 0 for n in costs.values()):
            raise CampaignUnconfirmed("Не подтверждены расходы всех кампаний за неделю.")
        return costs, limits

    def weekly_budget_observation(self, since: date, until: date, *, authorize: Callable[[], None]) -> tuple[dict[int, int], dict[int, int]]:
        """Owner-authorized account inventory and report, no write or target permission."""
        authorize()
        inventory = self._monthly_campaign_inventory(account_scope=True, with_limits=True)
        authorize()
        limits = self._ongoing_weekly_limits_by_campaign(inventory)
        costs = self._monthly_costs(frozenset(inventory), since, until)
        authorize()
        current = self._monthly_campaign_inventory(account_scope=True, with_limits=True)
        authorize()
        if (current != inventory or not inventory or set(costs) != set(inventory)
                or not set(limits) <= set(costs) or any(type(n) is not int or n < 0 for n in costs.values())):
            raise CampaignUnconfirmed("Не подтверждены расходы всех кампаний за неделю.")
        return costs, limits

    def monthly_spend_overview(self, since: date, until: date) -> tuple[dict[int, int], frozenset[int], tuple[int, ...] | None]:
        """Owner view of spend plus recurring authorized limits; incomplete limits remain unknown."""
        inventory = self._monthly_campaign_inventory(account_scope=True, with_limits=True)
        ids = frozenset(inventory)
        try:
            weekly = self._ongoing_weekly_limits(inventory)
        except CampaignUnconfirmed:
            weekly = None
        return self._monthly_costs(ids, since, until), ids, weekly

    def daily_account_spend(
        self, since: date, until: date, *, authorize: Callable[[], None],
    ) -> tuple[dict[date, int | None], int | None, int]:
        """Whole-account daily evidence; a missing campaign/day is not zero.

        Direct Reports supports Date, CampaignId, Cost (official example:
        https://yandex.ru/dev/direct/doc/ru/example). Compare inventory before
        and after; no new API or write authority is introduced.
        """
        authorize()
        inventory = self._monthly_campaign_inventory(account_scope=True, with_limits=True)
        authorize()
        ids = frozenset(inventory)
        if not ids:
            raise CampaignUnconfirmed("Не подтверждён полный список кампаний.")
        if type(since) is not date or type(until) is not date or not 0 <= (until - since).days <= 31:
            raise CampaignBlocked("Некорректный диапазон отчёта.")
        days: dict[date, dict[int, int]] = {since + timedelta(days=index): {} for index in range((until - since).days + 1)}
        for campaign, values, metrics in self._report_rows(tuple(sorted(ids)), since, until, dimensions=("Date",)):
            try:
                day = date.fromisoformat(values[0])
            except (ValueError, IndexError):
                raise CampaignUnconfirmed("Не подтверждена дата расхода.") from None
            if (day not in days or day.isoformat() != values[0] or campaign not in ids
                    or campaign in days[day] or type(metrics["spend_minor"]) is not int
                    or not 0 <= metrics["spend_minor"] < 2**63):
                raise CampaignUnconfirmed("Не подтверждена разбивка расходов по дням.")
            days[day][campaign] = metrics["spend_minor"]
        authorize()
        current = self._monthly_campaign_inventory(account_scope=True, with_limits=True)
        authorize()
        if current != inventory:
            raise CampaignUnconfirmed("Состав или состояние кампаний изменились во время сверки.")
        result = {day: sum(rows.values()) if set(rows) == ids and sum(rows.values()) < 2**63 else None
                  for day, rows in days.items()}
        try:
            limits = self._ongoing_weekly_limits(inventory)
        except CampaignUnconfirmed:
            gross_weekly = None
        else:
            gross_weekly = sum((limit * 122 + 99) // 100 for limit in limits)
        return result, gross_weekly if gross_weekly is None or gross_weekly < 2**63 else None, len(ids)

    def monthly_spend_admission(
        self, campaign_id: int, since: date, until: date,
    ) -> tuple[dict[int, int], frozenset[int], tuple[int, ...]]:
        self.require_target(campaign_id)
        inventory = self._monthly_campaign_inventory(account_scope=True, with_limits=True)
        other_limits = self._ongoing_weekly_limits(inventory, exclude=campaign_id)
        ids = frozenset(inventory)
        return self._monthly_costs(ids, since, until), ids, other_limits

    def _report_rows(
        self, ids: tuple[int, ...], since: date, until: date, *, dimensions: tuple[str, ...] = (),
        report_type: str = "CAMPAIGN_PERFORMANCE_REPORT",
    ) -> list[tuple[int, tuple[str, ...], dict[str, int]]]:
        """Shared strict transport/parser for totals and documented segmented Reports."""
        if type(since) is not date or type(until) is not date or not 0 <= (until - since).days <= 31:
            raise CampaignBlocked("Отчёт поддерживает период до 32 дней.")
        if not ids or len(ids) != len(set(ids)) or any(type(cid) is not int or cid <= 0 for cid in ids):
            raise CampaignBlocked("Не подтверждены кампании для отчёта.")
        fields = ["CampaignId", *dimensions, "Impressions", "Clicks", "Cost"]
        valid_ids = {str(campaign_id): campaign_id for campaign_id in ids}
        report_key = next(iter(valid_ids)) if len(ids) == 1 else sha256(",".join(valid_ids).encode()).hexdigest()[:20]
        if dimensions:
            report_key += "-" + sha256(",".join(dimensions).encode()).hexdigest()[:12]
        token = self._oauth_access()
        try:
            response = requests.post(
                _REPORTS_ENDPOINT,
                json={"params": {
                    "SelectionCriteria": {"DateFrom": since.isoformat(), "DateTo": until.isoformat(),
                                          "Filter": [{"Field": "CampaignId", "Operator": "IN",
                                                      "Values": list(valid_ids)}]},
                    "FieldNames": fields, "ReportName": f"metro-{report_key}-{since}-{until}",
                    "ReportType": report_type, "DateRangeType": "CUSTOM_DATE",
                    "Format": "TSV", "IncludeVAT": "YES", "IncludeSubscriptionDiscount": "YES",
                }},
                headers={
                    "Authorization": f"Bearer {token}", "Client-Login": self.account,
                    "processingMode": "online", "returnMoneyInMicros": "false",
                    "skipReportHeader": "true", "skipReportSummary": "true",
                },
                timeout=(3, 10), allow_redirects=False,
            )
        except requests.RequestException:
            raise CampaignUnconfirmed("Отчёт Директа недоступен.") from None
        if response.status_code in {201, 202}:
            raise CampaignUnconfirmed("Директ ещё готовит отчёт. Запросите позже.")
        if response.status_code != 200 or len(response.content) > 65536:
            raise CampaignUnconfirmed("Нет подтверждённого отчёта Директа.")
        try:
            rows = csv.DictReader(io.StringIO(response.content.decode("utf-8-sig")), delimiter="\t")
            if rows.fieldnames != fields:
                raise ValueError("unexpected report header")
            parsed = []
            seen = set()
            for row in rows:
                if None in row or any(value is None for value in row.values()) or row["CampaignId"] not in valid_ids:
                    raise ValueError("unexpected campaign")
                campaign_id = valid_ids[row["CampaignId"]]
                key = (campaign_id, *(row[field] for field in dimensions))
                if (dimensions or len(ids) > 1) and key in seen:
                    raise ValueError("duplicate report row")
                seen.add(key)
                if not all(re.fullmatch(r"[0-9]{1,18}", row[k]) for k in ("Impressions", "Clicks")):
                    raise ValueError("invalid counters")
                if not re.fullmatch(r"[0-9]{1,15}(?:[.][0-9]{1,2})?", row["Cost"]):
                    raise ValueError("invalid cost")
                parsed.append((campaign_id, tuple(row[field] for field in dimensions), {
                    "impressions": int(row["Impressions"]), "clicks": int(row["Clicks"]),
                    "spend_minor": int(Decimal(row["Cost"]) * 100),
                }))
            return parsed
        except (ValueError, csv.Error) as exc:
            raise CampaignUnconfirmed("Данные отчёта Директа не подтверждены.") from exc

    def _report_totals(
        self, ids: tuple[int, ...], since: date, until: date,
    ) -> dict[int, dict[str, int]]:
        aggregates: dict[int, dict[str, int]] = {}
        for campaign_id, _, metrics in self._report_rows(ids, since, until):
            totals = aggregates.setdefault(campaign_id, {"impressions": 0, "clicks": 0, "spend_minor": 0, "row_count": 0})
            totals["row_count"] += 1
            for key, value in metrics.items():
                totals[key] += value
        return aggregates

    @staticmethod
    def _provider_text(value: Any, *, limit: int = 120) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > 1000:
            raise CampaignUnconfirmed("Поле рекламного объекта не подтверждено.")
        return " ".join(value.split())[:limit]

    def list_campaign_inventory(self, *, account_scope: bool = False) -> list[dict[str, Any]]:
        """Read exact bounded inventory; account-wide scope does not confer write access."""
        inventory = self._monthly_campaign_inventory(account_scope=account_scope, with_identity=True)
        return [{
            "campaign_id": cid, "name": self._provider_text(row.get("Name")),
            "state": self._provider_text(row.get("State")), "moderation": self._provider_text(row.get("Status")),
            "payment_status": self._provider_text(row.get("StatusPayment")),
            "currency": row["Currency"], "type": self._provider_text(row.get("Type")),
            "manageable": cid in self.allowed_ids,
        } for cid, row in sorted(inventory.items())]

    def _campaign_children(self, campaign_id: int, *, ads: bool) -> list[dict[str, Any]]:
        self.require_target(campaign_id)
        fields = ["Id", "CampaignId", "Type", "Status"]
        fields += ["AdGroupId", "State"] if ads else ["Name"]
        collection = "Ads" if ads else "AdGroups"
        result = self._call("get", {"SelectionCriteria": {"CampaignIds": [campaign_id]},
                                   "FieldNames": fields, "Page": {"Limit": 101}},
                            endpoint=_ADS_ENDPOINT if ads else _GROUPS_ENDPOINT)
        rows = result.get(collection)
        if not isinstance(rows, list) or len(rows) > 100 or result.get("LimitedBy") is not None:
            raise CampaignUnconfirmed("Не подтверждён полный список объявлений или групп (до 100).")
        verified = {}
        for row in rows:
            if (not isinstance(row, dict) or type(row.get("Id")) is not int or row["Id"] <= 0
                    or row["Id"] in verified or type(row.get("CampaignId")) is not int
                    or row["CampaignId"] != campaign_id):
                raise CampaignUnconfirmed("Ответ не соответствует выбранной кампании.")
            item = {"ad_id" if ads else "ad_group_id": row["Id"], "campaign_id": campaign_id,
                    "type": self._provider_text(row.get("Type")), "moderation": self._provider_text(row.get("Status"))}
            if ads:
                if type(row.get("AdGroupId")) is not int or row["AdGroupId"] <= 0:
                    raise CampaignUnconfirmed("Группа объявления не подтверждена.")
                item.update(ad_group_id=row["AdGroupId"], state=self._provider_text(row.get("State")))
            else:
                item["name"] = self._provider_text(row.get("Name"))
            verified[row["Id"]] = item
        return list(verified.values())

    def list_ad_groups(self, campaign_id: int) -> list[dict[str, Any]]:
        return self._campaign_children(campaign_id, ads=False)

    def list_ads(self, campaign_id: int) -> list[dict[str, Any]]:
        return self._campaign_children(campaign_id, ads=True)

    @staticmethod
    def _dimension_id(value: str) -> int | None:
        # Direct documents a dash for unavailable or historical criterion IDs.
        if value in ("", "-"):
            return None
        if not re.fullmatch(r"[1-9][0-9]{0,17}", value):
            raise CampaignUnconfirmed("Некорректный ID в отчёте Директа.")
        return int(value)

    @staticmethod
    def _performance_ratios(metrics: dict[str, int]) -> dict[str, float | None]:
        return {
            "ctr_pct": round(metrics["clicks"] * 100 / metrics["impressions"], 2) if metrics["impressions"] else None,
            "cpc_minor": round(metrics["spend_minor"] / metrics["clicks"], 2) if metrics["clicks"] else None,
        }

    def _segmented_performance(self, campaign_id: int, since: date, until: date, *,
                               dimensions: tuple[str, ...], report_type: str) -> list[dict[str, Any]]:
        self.require_target(campaign_id)
        if self.read(campaign_id).get("Currency") != "RUB":
            raise CampaignBlocked("Отчёт поддерживает только рубли.")
        report = []
        seen = set()
        for cid, values, metrics in self._report_rows((campaign_id,), since, until,
                                                     dimensions=dimensions, report_type=report_type):
            keys = {"AdGroupId": "ad_group_id", "AdId": "ad_id", "CriteriaId": "criterion_id",
                    "CriteriaType": "criterion_type", "AdNetworkType": "network_type", "Placement": "placement"}
            row = {keys[name]: self._dimension_id(value) if name.endswith("Id") else
                   (None if value in ("", "-") else self._provider_text(value))
                   for name, value in zip(dimensions, values, strict=True)}
            if row.get("network_type") not in (None, "SEARCH", "AD_NETWORK"):
                raise CampaignUnconfirmed("Площадка показа не подтверждена.")
            key = tuple(row.values())
            if key in seen:
                raise CampaignUnconfirmed("Повтор измерения в отчёте Директа.")
            seen.add(key)
            report.append({"campaign_id": cid, **row, **metrics, **self._performance_ratios(metrics)})
        return report

    def get_ad_performance(self, campaign_id: int, since: date, until: date) -> list[dict[str, Any]]:
        return self._segmented_performance(campaign_id, since, until, dimensions=("AdGroupId", "AdId"),
                                           report_type="AD_PERFORMANCE_REPORT")

    def get_keyword_performance(self, campaign_id: int, since: date, until: date) -> list[dict[str, Any]]:
        # Includes all criterion types distinctly; never mislabel autotargeting as manual keywords.
        return self._segmented_performance(campaign_id, since, until, dimensions=("AdGroupId", "CriteriaId", "CriteriaType"),
                                           report_type="CRITERIA_PERFORMANCE_REPORT")

    def get_placement_performance(self, campaign_id: int, since: date, until: date) -> list[dict[str, Any]]:
        return self._segmented_performance(campaign_id, since, until, dimensions=("AdNetworkType", "Placement"),
                                           report_type="CUSTOM_REPORT")

    def campaign_control_candidate(self, campaign_id: int, action: str) -> dict[str, Any]:
        current = self.read(campaign_id)
        name = current.get("Name")
        snapshot = {"account": self.account, "campaign_id": campaign_id,
                    "name": " ".join(name.split())[:120] if isinstance(name, str) else ""}
        if action == "campaign_pause":
            if current.get("State") != "ON":
                raise CampaignBlocked("Кампания не включена. Открывать заявку на остановку не нужно.")
            return snapshot
        cap = self._budget_minor(current)
        # A stopped campaign above the newly configured maximum must still be
        # eligible to request a decrease; only the proposed budget is capped.
        check_cap = min(cap, self.max_weekly_minor) if action == "budget_change" else cap
        self._check_budget(current, cap, check_cap, expected_state="SUSPENDED")
        if action == "campaign_resume":
            self._require_resumable(current)
        return {**snapshot, "weekly_budget_minor": cap, **self._require_placement(current)}

    @staticmethod
    def _require_resumable(record: dict[str, Any]) -> None:
        if record.get("Status") != "ACCEPTED" or record.get("StatusPayment") != "ALLOWED":
            raise CampaignBlocked("Кампания не прошла проверку готовности к показам.")

    def reconcile_campaign_state(
        self, campaign_id: int, *, resumed: bool, expected_weekly_minor: int | None,
        expected_placement: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = self.read(campaign_id)
        desired = "ON" if resumed else "SUSPENDED"
        if row.get("State") != desired:
            raise CampaignUnconfirmed(
                "Директ пока не подтвердил включение кампании." if resumed
                else "Директ пока не подтвердил остановку кампании."
            )
        if resumed and (expected_weekly_minor is None or row.get("Type") != "UNIFIED_CAMPAIGN"
                        or row.get("Status") != "ACCEPTED" or row.get("StatusPayment") != "ALLOWED"):
            raise CampaignUnconfirmed("Включение видно, но готовность кампании к показам не подтверждена.")
        evidence: dict[str, Any] = {"campaign_id": campaign_id, "state": desired, "observed_only": True}
        if expected_weekly_minor is not None:
            if row.get("Currency") != "RUB" or self._budget_minor(row) != expected_weekly_minor:
                raise CampaignUnconfirmed("Состояние видно, но согласованный бюджет не подтверждён.")
            if self._placement_binding(row) != (expected_placement or {}):
                raise CampaignUnconfirmed("Состояние видно, но согласованное размещение не подтверждено.")
            evidence.update(weekly_budget_minor=expected_weekly_minor, **(expected_placement or {}))
        return evidence

    def execute(
        self, action: str, campaign_id: int, payload: dict[str, Any],
        *, authorize: Callable[[], None],
    ) -> dict[str, Any]:
        before = self.read(campaign_id)
        selection = {"SelectionCriteria": {"Ids": [campaign_id]}}
        if action == "campaign_launch":
            return self._submit_for_moderation(before, campaign_id, payload, authorize)
        if action == "campaign_pause":
            method, params, desired = "suspend", selection, "SUSPENDED"
            if before.get("State") == desired:
                return {"campaign_id": campaign_id, "state": desired, "changed": False}
            if before.get("State") != "ON":
                raise CampaignBlocked("Остановить можно только кампанию с показами.")
        elif action in {"campaign_resume", "budget_change"}:
            previous_minor = bounded_int(payload.get("previous_weekly_minor"))
            desired_minor = bounded_int(payload.get("weekly_budget_minor"))
            self._check_budget(before, previous_minor, desired_minor, expected_state="SUSPENDED")
            binding = self._require_placement(before, payload)
            if binding and desired_minor < binding["bid_ceiling_minor"]:
                raise CampaignBlocked("Новый недельный бюджет не покрывает согласованный максимум за клик.")
            if action == "campaign_resume":
                if previous_minor != desired_minor:
                    raise CampaignBlocked("Возобновление не меняет согласованный бюджет.")
                self._require_resumable(before)
                method, params, desired = "resume", selection, "ON"
            else:
                method = "update"
                params = {"Campaigns": [{"Id": campaign_id,
                                         "UnifiedCampaign": self._bidding_strategy(desired_minor, **binding)}]}
                desired = "SUSPENDED"
        else:
            raise CampaignBlocked("Действие не поддерживается Директом в этом контуре.")

        authorize()  # Recheck the kill switch, actor, approval and binding after the read.
        result = self._call(method, params)
        rows = result.get(f"{method.title()}Results")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise CampaignUnconfirmed("Нет подтверждения операции от Директа.")
        if rows[0].get("Errors"):
            raise CampaignBlocked("Директ отклонил изменение кампании.")
        if type(rows[0].get("Id")) is not int or rows[0]["Id"] != campaign_id:
            raise CampaignUnconfirmed("Директ не подтвердил нужную кампанию.")
        # An action receipt is insufficient; verify the exact desired state.
        try:
            after = self.read(campaign_id)
            if after.get("State") != desired or (
                action != "campaign_pause" and (self._budget_minor(after) != desired_minor
                                                 or self._placement_binding(after) != binding)
            ):
                raise CampaignUnconfirmed("Изменение принято, но итоговое состояние не подтверждено.")
        except CampaignBlocked as exc:
            # Once the provider accepted the write, malformed strategy or
            # placement in readback is uncertainty, not a proven rejection.
            raise CampaignUnconfirmed("Повторное чтение кампании не подтвердилось.") from exc
        return {"campaign_id": campaign_id, "state": desired, "changed": True,
                **({"weekly_budget_minor": desired_minor, **binding} if action != "campaign_pause" else {})}

    def _targeting_snapshot(
        self, campaign_id: int, group_id: int, *, network: bool, cap: int,
        keyword_statuses: tuple[str, ...], preparing: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        # Keywords.get includes both manual phrases and the provider-owned
        # service row. Never use a filtered selection that hides extra targets.
        result = self._call("get", {
            "SelectionCriteria": {"AdGroupIds": [group_id]},
            "FieldNames": ["Id", "CampaignId", "AdGroupId", "Keyword", "Bid", "Status",
                           "State", "AutotargetingSearchBidIsAuto"],
            "AutotargetingSettingsCategoriesFieldNames": list(_AUTO_CATEGORIES),
            "AutotargetingSettingsBrandOptionsFieldNames": list(_AUTO_BRANDS),
            "Page": {"Limit": 3},
        }, endpoint=_KEYWORDS_ENDPOINT)
        rows = result.get("Keywords")
        if (result.get("LimitedBy") is not None or not isinstance(rows, list) or not 1 <= len(rows) <= 2
                or any(not isinstance(row, dict) for row in rows)):
            raise CampaignUnconfirmed("Не подтверждён полный состав условий показа.")
        manual = [row for row in rows if row.get("Keyword") != _AUTO_KEYWORD]
        auto = [row for row in rows if row.get("Keyword") == _AUTO_KEYWORD]
        if len(manual) != 1 or len(auto) > 1:
            raise CampaignBlocked("Нужна ровно одна ручная фраза и не более одного условия автотаргетинга.")
        ids = set()
        for row in rows:
            identity = bounded_int(row.get("Id"))
            if (identity in ids or row.get("CampaignId") != campaign_id or row.get("AdGroupId") != group_id
                    or row.get("State") not in ("ON", "OFF", "SUSPENDED")
                    or row.get("Status") not in keyword_statuses):
                raise CampaignBlocked("Состояние или принадлежность условия показа не подтверждены.")
            ids.add(identity)
        phrase = manual[0]
        if phrase["State"] != "ON" and not preparing:
            raise CampaignBlocked("Ручная фраза не активна. Проверьте её состояние в Директе.")
        # An audience target is not an OfferRetargeting flag. For the current
        # one-phrase product do not approve additional segments or interests.
        # They can widen placement, and we have no separate consent or review.
        audience = self._call("get", {
            "SelectionCriteria": {"AdGroupIds": [group_id]},
            "FieldNames": ["Id", "CampaignId", "AdGroupId", "RetargetingListId", "InterestId", "State"],
            "Page": {"Limit": 1},
        }, endpoint=_AUDIENCE_ENDPOINT)
        targets = audience.get("AudienceTargets")
        if audience.get("LimitedBy") is not None or not isinstance(targets, list):
            raise CampaignUnconfirmed("Директ не подтвердил состав сегментов аудитории.")
        if targets:
            raise CampaignBlocked("В группе есть отдельное условие аудитории. Пока бот не согласовывает такие сегменты.")
        proof: dict[str, Any] = {"manual_state": phrase["State"], "audience_targets": "none_observed",
                                 "autotargeting": {"state": "not_returned"}}
        if auto:
            row = auto[0]
            service: dict[str, Any] = {"id": bounded_int(row["Id"]), "state": row["State"]}
            settings = row.get("AutotargetingSettings")
            if settings is not None:
                if not isinstance(settings, dict) or set(settings) != {"Categories", "BrandOptions"}:
                    raise CampaignUnconfirmed("Настройки автотаргетинга неизвестны.")
                for key, fields in (("Categories", _AUTO_CATEGORIES), ("BrandOptions", _AUTO_BRANDS)):
                    values = settings[key]
                    if (not isinstance(values, dict) or set(values) != set(fields)
                            or any(value not in ("YES", "NO") for value in values.values())):
                        raise CampaignUnconfirmed("Настройки автотаргетинга подтверждены не полностью.")
                service["settings"] = settings
            if not network:
                auto_bid = row.get("AutotargetingSearchBidIsAuto")
                bid = _minor_units(row.get("Bid"))
                if auto_bid in ("YES", "NO") and bid:
                    service.update(search_bid_auto=auto_bid, search_bid_minor=bid)
                if not preparing and (row["State"] != "ON" or settings is None
                        or not any(value == "YES" for value in settings["Categories"].values())
                        or auto_bid != "NO" or not 0 < bid <= cap):
                    raise CampaignBlocked("Для Поиска проверьте категории и отдельную ручную ставку автотаргетинга в Директе.")
            proof["autotargeting"] = service
        elif not network and not preparing:
            raise CampaignBlocked("Поиск требует автотаргетинга. API не вернул его условие; модерация заблокирована.")
        return phrase, proof

    def moderation_candidate(
        self, campaign_id: int, *, approved_video: Callable[[int, int], int | None],
    ) -> dict[str, Any]:
        before = self.read(campaign_id)
        cap = self._budget_minor(before)
        self._check_budget(before, cap, cap, expected_state="OFF")
        if before.get("Status") != "DRAFT":
            raise CampaignBlocked("Первая отправка возможна только из выключенного черновика.")
        ad_id = bounded_int(self._single_ad(campaign_id, None)["Id"])
        snapshot = self.moderation_snapshot(campaign_id, ad_id, cap, campaign=before,
                                            approved_video_creative_id=approved_video(campaign_id, ad_id))
        name = before.get("Name")
        return {"account": self.account, "campaign_id": campaign_id, "ad_id": ad_id, "weekly_budget_minor": cap,
                "campaign_name": " ".join(name.split())[:120] if isinstance(name, str) else "", "snapshot": snapshot}

    def moderation_snapshot(
        self, campaign_id: int, ad_id: int | None, cap: int, *, campaign: dict[str, Any] | None = None,
        approved_video_creative_id: int | None = None, observe_submitted: bool = False, resuming: bool = False,
        observe_only: bool = False, preparation_readback: bool = False, audit_live: bool = False,
    ) -> dict[str, Any]:
        before = self.read(campaign_id) if campaign is None else campaign
        if audit_live:
            # Read-only observation of the current accepted material. Never use
            # this relaxed state admission for the launch/resume write gates.
            if (resuming or observe_submitted or preparation_readback or observe_only
                    or before.get("Type") != "UNIFIED_CAMPAIGN" or before.get("Currency") != "RUB"
                    or before.get("State") not in ("ON", "OFF", "SUSPENDED")
                    or not 0 < cap <= 10**12 or self._budget_minor(before) != cap):
                raise CampaignBlocked("Текущая конфигурация кампании не поддерживается для сверки.")
        else:
            if type(ad_id) is not int or ad_id <= 0:
                raise CampaignBlocked("Не подтверждён номер согласуемого объявления.")
            self._check_budget(before, cap, cap, expected_state="SUSPENDED" if resuming else "OFF")
        binding = self._require_placement(before, observe_only=observe_submitted or observe_only or audit_live)
        if resuming:
            self._require_resumable(before)
        allowed_status = ("ACCEPTED",) if resuming or audit_live else ("MODERATION", "ACCEPTED", "REJECTED") if observe_submitted else ("DRAFT",)
        if before.get("Status") not in allowed_status:
            if audit_live:
                raise CampaignBlocked("Кампания ещё не подтверждена как принятая модерацией.")
            raise CampaignBlocked("Кампания ещё не прошла отправку на модерацию." if observe_submitted
                                  else "Первая отправка возможна только из выключенного черновика.")
        ad = self._single_ad(campaign_id, ad_id, with_copy=True)
        if (ad.get("Type") != "RESPONSIVE_AD"
                or ad.get("State") not in (("ON", "OFF", "SUSPENDED") if audit_live else ("OFF",))
                or ad.get("Status") not in allowed_status
                or (observe_submitted and ad["Status"] != before["Status"])):
            if audit_live:
                raise CampaignBlocked("Единственное принятое комбинаторное объявление не подтверждено.")
            raise CampaignBlocked("Не подтверждено одинаковое состояние кампании и единственного объявления."
                                  if observe_submitted else "На согласование принимается только комбинаторный черновик.")
        group_id = bounded_int(ad.get("AdGroupId"))
        group = self._one_provider_row(self._call("get", {
            "SelectionCriteria": {"CampaignIds": [campaign_id]},
            "FieldNames": ["Id", "CampaignId", "RegionIds", "Type"],
            "UnifiedAdGroupFieldNames": ["OfferRetargeting"], "Page": {"Limit": 2},
        }, endpoint=_GROUPS_ENDPOINT), "AdGroups")
        regions = group.get("RegionIds")
        if (group.get("Id") != group_id or group.get("CampaignId") != campaign_id
                or group.get("Type") != "UNIFIED_AD_GROUP"
                or group.get("UnifiedAdGroup") != {"OfferRetargeting": "NO"}
                or not isinstance(regions, list) or len(regions) != 1):
            raise CampaignBlocked("Нужна одна согласуемая группа с одним регионом без ретаргетинга.")
        keyword_statuses = ("ACCEPTED",) if resuming or audit_live else ("DRAFT", "ACCEPTED", "REJECTED") if observe_submitted else ("DRAFT",)
        phrase, targeting = self._targeting_snapshot(campaign_id, group_id, network=bool(binding), cap=cap,
                                                       keyword_statuses=keyword_statuses, preparing=preparation_readback)
        # Automatic network placement uses the immutable campaign-level CPC ceiling;
        # a provider keyword bid, if present, is not that strategy's governing limit.
        bid = binding["bid_ceiling_minor"] * _DIRECT_MINOR_RATIO if binding else phrase.get("Bid")
        if (type(bid) is not int
                or bid <= 0 or bid % _DIRECT_MINOR_RATIO or bid // _DIRECT_MINOR_RATIO > cap):
            raise CampaignBlocked("Не подтверждена единственная ключевая фраза и её ставка.")
        creative = ad.get("ResponsiveAd")
        if not isinstance(creative, dict) or "AdImages" not in creative:
            raise CampaignBlocked("Страница или изображения объявления не подтверждены.")
        self._require_campaign_landing(campaign_id, creative.get("Href"))
        actual_videos = self._video_extensions(creative)
        if audit_live:
            if len(actual_videos) > 1:
                raise CampaignBlocked("В объявлении несколько видеодополнений. Нужна ручная сверка.")
            approved_video_creative_id = actual_videos[0] if actual_videos else None
        expected_videos = [] if approved_video_creative_id is None else [approved_video_creative_id]
        if actual_videos != expected_videos:
            raise CampaignBlocked("Видео не совпадает с подтверждённым прикреплением. Нужна сверка.")
        if not observe_submitted and not audit_live and not binding:
            require_direct_moderation_placement(approved_video_creative_id)
        if resuming and approved_video_creative_id is not None and creative["VideoExtensions"]["Items"][0].get("Status") != "ACCEPTED":
            raise CampaignBlocked("Видеодополнение ещё не принято модерацией.")
        copy = self._campaign_ad_copy(creative)
        title, text = copy["ad_title"], copy["ad_text"]
        snapshot = validate_ad_draft(region_id=regions[0], bid_minor=bid // _DIRECT_MINOR_RATIO,
                                     keyword=phrase.get("Keyword"), title=title, text=text)
        if snapshot["ad_title"] != title or snapshot["ad_text"] != text or snapshot["keyword"] != phrase["Keyword"]:
            raise CampaignBlocked("Текст объявления или ключевая фраза не в согласуемом формате.")
        return {**snapshot, **binding, "group_id": group_id, "keyword_id": bounded_int(phrase.get("Id")),
                "landing_url": creative["Href"], "image_hash": copy["image_hash"], "targeting": targeting,
                **({"moderation": ad["Status"]} if observe_submitted else {}),
                **({"video_creative_id": approved_video_creative_id} if approved_video_creative_id is not None else {}),
                **({"ad_id": bounded_int(ad["Id"]), "ad_state": ad["State"], "campaign_state": before["State"],
                    "weekly_budget_minor": cap,
                    "video_status": creative["VideoExtensions"]["Items"][0].get("Status") if actual_videos else None}
                   if audit_live else {})}

    def observed_configuration(self, campaign_id: int) -> dict[str, Any]:
        """Current supported accepted campaign material, not proof of actual impressions."""
        campaign = self.read(campaign_id)
        return self.moderation_snapshot(campaign_id, None, self._budget_minor(campaign), campaign=campaign,
                                        audit_live=True)

    def _campaign_ad_copy(self, creative: dict[str, Any]) -> dict[str, str]:
        if "AdImages" not in creative:
            raise CampaignBlocked("Изображение объявления не подтверждено.")
        images = creative["AdImages"]
        image_hash = ""
        if images is not None:
            rows = images.get("Items") if isinstance(images, dict) else None
            if not isinstance(rows, list) or len(rows) > 1 or any(not isinstance(row, dict) for row in rows):
                raise CampaignBlocked("Нужен черновик не более чем с одним изображением.")
            if rows:
                image_hash = rows[0].get("ImageHash")
                if not isinstance(image_hash, str) or not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", image_hash):
                    raise CampaignBlocked("Идентификатор изображения не подтверждён.")
        return {"ad_title": self._single_copy(creative.get("Titles"), "Title"),
                "ad_text": self._single_copy(creative.get("Texts"), "Text"), "image_hash": image_hash or "none"}

    def resumable_advertised_copy(self, campaign_id: int, ad_id: int) -> dict[str, str]:
        self.require_target(campaign_id)
        ad = self._single_ad(campaign_id, ad_id, with_copy=True)
        creative = ad.get("ResponsiveAd")
        if (ad.get("Type") != "RESPONSIVE_AD" or ad.get("Status") != "ACCEPTED"
                or not isinstance(creative, dict)):
            raise CampaignBlocked("Согласованное объявление не подтверждено перед возобновлением.")
        landing = self._require_campaign_landing(campaign_id, creative.get("Href"))
        return {**self._campaign_ad_copy(creative), "landing_url": landing}

    def reconcile_moderation(self, campaign_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        ad_id, cap = bounded_int(payload.get("ad_id")), bounded_int(payload.get("weekly_budget_minor"))
        video_id = payload.get("video_creative_id")
        try:
            observed = self.moderation_snapshot(
                campaign_id, ad_id, cap, observe_submitted=True,
                approved_video_creative_id=bounded_int(video_id) if video_id is not None else None,
            )
        except CampaignBlocked as exc:
            raise CampaignUnconfirmed("Не удалось подтвердить состояние согласованного объявления.") from exc
        status = observed.pop("moderation")
        if any(payload.get(key) != value for key, value in observed.items()):
            raise CampaignUnconfirmed("Объявление в Директе не совпадает с согласованным.")
        return {"campaign_id": campaign_id, "ad_id": ad_id, "moderation": status, "observed_only": True}

    def observe_moderated_material(self, campaign_id: int, approved: dict[str, Any]) -> dict[str, Any]:
        """Follow a submitted exact ad through moderation, including after activation.

        This is a read path, not admission to any write operation. A later
        authorized weekly limit can differ, but text, targeting, placement and
        creative identity must remain identical to the approved material.
        """
        ad_id = bounded_int(approved.get("ad_id"))
        campaign = self.read(campaign_id)
        status = campaign.get("Status")
        cap = self._budget_minor(campaign)
        if status == "ACCEPTED":
            snapshot = self.moderation_snapshot(campaign_id, ad_id, cap, campaign=campaign, audit_live=True)
            ad_state = snapshot["ad_state"]
        elif status in ("MODERATION", "REJECTED"):
            video_id = approved.get("video_creative_id")
            snapshot = self.moderation_snapshot(campaign_id, ad_id, cap, campaign=campaign, observe_submitted=True,
                                                approved_video_creative_id=bounded_int(video_id) if video_id else None)
            ad_state = "OFF"
            snapshot.update(ad_id=ad_id, weekly_budget_minor=cap)
        else:
            raise CampaignUnconfirmed("Текущий статус модерации согласованного объявления не подтверждён.")
        if any(type(approved.get(key)) is not type(snapshot.get(key)) or approved.get(key) != snapshot.get(key)
               for key in MODERATION_MATERIAL_FIELDS if key != "weekly_budget_minor"):
            raise CampaignUnconfirmed("Согласованный материал или условия показа изменились. Статус этой версии не подтверждён.")
        return {"campaign_id": campaign_id, "ad_id": ad_id, "moderation": status,
                "campaign_state": campaign["State"], "ad_state": ad_state, "weekly_budget_minor": cap,
                "weekly_budget_changed": cap != approved.get("weekly_budget_minor"),
                **({"video_moderation_confirmed": snapshot.get("video_status") == "ACCEPTED"}
                   if status == "ACCEPTED" and approved.get("video_creative_id") else {})}

    @staticmethod
    def _single_copy(rows: Any, key: str) -> str:
        if (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
                and isinstance(rows[0].get(key), str)):
            return rows[0][key]
        raise CampaignBlocked("Нужен один заголовок и один текст объявления.")

    def _submit_for_moderation(
        self, before: dict[str, Any], campaign_id: int, payload: dict[str, Any],
        authorize: Callable[[], None],
    ) -> dict[str, Any]:
        cap = bounded_int(payload.get("weekly_budget_minor"))
        ad_id = bounded_int(payload.get("ad_id"))
        try:
            approved_video = payload.get("video_creative_id")
            snapshot = self.moderation_snapshot(campaign_id, ad_id, cap, campaign=before,
                                               approved_video_creative_id=bounded_int(approved_video) if approved_video else None)
        except CampaignUnconfirmed as exc:
            raise CampaignBlocked("Не удалось сверить согласованный черновик. Отправки не было.") from exc
        if any(payload.get(key) != value for key, value in snapshot.items()):
            raise CampaignBlocked("Черновик или настройки изменились. Нужно новое согласование.")
        authorize()
        reply = self._call("moderate", {"SelectionCriteria": {"Ids": [ad_id]}}, endpoint=_ADS_ENDPOINT)
        rows = reply.get("ModerateResults")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise CampaignUnconfirmed("Нет подтверждения приёма на модерацию.")
        if rows[0].get("Errors"):
            raise CampaignBlocked("Директ отклонил отправку на модерацию.")
        if type(rows[0].get("Id")) is not int or rows[0]["Id"] != ad_id:
            raise CampaignUnconfirmed("Директ не подтвердил нужное объявление.")
        try:
            status = self._single_ad(campaign_id, ad_id).get("Status")
        except CampaignBlocked as exc:
            raise CampaignUnconfirmed("Не удалось повторно найти отправленное объявление.") from exc
        if status not in {"MODERATION", "ACCEPTED", "REJECTED"}:
            raise CampaignUnconfirmed("Директ пока не подтвердил статус модерации.")
        return {"campaign_id": campaign_id, "ad_id": ad_id, "moderation": status, "changed": True}

    def _apply_precise_search_profile(
        self, campaign_id: int, group_id: int, keyword_id: int, payload: dict[str, Any],
        targeting: dict[str, Any], *, authorize: Callable[[], None], check_campaign: Callable[[], None],
    ) -> dict[str, Any]:
        """Configure only the exact new disabled draft, with proof after each write."""
        if not targeting_profile_payload(payload.get("targeting_profile")):
            return targeting
        if placement_payload(payload):
            raise CampaignBlocked("Настройка категорий допустима только на Поиске.")
        auto = targeting["autotargeting"]
        if auto["state"] != "ON" or "id" not in auto:
            raise CampaignBlocked("Не подтверждено отдельное активное условие автотаргетинга.")
        auto_id = bounded_int(auto["id"])
        cap, bid_minor = bounded_int(payload.get("weekly_budget_minor")), bounded_int(payload.get("bid_minor"))
        desired = precise_search_settings()

        def readback() -> dict[str, Any]:
            phrase, proof = self._targeting_snapshot(campaign_id, group_id, network=False, cap=cap,
                                                    keyword_statuses=("DRAFT",), preparing=True)
            if (phrase["Id"] != keyword_id or phrase["Keyword"] != payload["keyword"]
                    or phrase.get("Bid") != bid_minor * _DIRECT_MINOR_RATIO
                    or proof["autotargeting"].get("id") != auto_id
                    or proof["autotargeting"].get("state") != "ON"):
                raise CampaignUnconfirmed("Условия показа изменились во время настройки.")
            return proof

        if auto.get("settings") != desired:
            check_campaign()
            authorize()
            result = self._one_provider_row(self._call("update", {"Keywords": [{
                "Id": auto_id, "AutotargetingSettings": desired,
            }]}, endpoint=_KEYWORDS_ENDPOINT), "UpdateResults")
            if result.get("Errors") or result.get("Id") != auto_id:
                raise CampaignUnconfirmed("Директ не подтвердил изменение категорий автотаргетинга.")
            targeting = readback()
            if targeting["autotargeting"].get("settings") != desired:
                raise CampaignUnconfirmed("Выбранные категории не подтверждены повторным чтением.")
        auto = targeting["autotargeting"]
        if auto.get("search_bid_auto") != "NO" or auto.get("search_bid_minor") != bid_minor:
            check_campaign()
            authorize()
            result = self._one_provider_row(self._call("set", {"KeywordBids": [{
                "KeywordId": auto_id, "SearchBid": bid_minor * _DIRECT_MINOR_RATIO,
                "AutotargetingSearchBidIsAuto": "NO",
            }]}, endpoint=_KEYWORD_BIDS_ENDPOINT), "SetResults")
            if result.get("Errors") or result.get("KeywordId") != auto_id:
                raise CampaignUnconfirmed("Директ не подтвердил ручную ставку автотаргетинга.")
            targeting = readback()
        require_prepared_targeting_profile(payload, targeting)
        check_campaign()
        return targeting

    def prepare_ad_draft(
        self, campaign_id: int, request_id: int, payload: dict[str, Any], *, authorize: Callable[[], None],
    ) -> dict[str, Any]:
        prepared = validate_ad_draft(region_id=payload.get("region_id"), bid_minor=payload.get("bid_minor"),
                                     keyword=payload.get("keyword"), title=payload.get("ad_title"),
                                     text=payload.get("ad_text"))
        cap = bounded_int(payload.get("weekly_budget_minor"))
        landing = self.preparation_landing(campaign_id)
        if landing != payload.get("landing_url") or prepared["bid_minor"] > cap:
            raise CampaignBlocked("Страница или согласованный лимит изменились.")
        group_name = f"Metro · заявка #{request_id}"
        region, keyword = prepared["region_id"], prepared["keyword"]
        bid = prepared["bid_minor"] * _DIRECT_MINOR_RATIO
        group_query = self._preparation_group_query(campaign_id)
        binding = placement_payload(payload)
        if targeting_profile_payload(payload.get("targeting_profile")) and binding:
            raise CampaignBlocked("Настройка точного профиля допустима только на Поиске.")

        def check_campaign() -> None:
            record = self.read(campaign_id)
            if self._preparation_budget(record) != cap or self._require_placement(record, payload) != binding:
                raise CampaignBlocked("Кампания, бюджет или статус изменились. Нужно новое согласование.")
            if binding and prepared["bid_minor"] != binding["bid_ceiling_minor"]:
                raise CampaignBlocked("Максимум за клик изменился. Нужно новое согласование.")

        def group_is_exact(row: dict[str, Any], group_id: int) -> bool:
            return (row.get("Id") == group_id and row.get("CampaignId") == campaign_id
                    and row.get("Name") == group_name and row.get("RegionIds") == [region]
                    and row.get("Type") == "UNIFIED_AD_GROUP"
                    and row.get("UnifiedAdGroup") == {"OfferRetargeting": "NO"})

        check_campaign()
        self._require_empty_ad_groups(group_query)
        authorize()
        group_id = self._added_id(self._call("add", {"AdGroups": [{
            "Name": group_name, "CampaignId": campaign_id, "RegionIds": [region],
            "UnifiedAdGroup": {"OfferRetargeting": "NO"},
        }]}, endpoint=_GROUPS_ENDPOINT))
        pending_ad: dict[str, int] = {}
        try:
            group = self._one_provider_row(self._call("get", group_query, endpoint=_GROUPS_ENDPOINT), "AdGroups")
            if not group_is_exact(group, group_id):
                raise CampaignUnconfirmed("Новая группа не подтверждена.")
            check_campaign()
            authorize()
            keyword_id = self._added_id(self._call("add", {"Keywords": [{
                "AdGroupId": group_id, "Keyword": keyword, **({"Bid": bid} if not binding else {}),
            }]}, endpoint=_KEYWORDS_ENDPOINT))
            row, targeting = self._targeting_snapshot(campaign_id, group_id, network=bool(binding), cap=cap,
                                                      keyword_statuses=("DRAFT",), preparing=True)
            if any(row.get(k) != v for k, v in {"Id": keyword_id, "CampaignId": campaign_id,
                                               "AdGroupId": group_id, "Keyword": keyword,
                                               **({"Bid": bid} if not binding else {}), "Status": "DRAFT"}.items()):
                raise CampaignUnconfirmed("Ключевая фраза не подтверждена.")
            pending_ad.update(prepared_group_id=group_id, prepared_keyword_id=keyword_id)
            targeting = self._apply_precise_search_profile(campaign_id, group_id, keyword_id, payload, targeting,
                                                            authorize=authorize, check_campaign=check_campaign)
            check_campaign()
            authorize()
            ad_id = self._added_id(self._call("add", {"Ads": [{
                "AdGroupId": group_id, "ResponsiveAd": {
                    "Titles": [prepared["ad_title"]], "Texts": [prepared["ad_text"]], "Href": landing,
                },
            }]}, endpoint=_ADS_ENDPOINT))
            pending_ad["prepared_ad_id"] = ad_id
            ad = self._single_ad(campaign_id, ad_id, with_copy=True)
            creative = ad.get("ResponsiveAd")
            if (ad.get("AdGroupId") != group_id or ad.get("Type") != "RESPONSIVE_AD"
                    or ad.get("State") != "OFF" or ad.get("Status") != "DRAFT"
                    or not isinstance(creative, dict) or creative.get("Href") != landing
                    or not self._matches_copy(creative.get("Titles"), "Title", prepared["ad_title"])
                    or not self._matches_copy(creative.get("Texts"), "Text", prepared["ad_text"])):
                raise CampaignUnconfirmed("Директ не подтвердил нужный выключенный черновик объявления.")
            check_campaign()
        except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
            message = f"Группа #{group_id} создана, но черновик подготовлен не полностью или не подтверждён. Повтора не будет."
            if pending_ad:
                raise CampaignReadbackUnconfirmed(message, **pending_ad) from exc
            raise CampaignUnconfirmed(message) from exc
        return {"campaign_id": campaign_id, "group_id": group_id, "ad_id": ad_id,
                "ad_draft_ready": True, "changed": True, "targeting": targeting}

    def reconcile_prepared_ad(
        self, campaign_id: int, payload: dict[str, Any], *,
        group_id: int, keyword_id: int, ad_id: int | None,
    ) -> dict[str, Any]:
        cap = bounded_int(payload.get("weekly_budget_minor"))
        campaign = self.read(campaign_id)
        if self._preparation_budget(campaign, observe_only=True) != cap or self._require_placement(campaign, payload, observe_only=True) != placement_payload(payload):
            raise CampaignBlocked("Кампания, бюджет или страница изменились после подготовки.")
        self._require_campaign_landing(campaign_id, payload.get("landing_url"))
        # The group and keyword were already verified before Ads.add. Only
        # observe the single ad in that exact approved draft; never re-add it.
        if ad_id is None:
            ad_id = bounded_int(self._single_ad(campaign_id, None)["Id"])
        observed = self.moderation_snapshot(campaign_id, ad_id, cap, campaign=campaign, observe_only=True,
                                             preparation_readback=True)
        targeting = observed.pop("targeting")
        require_prepared_targeting_profile(payload, targeting)
        expected = {key: payload.get(key) for key in ("region_id", "bid_minor", "keyword", "ad_title", "ad_text", "landing_url")}
        expected.update(group_id=group_id, keyword_id=keyword_id, image_hash="none", **placement_payload(payload))
        if observed != expected or self._preparation_budget(self.read(campaign_id), observe_only=True) != cap:
            raise CampaignUnconfirmed("Выключенный черновик не совпадает с согласованной заявкой. Повтора не будет.")
        return {"campaign_id": campaign_id, "group_id": group_id, "ad_id": ad_id,
                "ad_draft_ready": True, "observed_only": True, "targeting": targeting}

    @staticmethod
    def _matches_copy(rows: Any, key: str, expected: str) -> bool:
        return isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get(key) == expected

    @staticmethod
    def _one_provider_row(result: dict[str, Any], key: str) -> dict[str, Any]:
        rows = result.get(key)
        if (result.get("LimitedBy") is not None or not isinstance(rows, list)
                or len(rows) != 1 or not isinstance(rows[0], dict)):
            raise CampaignUnconfirmed("Директ не подтвердил единственный ожидаемый объект.")
        return rows[0]

    @classmethod
    def _added_id(cls, result: dict[str, Any]) -> int:
        row = cls._one_provider_row(result, "AddResults")
        if row.get("Errors"):
            raise CampaignBlocked("Директ отклонил создание объекта.")
        value = row.get("Id")
        if type(value) is not int or value <= 0:
            raise CampaignUnconfirmed("Директ не подтвердил номер созданного объекта.")
        return value

    def read_video_status(self, video_id: str) -> str:
        video_id = normalized_video_id(video_id)
        row = self._one_provider_row(self._call("get", {
            "SelectionCriteria": {"Ids": [video_id]}, "FieldNames": ["Id", "Status"], "Page": {"Limit": 1},
        }, endpoint=_VIDEOS_ENDPOINT), "AdVideos")
        status = row.get("Status")
        if row.get("Id") != video_id or status not in {"READY", "ERROR", "CONVERTING", "NEW"}:
            raise CampaignBlocked("Директ не подтвердил готовность этого видео в кабинете.")
        return str(status)

    def require_ready_video(self, video_id: str) -> None:
        if self.read_video_status(video_id) != "READY":
            raise CampaignBlocked("Директ не подтвердил готовность этого видео в кабинете.")

    def upload_draft_video(
        self, campaign_id: int, ad_id: int, video: bytes, *, authorize: Callable[[], None],
        record_upload: Callable[[dict[str, Any]], None], placement: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Upload only. A later, separate approved attachment may use its ID."""
        from services.metrotherapy_visual_creatives import DIRECT_VIDEO_MAX_BYTES

        if not video or len(video) > DIRECT_VIDEO_MAX_BYTES:
            raise CampaignBlocked("Видео превышает допустимый размер.")
        campaign, _ = self._read_video_draft(campaign_id, ad_id, [])
        if placement or self._strategy(campaign)[1]:
            self._require_placement(campaign, placement or {})
        identity = sha256(video).hexdigest()
        authorize()
        # Official AdVideos.add accepts exactly one base64 binary with Name.
        result = self._one_provider_row(self._call("add", {"AdVideos": [{
            "VideoData": base64.b64encode(video).decode("ascii"),
            "Name": f"metro-{identity[:24]}.mp4",
        }]}, endpoint=_VIDEOS_ENDPOINT), "AddResults")
        if result.get("Errors") and not result.get("Id"):
            raise CampaignBlocked("Директ отклонил загрузку видео.")
        try:
            video_id = normalized_video_id(result.get("Id"))
        except CampaignBlocked as exc:
            raise CampaignUnconfirmed("Директ не подтвердил ID загруженного видео. Повтора не будет.") from exc
        if result.get("Errors"):
            raise CampaignUnconfirmed("Директ вернул противоречивый результат загрузки. Повтора не будет.")
        observation = {"campaign_id": campaign_id, "ad_id": ad_id, "video_id": video_id,
                       "creative_sha256": identity, "video_upload": True}
        # Record the actual returned ID before another network operation.
        # If interrupted, the same claim can only be read back, never repeated.
        try:
            record_upload(observation)
            return self.reconcile_uploaded_video(campaign_id, ad_id, video_id, identity)
        except CampaignReadbackUnconfirmed:
            raise
        except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
            raise CampaignReadbackUnconfirmed(
                "Видео поставлено в очередь Директа; проверьте его состояние. Повторной загрузки не будет.",
                **observation,
            ) from exc

    def reconcile_uploaded_video(self, campaign_id: int, ad_id: int, video_id: str, identity: str) -> dict[str, Any]:
        self.require_target(campaign_id)
        status = self.read_video_status(video_id)
        observation = {"campaign_id": campaign_id, "ad_id": ad_id, "video_id": video_id,
                       "creative_sha256": identity, "video_upload_status": status, "video_upload": True}
        if status in {"NEW", "CONVERTING"}:
            raise CampaignReadbackUnconfirmed("Видео ещё обрабатывается Директом. Повторной загрузки не будет.",
                                              **observation)
        return {**observation, "video_uploaded": status == "READY", "observed_only": True}

    @staticmethod
    def _video_extensions(creative: Any) -> list[int]:
        if not isinstance(creative, dict) or "VideoExtensions" not in creative:
            raise CampaignBlocked("Список видео в объявлении не подтверждён.")
        raw = creative["VideoExtensions"]
        items = [] if raw is None else raw.get("Items") if isinstance(raw, dict) else None
        if not isinstance(items, list) or not all(
            isinstance(item, dict) and type(item.get("CreativeId")) is int and item["CreativeId"] > 0
            for item in items
        ):
            raise CampaignBlocked("Список видео в объявлении не подтверждён.")
        return [item["CreativeId"] for item in items]

    def _read_video_draft(
        self, campaign_id: int, ad_id: int | None, expected: list[int],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        campaign = self.read(campaign_id)
        if campaign.get("State") != "OFF" or campaign.get("Status") != "DRAFT":
            raise CampaignBlocked("Видео можно прикрепить только в выключенном черновике.")
        ad = self._single_ad(campaign_id, ad_id)
        if ad.get("Type") != "RESPONSIVE_AD" or ad.get("State") != "OFF" or ad.get("Status") != "DRAFT":
            raise CampaignBlocked("Объявление должно быть комбинаторным черновиком.")
        if self._video_extensions(ad.get("ResponsiveAd")) != expected:
            raise CampaignBlocked("Видео в объявлении не соответствует ожидаемому состоянию.")
        return campaign, ad

    def video_attachment_candidate(self, campaign_id: int) -> dict[str, Any]:
        campaign, ad = self._read_video_draft(campaign_id, None, [])
        name = campaign.get("Name")
        binding = self._require_placement(campaign) if self._strategy(campaign)[1] else {}
        return {"account": self.account, "campaign_id": campaign_id, "ad_id": bounded_int(ad["Id"]),
                "campaign_name": " ".join(name.split())[:120] if isinstance(name, str) else "", **binding}

    def attach_draft_video(
        self, campaign_id: int, ad_id: int, video_id: str, *, authorize: Callable[[], None], placement: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        video_id = normalized_video_id(video_id)

        def check_video_draft(expected: list[int]) -> None:
            campaign, _ = self._read_video_draft(campaign_id, ad_id, expected)
            if placement or self._strategy(campaign)[1]:
                self._require_placement(campaign, placement or {})

        check_video_draft([])
        self.require_ready_video(video_id)
        authorize()
        creative_id = self._added_id(self._call("add", {"Creatives": [
            {"VideoExtensionCreative": {"VideoId": video_id}},
        ]}, endpoint=_CREATIVES_ENDPOINT))
        try:
            check_video_draft([])
            authorize()
            result = self._call("update", {"Ads": [{
                "Id": ad_id, "ResponsiveAd": {"VideoExtensionIds": {"Items": [creative_id]}},
            }]}, endpoint=_ADS_ENDPOINT)
            attached = self._one_provider_row(result, "UpdateResults")
            if attached.get("Errors") or type(attached.get("Id")) is not int or attached["Id"] != ad_id:
                raise CampaignUnconfirmed("Директ не подтвердил прикрепление.")
            check_video_draft([creative_id])
        except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
            raise CampaignReadbackUnconfirmed(
                f"Видеорасширение #{creative_id} создано, но прикрепление не подтверждено. Повтора не будет.",
                ad_id=ad_id, video_id=video_id, video_creative_id=creative_id,
            ) from exc
        return {"campaign_id": campaign_id, "ad_id": ad_id, "video_id": video_id, "video_creative_id": creative_id,
                "video_attached": True, "changed": True}

    def reconcile_draft_video(
        self, campaign_id: int, ad_id: int, video_id: str, creative_id: int,
    ) -> dict[str, Any]:
        self._read_video_draft(campaign_id, ad_id, [creative_id])
        return {"campaign_id": campaign_id, "ad_id": ad_id, "video_id": video_id,
                "video_creative_id": creative_id, "video_attached": True, "observed_only": True}

    def _read_image_draft(
        self, campaign_id: int, ad_id: int | None, expected: list[str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        campaign = self.read(campaign_id)
        if campaign.get("State") != "OFF" or campaign.get("Status") != "DRAFT":
            raise CampaignBlocked("Изображение можно добавить только в выключенный черновик.")
        ad = self._single_ad(campaign_id, ad_id)
        creative = ad.get("ResponsiveAd")
        if (ad.get("Type") != "RESPONSIVE_AD" or ad.get("Status") != "DRAFT"
                or ad.get("State") != "OFF" or not isinstance(creative, dict) or "AdImages" not in creative):
            raise CampaignBlocked("Объявление должно быть комбинаторным черновиком.")
        images = creative["AdImages"]
        items = [] if images is None else images.get("Items") if isinstance(images, dict) else None
        if (not isinstance(items, list) or not all(isinstance(item, dict) for item in items)
                or [item.get("ImageHash") for item in items] != expected):
            raise CampaignBlocked("Изображения в объявлении не соответствуют ожидаемым.")

        return campaign, ad

    def image_attachment_candidate(self, campaign_id: int) -> dict[str, Any]:
        campaign, ad = self._read_image_draft(campaign_id, None, [])
        name = campaign.get("Name")
        return {"account": self.account, "campaign_id": campaign_id, "ad_id": bounded_int(ad["Id"]),
                "campaign_name": " ".join(name.split())[:120] if isinstance(name, str) else ""}

    def reconcile_draft_image(self, campaign_id: int, ad_id: int, image_hash: str) -> dict[str, Any]:
        try:
            self._read_image_draft(campaign_id, ad_id, [image_hash])
        except CampaignBlocked as exc:
            raise CampaignUnconfirmed("Изображение не подтверждено в том же черновике.") from exc
        return {"campaign_id": campaign_id, "ad_id": ad_id, "image_hash": image_hash,
                "image_attached": True, "observed_only": True}

    def attach_draft_image(
        self, campaign_id: int, ad_id: int, image: bytes, *, authorize: Callable[[], None],
    ) -> dict[str, Any]:
        self._read_image_draft(campaign_id, ad_id, [])
        authorize()
        reply = self._call("add", {"AdImages": [{
            "Name": f"Metro campaign {campaign_id}, ad {ad_id}",
            "ImageData": base64.b64encode(image).decode("ascii"),
        }]}, endpoint=_IMAGES_ENDPOINT)
        rows = reply.get("AddResults")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise CampaignUnconfirmed("Загрузка изображения не подтверждена.")
        if rows[0].get("Errors"):
            raise CampaignBlocked("Директ отклонил загрузку изображения.")
        image_hash = rows[0].get("AdImageHash")
        if not isinstance(image_hash, str) or not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", image_hash):
            raise CampaignUnconfirmed("Директ не подтвердил идентификатор изображения.")

        # The first external write already happened: no second attempt if anything
        # after it fails, even when the ad update was explicitly rejected.
        try:
            self._read_image_draft(campaign_id, ad_id, [])
            authorize()
            result = self._call("update", {"Ads": [{
                "Id": ad_id, "ResponsiveAd": {"AdImageHashes": {"Items": [image_hash]}},
            }]}, endpoint=_ADS_ENDPOINT)
            attached = result.get("UpdateResults")
            if (not isinstance(attached, list) or len(attached) != 1 or not isinstance(attached[0], dict)
                    or attached[0].get("Errors") or type(attached[0].get("Id")) is not int
                    or attached[0]["Id"] != ad_id):
                raise CampaignUnconfirmed("Прикрепление к черновику не подтверждено.")
            self._read_image_draft(campaign_id, ad_id, [image_hash])
        except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
            raise CampaignReadbackUnconfirmed(
                "Изображение загружено, но прикрепление не подтверждено. Повтора не будет.",
                ad_id=ad_id, image_hash=image_hash, creative_sha256=sha256(image).hexdigest(),
            ) from exc
        return {"campaign_id": campaign_id, "ad_id": ad_id, "image_hash": image_hash,
                "image_attached": True, "changed": True}

    def _single_ad(self, campaign_id: int, ad_id: int | None, *, with_copy: bool = False) -> dict[str, Any]:
        result = self._call("get", {
            "SelectionCriteria": {"CampaignIds": [campaign_id]},
            "FieldNames": ["Id", "CampaignId", "AdGroupId", "Type", "State", "Status"],
            "ResponsiveAdFieldNames": ["AdImages", "Titles", "Texts", "Href", "VideoExtensions"] if with_copy else ["AdImages", "VideoExtensions"], "Page": {"Limit": 2},
        }, endpoint=_ADS_ENDPOINT)
        rows = result.get("Ads")
        if (result.get("LimitedBy") is not None or not isinstance(rows, list) or len(rows) != 1
                or not isinstance(rows[0], dict) or type(rows[0].get("Id")) is not int
                or (ad_id is not None and rows[0]["Id"] != ad_id) or type(rows[0].get("CampaignId")) is not int
                or rows[0]["CampaignId"] != campaign_id):
            raise CampaignBlocked("Первая отправка требует ровно одно указанное объявление в кампании.")
        return rows[0]

    @staticmethod
    def _bidding_strategy(minor: int, *, placement: str | None = None, bid_ceiling_minor: int | None = None) -> dict[str, Any]:
        if placement == "network" and type(bid_ceiling_minor) is int and 0 < bid_ceiling_minor <= minor:
            return {"BiddingStrategy": {
                "Search": {"BiddingStrategyType": "SERVING_OFF"},
                "Network": {"BiddingStrategyType": "WB_MAXIMUM_CLICKS", "PlacementTypes": {"Network": "YES", "Maps": "NO"},
                            "WbMaximumClicks": {"WeeklySpendLimit": minor * _DIRECT_MINOR_RATIO,
                                                "BidCeiling": bid_ceiling_minor * _DIRECT_MINOR_RATIO}},
            }}
        if placement is not None or bid_ceiling_minor is not None:
            raise CampaignBlocked("Стратегия не соответствует согласованному размещению.")
        return {"BiddingStrategy": {
            "Search": {"BiddingStrategyType": "HIGHEST_POSITION",
                       "HighestPosition": {"WeeklySpendLimit": minor * _DIRECT_MINOR_RATIO}},
            "Network": {"BiddingStrategyType": "SERVING_OFF"},
        }}

    @staticmethod
    def _strategy(record: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        unified = record.get("UnifiedCampaign")
        if (not isinstance(unified, dict) or unified.get("PackageBiddingStrategy") is not None
                or "WeeklyBudgetRollover" not in unified
                or (unified["WeeklyBudgetRollover"] is not None
                    and (type(unified["WeeklyBudgetRollover"]) is not int or unified["WeeklyBudgetRollover"] != 0))):
            return 0, {}
        strategy = unified.get("BiddingStrategy")
        if not isinstance(strategy, dict):
            return 0, {}
        search, network = strategy.get("Search"), strategy.get("Network")
        if not isinstance(search, dict) or not isinstance(network, dict):
            return 0, {}
        if search.get("BiddingStrategyType") == "HIGHEST_POSITION" and network.get("BiddingStrategyType") == "SERVING_OFF":
            limit = search.get("HighestPosition")
            return _minor_units(limit.get("WeeklySpendLimit") if isinstance(limit, dict) else None), {}
        if search.get("BiddingStrategyType") != "SERVING_OFF" or network.get("BiddingStrategyType") != "WB_MAXIMUM_CLICKS":
            return 0, {}
        if network.get("PlacementTypes") != {"Network": "YES", "Maps": "NO"}:
            return 0, {}
        limits = network.get("WbMaximumClicks")
        if (not isinstance(limits, dict) or limits.get("CustomPeriodBudget") is not None
                or set(limits) - {"WeeklySpendLimit", "BidCeiling", "CustomPeriodBudget"}):
            return 0, {}
        budget, ceiling = _minor_units(limits.get("WeeklySpendLimit")), _minor_units(limits.get("BidCeiling"))
        if not 0 < ceiling <= budget:
            return 0, {}
        return budget, {"placement": "network", "bid_ceiling_minor": ceiling}

    @classmethod
    def _budget_minor(cls, record: dict[str, Any]) -> int:
        return cls._strategy(record)[0]

    @classmethod
    def _placement_binding(cls, record: dict[str, Any]) -> dict[str, Any]:
        budget, binding = cls._strategy(record)
        if not budget:
            raise CampaignBlocked("Не подтверждены стратегия и недельный бюджет кампании.")
        return binding

    @classmethod
    def _require_placement(cls, record: dict[str, Any], payload: dict[str, Any] | None = None,
                           *, observe_only: bool = False) -> dict[str, Any]:
        binding = cls._placement_binding(record)
        if payload is not None and binding != placement_payload(payload):
            raise CampaignBlocked("Место показов или максимум за клик изменились. Нужно новое согласование.")
        if binding and not observe_only and not direct_network_drafts_enabled():
            raise CampaignBlocked("Управление кампаниями РСЯ отключено.")
        return binding

    def _check_budget(
        self, record: dict[str, Any], previous: int, desired: int, *, expected_state: str,
    ) -> None:
        if (
            record.get("Type") != "UNIFIED_CAMPAIGN" or record.get("Currency") != "RUB"
            or record.get("State") != expected_state or self._budget_minor(record) != previous
            or not 0 < desired <= min(self.max_weekly_minor, 10**12)
        ):
            raise CampaignBlocked("Кампания, бюджет или статус изменились. Нужно новое согласование.")


MAX_PLACEMENT_EVIDENCE_URLS = (
    "https://yandex.ru/support/direct/ru/efficiency/messengers-ads",
    "https://yandex.ru/dev/direct/doc/en/campaigns/add-unified-campaign",
    "https://yandex.ru/dev/direct/doc/en/adgroups/get",
)


def max_placement_status() -> dict[str, object]:
    """Public MAX formats are not a documented v501 placement selector.

    Campaigns.add UnifiedCampaign specifies Search and Network (Network/Maps);
    AdGroups.get and Ads.get do not expose a documented MAX-only scope here.
    Consequently no ordinary network strategy can authorize MAX-only delivery.
    """
    return {
        "provider": "yandex_direct",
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
