from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote_plus

from services.commercial_funnel_contract import AD_PROVIDERS, AD_PLACEMENTS, DESTINATION_MESSENGERS
from services.db import db

_ALLOWED_SOURCES = {
    "telegram_ads": "Telegram Ads",
    "yandex_direct": "Яндекс Директ",
    "vk_ads": "VK Реклама",
    "direct_placement": "Прямое размещение",
    "unknown": "Неизвестный источник",
    "organic": "Органический трафик",
    "referral": "Реферальный переход",
    "telegram_post": "Пост в Telegram",
    "vk_post": "Пост во ВКонтакте",
    "max_post": "Пост в MAX",
    "email": "Email",
    "website": "Сайт",
    "partner": "Партнёр/посев",
}
_TELEGRAM_START_MAX_LEN = 64
_SHORT_PAYLOAD_RE = re.compile(r"^ad_([1-9][0-9]{0,17})$")
_DIMENSION_FIELDS = frozenset({"utm_medium", "utm_content", "utm_term", "campaign_id",
                              "ad_group_id", "ad_id", "creative_id", "placement", "ad_placement", "destination_messenger", "experiment_id", "variant_id"})
_DIMENSION_TOKEN = re.compile(r"[A-Za-z0-9_.-]{1,120}")


class AdLinkRegistrationUnavailable(RuntimeError):
    """Expected local schema incompatibility, not an arbitrary runtime fault."""


STUDIO_LINK_SOURCES = {"organic": "unknown", "telegram_post": "telegram", "vk_post": "vk",
                       "max_post": "max", "email": "external", "partner": "external"}
_STUDIO_EXPERIMENT = re.compile(r"mtexp_[a-f0-9]{20}")
_STUDIO_VARIANT = re.compile(r"mtv_[a-f0-9]{20}")
_STUDIO_INVENTORY_LIMIT = 120


def studio_link_request_digest(experiment_id: str, variant_id: str, source: str, destination: str) -> str:
    if (not _STUDIO_EXPERIMENT.fullmatch(experiment_id) or not _STUDIO_VARIANT.fullmatch(variant_id)
            or source not in STUDIO_LINK_SOURCES or destination not in (*DESTINATION_MESSENGERS, "site")):
        raise ValueError("Invalid Studio link identity")
    return hashlib.sha256(f"metro-studio-link:v1:{experiment_id}:{variant_id}:{source}:{destination}".encode()).hexdigest()


@dataclass(frozen=True)
class StudioExperimentScope:
    experiment_id: str
    payloads: tuple[str, ...]

    def patterns(self) -> tuple[str, ...]:
        if (not _STUDIO_EXPERIMENT.fullmatch(self.experiment_id) or len(self.payloads) > _STUDIO_INVENTORY_LIMIT
                or len(set(self.payloads)) != len(self.payloads) or any(not _SHORT_PAYLOAD_RE.fullmatch(p) for p in self.payloads)):
            raise ValueError("Invalid Studio receipt scope")
        # Candidates by exact registered short payload or claimed experiment,
        # not fuzzy creative/campaign labels. Recheck JSON identity in owners.
        return tuple('%' + '"' + item.replace("_", "!_") + '"' + '%' for item in (self.experiment_id, *self.payloads))

    def includes(self, meta: dict[str, Any]) -> bool:
        return meta.get("payload") in self.payloads or meta.get("experiment_id") == self.experiment_id


def read_studio_experiment_inventory(experiment_id: str) -> tuple[StudioExperimentScope, list[dict[str, Any]]]:
    """Read only exact local Studio registrations, not plausible matching labels."""
    if not _STUDIO_EXPERIMENT.fullmatch(experiment_id):
        raise ValueError("Некорректный ID эксперимента.")
    pattern = StudioExperimentScope(experiment_id, ()).patterns()[0]
    with db() as conn:
        rows = conn.execute("SELECT * FROM admin_ad_links WHERE campaign=? OR dimensions_json LIKE ? ESCAPE '!' "
                            "ORDER BY id LIMIT 121", (experiment_id, pattern)).fetchall()
    if len(rows) > _STUDIO_INVENTORY_LIMIT:
        raise ValueError("Слишком много регистраций эксперимента. Данные не полны.")
    output = []
    seen = set()
    for raw in rows:
        row = dict(raw)
        try:
            dims = _decode_registered_dimensions(row.get("dimensions_json"))
        except (ValueError, TypeError):
            if row.get("campaign") == experiment_id:
                raise ValueError("Регистрации эксперимента противоречат друг другу.") from None
            continue
        if dims.get("experiment_id") != experiment_id:
            # Legacy/organic same campaign label is not an experiment.
            continue
        source = row.get("source")
        if not isinstance(source,str):
            raise ValueError("Регистрация эксперимента не подтверждена.")
        variant = dims.get("variant_id", "")
        destination = dims.get("destination_messenger", "site")
        payload = row.get("start_payload")
        expected_dims = {"experiment_id": experiment_id, "variant_id": variant,
                         "ad_placement": STUDIO_LINK_SOURCES.get(source)}
        if destination != "site":
            expected_dims["destination_messenger"] = destination
        try:
            identity = studio_link_request_digest(experiment_id, variant, source, destination)
        except (ValueError, TypeError):
            raise ValueError("Регистрация эксперимента не подтверждена.") from None
        if (dims != expected_dims or row.get("campaign") != experiment_id or row.get("creative") != variant
                or row.get("request_digest") != identity or row.get("ad_spend") or row.get("provider_scope")
                or type(row.get("id")) is not int or row["id"] <= 0 or payload != f"ad_{row['id']}"
                or not _SHORT_PAYLOAD_RE.fullmatch(payload) or identity in seen):
            raise ValueError("Регистрация эксперимента не подтверждена.")
        seen.add(identity)
        output.append({"registered_link_id": str(row["id"]), "payload": payload, "experiment_id": experiment_id,
                       "variant_id": variant, "source": source, "placement": dims["ad_placement"], "destination": destination})
    return StudioExperimentScope(experiment_id, tuple(item["payload"] for item in output)), output


_STUDIO_CATALOG_PAGE_SIZE = 8


def read_studio_experiment_catalog(before: int = 0) -> tuple[list[dict[str, Any]], int | None, int]:
    """Bounded keyset of canonical registrations, newest experiment first.

    The first registration ID is immutable across adding another variant.
    Candidate labels are not evidence: the exact existing inventory owner
    decides which ones are Studio registrations. Skip unverified labels but
    keep the continuation even when the page contains no valid experiments.
    """
    if type(before) is not int or not 0 <= before < 10**18:
        raise ValueError("Некорректная страница экспериментов.")

    def candidates() -> tuple[tuple[str, int], ...]:
        with db() as conn:
            rows = conn.execute(
                "SELECT campaign, MIN(id) AS first_id FROM admin_ad_links "
                "WHERE campaign LIKE ? ESCAPE '!' GROUP BY campaign "
                "HAVING (?=0 OR MIN(id)<?) ORDER BY MIN(id) DESC LIMIT ?",
                ("mtexp!_%", before, before, _STUDIO_CATALOG_PAGE_SIZE + 1),
            ).fetchall()
        return tuple((str(row["campaign"]), int(row["first_id"])) for row in rows)

    selected = candidates()
    verified: list[dict[str, Any]] = []
    skipped = 0
    for experiment_id, first_id in selected[:_STUDIO_CATALOG_PAGE_SIZE]:
        if not _STUDIO_EXPERIMENT.fullmatch(experiment_id) or not 0 < first_id < 10**18:
            skipped += 1
            continue
        try:
            scope, inventory = read_studio_experiment_inventory(experiment_id)
        except ValueError:
            skipped += 1
            continue
        if not inventory:
            skipped += 1
            continue
        # The complete inventory must remain valid at the second exact read.
        if read_studio_experiment_inventory(experiment_id) != (scope, inventory):
            raise ValueError("Регистрации изменились. Откройте свежий список.")
        verified.append({"experiment_id": experiment_id, "links": len(inventory),
                         "variants": len({row["variant_id"] for row in inventory})})
    if selected != candidates():
        raise ValueError("Регистрации изменились. Откройте свежий список.")
    next_before = selected[_STUDIO_CATALOG_PAGE_SIZE-1][1] if len(selected) > _STUDIO_CATALOG_PAGE_SIZE else None
    if next_before is not None and not 0 < next_before < 10**18:
        raise ValueError("Регистрации не подтверждены.")
    return verified, next_before, skipped


def _unique_dimension_pairs(pairs: list[tuple[str,Any]]) -> dict[str,Any]:
    result={}
    for key,value in pairs:
        if key in result:
            raise ValueError("Duplicate registered dimension")
        result[key]=value
    return result


def _decode_registered_dimensions(raw: Any) -> dict[str,str]:
    return _registered_dimensions(json.loads(str(raw or "{}"),object_pairs_hook=_unique_dimension_pairs))


def _registered_dimensions(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError("Invalid registered ad dimensions")
    result: dict[str, str] = {}
    for key, value in raw.items():
        if key not in _DIMENSION_FIELDS or type(value) not in {str, int} or not _DIMENSION_TOKEN.fullmatch(str(value)):
            raise ValueError("Invalid registered ad dimension")
        name = "ad_placement" if key == "placement" else key
        value = str(value)
        if name == "ad_placement" and value not in AD_PLACEMENTS:
            raise ValueError("Invalid registered ad placement")
        if name == "destination_messenger" and value not in DESTINATION_MESSENGERS:
            raise ValueError("Invalid registered destination messenger")
        if name in result and result[name] != value:
            raise ValueError("Conflicting registered placement")
        result[name] = value
    return result


def _dimensions_from_row(item: dict[str, Any]) -> dict[str, str]:
    try:
        dimensions = _decode_registered_dimensions(item.get("dimensions_json"))
    except (ValueError, TypeError):
        # Legacy or corrupted dimensions are not silently advertised as proof.
        dimensions = {}
    source = str(item.get("source") or "")

    # Campaign-scoped Direct links created by the original owner have a
    # stable account hash and a deterministic campaign label. Preserve them.
    direct = re.fullmatch(r"direct_([1-9][0-9]*)_([0-9a-f]{12})", str(item.get("campaign") or ""))
    scope = str(item.get("provider_scope") or "")
    if source == "yandex_direct" and direct and re.fullmatch(r"[0-9a-f]{64}", scope) and direct[2] == scope[:12]:
        dimensions.update(campaign_id=direct[1])
    return {**dimensions,
            "ad_provider": source if source in AD_PROVIDERS else "unknown",
            "ad_placement": dimensions.get("ad_placement", "unknown"),
            "registered_link_id": str(item["id"])}



def ad_link_sources() -> dict[str, str]:
    return dict(_ALLOWED_SOURCES)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _safe_token(value: object, *, fallback: str, limit: int = 48) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9а-яё_\-]+", "_", text, flags=re.IGNORECASE)
    text = re.sub(r"_+", "_", text).strip("_-")
    return (text or fallback)[:limit]


def _bot_username() -> str:
    raw = (
        os.getenv("TELEGRAM_BOT_USERNAME")
        or os.getenv("BOT_USERNAME")
        or os.getenv("TELEGRAM_USERNAME")
        or "metrotherapybot"
    )
    return _safe_token(raw.replace("@", ""), fallback="metrotherapybot", limit=64)


def _click_tracking_base_url() -> str:
    raw = (
        os.getenv("GROWTH_CLICK_BASE_URL")
        or os.getenv("METRO_GROWTH_CLICK_BASE_URL")
        or os.getenv("MESSENGER_PUBLIC_BASE_URL")
        or os.getenv("PAYMENT_PUBLIC_BASE_URL")
        or os.getenv("PUBLIC_BASE_URL")
        or ""
    ).strip()
    if not raw:
        return ""
    if not (raw.startswith("https://") or raw.startswith("http://")):
        return ""
    return raw.rstrip("/")


def growth_measurement_origin() -> str:
    """Canonical HTTPS origin for the opt-in form, never a request-supplied host."""
    from urllib.parse import urlsplit

    try:
        base = urlsplit(_click_tracking_base_url())
        if (base.scheme != "https" or not base.hostname or base.username is not None
                or base.password is not None or base.query or base.fragment):
            return ""
    except ValueError:
        return ""
    return f"https://{base.netloc}"


def _rowdict(row: Any | None) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    try:
        return dict(row)
    except TypeError:
        return None
    except ValueError:
        return None


def _telegram_safe_payload(payload: str) -> str:
    clean = str(payload or "").strip()
    if len(clean) <= _TELEGRAM_START_MAX_LEN:
        return clean
    digest = hashlib.blake2s(clean.encode("utf-8"), digest_size=5).hexdigest()
    suffix = f"__h_{digest}"
    prefix = clean[: _TELEGRAM_START_MAX_LEN - len(suffix)].rstrip("_-")
    return f"{prefix}{suffix}"


def build_start_payload(*, source: str, campaign: str, creative: str, ad_spend: str = "") -> str:
    source = _safe_token(source, fallback="telegram_ads")
    campaign = _safe_token(campaign, fallback="campaign")
    creative = _safe_token(creative, fallback="creative")
    spend = _safe_token(ad_spend, fallback="", limit=32)
    parts = [f"src_{source}", f"camp_{campaign}", f"creative_{creative}"]
    if spend:
        parts.append(f"cost_{spend}")
    return _telegram_safe_payload("__".join(parts))


def build_start_url(payload: str, *, bot_username: str | None = None) -> str:
    username = _safe_token(bot_username or _bot_username(), fallback="metrotherapybot", limit=64)
    safe_payload = _telegram_safe_payload(str(payload or "").strip())
    return f"https://t.me/{username}?start={quote_plus(safe_payload)}"


def build_click_tracking_url(payload: str, *, base_url: str | None = None) -> str:
    base = (base_url or _click_tracking_base_url()).strip().rstrip("/")
    if not base:
        return ""
    if not (base.startswith("https://") or base.startswith("http://")):
        return ""
    return f"{base}/pay/r/{quote_plus(str(payload or '').strip())}"


def _attach_tracking_url(item: dict[str, Any]) -> dict[str, Any]:
    payload = str(item.get("payload") or item.get("start_payload") or "")
    item["tracking_url"] = build_click_tracking_url(payload)
    from services.messenger.links import build_entry_targets
    direct_targets = build_entry_targets("acq_" + payload) if _SHORT_PAYLOAD_RE.fullmatch(payload) else []
    destination = (item.get("dimensions") or {}).get("destination_messenger")
    item["direct_targets"] = [t for t in direct_targets if destination in (None, "", t["platform"])]
    return item


def _short_start_payload(link_id: int) -> str:
    if int(link_id) <= 0:
        raise ValueError("ad link id must be positive")
    return f"ad_{int(link_id)}"


def resolve_ad_link_payload(payload: str, *, conn: Any | None = None) -> dict[str, str] | None:
    """Resolve a compact ad payload; an existing transaction can bind measurement evidence."""
    match = _SHORT_PAYLOAD_RE.fullmatch(str(payload or "").strip())
    if match is None or len(match.group(1)) > 18:
        return None
    if conn is None:
        try:
            with db() as managed:
                return resolve_ad_link_payload(payload, conn=managed)
        except sqlite3.Error:
            return None
    row = conn.execute(
        "SELECT * FROM admin_ad_links WHERE id=? LIMIT 1",
        (int(match.group(1)),),
    ).fetchone()
    item = _rowdict(row)
    if not item or item.get("start_payload") != payload:
        return None
    return {
        **_dimensions_from_row(item),
        "utm_source": str(item.get("source") or ""),
        "source": str(item.get("source") or ""),
        "utm_campaign": str(item.get("campaign") or ""),
        "campaign": str(item.get("campaign") or ""),
        "utm_creative": str(item.get("creative") or ""),
        "creative": str(item.get("creative") or ""),
        "ad_spend": str(item.get("ad_spend") or ""),
    }


def create_ad_link(source: str, *, campaign: str | None = None, creative: str | None = None,
                   ad_spend: str = "", dimensions: dict[str, str | int] | None = None,
                   request_digest: str = "", authorize: Callable[[], None] | None = None) -> dict[str, Any]:
    registered = _registered_dimensions({} if dimensions is None else dimensions)
    if request_digest and not re.fullmatch(r"[0-9a-f]{64}", request_digest):
        raise ValueError("Invalid link request identity")
    now = _utc_now()
    src = _safe_token(source, fallback="unknown")
    if src not in _ALLOWED_SOURCES:
        src = "unknown"
    campaign_token = _safe_token(campaign or f"campaign_{now:%Y%m%d}", fallback=f"campaign_{now:%Y%m%d}")
    creative_token = _safe_token(creative or "creative_1", fallback="creative_1")
    spend = _safe_token(ad_spend, fallback="", limit=32)
    attribution_payload = build_start_payload(
        source=src,
        campaign=campaign_token,
        creative=creative_token,
        ad_spend=spend,
    )
    created_at = now.isoformat()

    with db() as conn:
        if authorize is not None:
            authorize()
        # Historical databases without the dimensions migration still allow
        # legacy link creation, but may never silently discard supplied IDs.
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(admin_ad_links)").fetchall()}
        fields = "source, campaign, creative, ad_spend, start_payload, url, created_at"
        values = (src, campaign_token, creative_token, spend, attribution_payload, build_start_url(attribution_payload), created_at)
        if "dimensions_json" in columns:
            fields += ", dimensions_json"
            values += (json.dumps(registered, sort_keys=True),)
        elif registered:
            raise AdLinkRegistrationUnavailable("Registered ad dimensions migration required")
        created = True
        if request_digest:
            if "request_digest" not in columns:
                raise AdLinkRegistrationUnavailable("Link request identity migration required")
            fields += ", request_digest"
            values += (request_digest,)
            inserted = conn.execute(f"INSERT INTO admin_ad_links({fields}) VALUES({','.join('?' for _ in values)}) ON CONFLICT DO NOTHING", values)
            row = _rowdict(conn.execute("SELECT * FROM admin_ad_links WHERE request_digest=?", (request_digest,)).fetchone())
            if (not row or row.get("source") != src or _decode_registered_dimensions(row.get("dimensions_json")) != registered
                    or (campaign is not None and row.get("campaign") != campaign_token)
                    or (creative is not None and row.get("creative") != creative_token)):
                raise ValueError("Conflicting link request identity")
            link_id = int(row["id"])
            created = inserted.rowcount == 1
            if not created:
                payload = _short_start_payload(link_id)
                if row.get("start_payload") != payload:
                    raise ValueError("Invalid stored link request")
                url = str(row["url"])
                campaign_token, creative_token, spend, created_at = (row["campaign"], row["creative"], row["ad_spend"], row["created_at"])
        else:
            conn.execute(f"INSERT INTO admin_ad_links({fields}) VALUES({','.join('?' for _ in values)})", values)
            row = conn.execute("SELECT last_insert_rowid() AS id").fetchone()
            link_id = int(_rowdict(row).get("id") or 0)
        if created:
            payload = _short_start_payload(link_id)
            url = build_start_url(payload)
            conn.execute("UPDATE admin_ad_links SET start_payload=?, url=? WHERE id=?", (payload, url, link_id))
        if authorize is not None:
            authorize()

    return _attach_tracking_url({
        "id": link_id,
        "dimensions": registered,
        "source": src,
        "source_label": _ALLOWED_SOURCES.get(src, src),
        "campaign": campaign_token,
        "creative": creative_token,
        "ad_spend": spend,
        "payload": payload,
        "url": url,
        "created_at": created_at,
    })


def available_ad_link_destinations() -> dict[str, str]:
    from services.messenger.links import build_entry_targets

    choices = {target["platform"]: target["title"] for target in build_entry_targets("acq_ad_1")}
    if choices and build_click_tracking_url("ad_1"):
        choices["site"] = "Страница выбора мессенджера"
    return choices


def _require_link_actor(actor_id: int) -> None:
    from services.admin import is_superadmin, staff_roles
    from services.admin_permissions import admin_callback_allowed, get_allowed_perms

    if type(actor_id) is not int or actor_id <= 0:
        raise ValueError("Invalid admin link request")
    if not admin_callback_allowed(callback_data="admin:adlinks", roles=staff_roles(actor_id),
                                  is_superadmin=is_superadmin(actor_id), allowed_perms=get_allowed_perms(actor_id)):
        raise PermissionError("Нет доступа к рекламным ссылкам")


def create_selected_ad_link(source: str, destination: str, *, actor_id: int, callback_id: str) -> dict[str, Any]:
    """One registered, platform-bound link per verified admin callback, no provider mutation."""
    _require_link_actor(actor_id)
    if not isinstance(callback_id, str) or not 1 <= len(callback_id) <= 128:
        raise ValueError("Invalid admin link request")
    if source not in ad_link_sources() or destination not in available_ad_link_destinations():
        raise ValueError("Источник или назначение не настроены")
    digest = hashlib.sha256(f"admin-ad-link:v1:{actor_id}:{callback_id}".encode()).hexdigest()
    dimensions = {"destination_messenger": destination} if destination in DESTINATION_MESSENGERS else {}
    result = create_ad_link(source, dimensions=dimensions, request_digest=digest)
    if destination in DESTINATION_MESSENGERS and not result["direct_targets"]:
        raise ValueError("Настройка выбранного мессенджера изменилась")
    return result


def _verified_direct_link_cabinet(actor_id: int):
    from services.growth_autopilot import _require_provider_report, _check_report_scope
    from services.growth_yandex_campaigns import YandexCampaigns, CampaignBlocked

    _require_link_actor(actor_id)
    owner = _require_provider_report(actor_id)
    cabinet = YandexCampaigns.from_env()
    if cabinet.connection_readiness().get("provider_verified") is not True:
        raise CampaignBlocked("Владение рекламным кабинетом не подтверждено")
    _check_report_scope(actor_id, owner, cabinet)
    _require_link_actor(actor_id)
    return owner, cabinet


def direct_link_campaign_choices(*, actor_id: int, offset: int = 0) -> tuple[list[tuple[int, str]], bool]:
    from services.growth_autopilot import _check_report_scope

    if type(offset) is not int or not 0 <= offset <= 10000:
        raise ValueError("Invalid campaign page")
    owner, cabinet = _verified_direct_link_cabinet(actor_id)
    rows, more = cabinet.campaign_choices(offset)
    _check_report_scope(actor_id, owner, cabinet)
    _require_link_actor(actor_id)
    return rows, more


def create_selected_direct_campaign_link(campaign_id: int, destination: str, *, actor_id: int) -> dict[str, Any]:
    from services.growth_autopilot import _check_report_scope
    from services.growth_yandex_campaigns import CampaignBlocked

    if destination not in available_ad_link_destinations():
        raise ValueError("Назначение не настроено")
    owner, cabinet = _verified_direct_link_cabinet(actor_id)
    cabinet.require_target(campaign_id)
    if cabinet.read(campaign_id).get("Id") != campaign_id:
        raise CampaignBlocked("Кампания не подтверждена")
    _check_report_scope(actor_id, owner, cabinet)
    _require_link_actor(actor_id)
    link = direct_campaign_link(cabinet.account, campaign_id, create=True,
                                destination=destination if destination in DESTINATION_MESSENGERS else None)
    if link is None:
        raise ValueError("Назначение не настроено")
    if destination == "site":
        # Preserve the existing site-scoped campaign binding and rendering.
        link = _attach_tracking_url({**link, "url": build_start_url(link["payload"]), "dimensions": {}})
    return {**link, "source_label": "Яндекс Директ (кампания)", "ad_spend": ""}


def direct_campaign_link(account: str, campaign_id: int, *, create: bool = False, destination: str | None = None) -> dict[str, Any] | None:
    """Exact first-party provider campaign link; native variants never depend on the site."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", account) or type(campaign_id) is not int or not 0 < campaign_id < 10**18:
        raise ValueError("Invalid Direct campaign scope")
    if destination is not None and destination not in DESTINATION_MESSENGERS:
        raise ValueError("Invalid Direct campaign destination")
    # Keep the original site scope immutable; separate native variants have a
    # stable account/campaign/destination hash, without account login in URLs.
    scope_seed = f"yandex_direct:{account}:{campaign_id}" + (f":{destination}" if destination else "")
    scope = hashlib.sha256(scope_seed.encode()).hexdigest()
    campaign = f"direct_{campaign_id}_{scope[:12]}"
    origin = growth_measurement_origin()
    if destination is None and not re.fullmatch(r"https://(?:www[.])?metrotherapy[.]ru", origin):
        return None
    if destination is not None and destination not in available_ad_link_destinations():
        return None
    dimensions = {"destination_messenger": destination} if destination else {}
    with db() as conn:
        if create:
            if destination:
                conn.execute(
                    """INSERT INTO admin_ad_links(source,campaign,creative,ad_spend,start_payload,url,created_at,provider_scope,dimensions_json)
                       VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                    ("yandex_direct", campaign, "campaign", "", "", "", _utc_now().isoformat(), scope, json.dumps(dimensions, sort_keys=True)),
                )
            else:
                conn.execute(
                    """INSERT INTO admin_ad_links(source,campaign,creative,ad_spend,start_payload,url,created_at,provider_scope)
                       VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                    ("yandex_direct", campaign, "campaign", "", "", "", _utc_now().isoformat(), scope),
                )
        item = _rowdict(conn.execute("SELECT * FROM admin_ad_links WHERE provider_scope=?", (scope,)).fetchone())
        if not item:
            return None
        if (item["source"], item["campaign"], item["creative"]) != ("yandex_direct", campaign, "campaign"):
            raise ValueError("Invalid Direct campaign link")
        if destination and _registered_dimensions(json.loads(item.get("dimensions_json") or "{}")) != dimensions:
            raise ValueError("Invalid Direct campaign destination binding")
        payload = _short_start_payload(int(item["id"]))
        if create and not item["start_payload"]:
            conn.execute("UPDATE admin_ad_links SET start_payload=?, url=? WHERE id=? AND start_payload=''", (payload, build_start_url(payload), item["id"]))
        elif item["start_payload"] != payload:
            raise ValueError("Invalid Direct campaign payload")
        result = {"payload": payload, "source": item["source"], "campaign": item["campaign"], "creative": item["creative"],
                  "created_at": item["created_at"], "tracking_url": build_click_tracking_url(payload, base_url=origin)}
        if destination:
            return _attach_tracking_url({**result, "id": item["id"], "url": build_start_url(payload), "dimensions": dimensions})
        return result


def manual_tracking_link(payload: str) -> dict[str, str] | None:
    match = re.fullmatch(r"ad_([1-9][0-9]{0,17})", payload)
    if not match:
        return None
    with db() as conn:
        item = _rowdict(conn.execute(
            "SELECT provider_scope,start_payload FROM admin_ad_links WHERE id=?",
            (int(match[1]),),
        ).fetchone())
        if not item or item["provider_scope"] or item["start_payload"] != payload:
            return None
        return resolve_ad_link_payload(payload, conn=conn)


def list_ad_links(*, limit: int = 10) -> list[dict[str, Any]]:
    with db() as conn:
        try:
            rows = conn.execute(
                """
                SELECT *
                FROM admin_ad_links
                ORDER BY id DESC
                LIMIT ?
                """.strip(),
                (int(limit),),
            ).fetchall()
        except sqlite3.Error:
            return []
    out: list[dict[str, Any]] = []
    for row in rows or []:
        item = _rowdict(row)
        if item:
            item["dimensions"] = _dimensions_from_row(item)
            item.pop("dimensions_json", None)
            item.pop("request_digest", None)
            item["source_label"] = "Яндекс Директ (кампания)" if item.pop("provider_scope", "") else _ALLOWED_SOURCES.get(str(item.get("source") or ""), str(item.get("source") or ""))
            out.append(_attach_tracking_url(item))
    return out


def ad_links_report() -> dict[str, Any]:
    links = list_ad_links(limit=8)
    return {"ok": True, "links": links, "sources": dict(_ALLOWED_SOURCES), "click_tracking_enabled": bool(_click_tracking_base_url())}


def _display_url(item: dict[str, Any]) -> str:
    destination = (item.get("dimensions") or {}).get("destination_messenger")
    if destination in DESTINATION_MESSENGERS:
        return next((target["url"] for target in item.get("direct_targets", []) if target["platform"] == destination),
                    "Выбранный мессенджер больше не настроен")
    return str(item.get("tracking_url") or item.get("url") or "")


def format_ad_links_report(report: dict[str, Any]) -> str:
    links = report.get("links") or []
    tracking_enabled = bool(report.get("click_tracking_enabled"))
    lines = [
        "📣 Рекламные ссылки",
        "",
        "Здесь можно создать ссылку для рекламы. Источник, кампания и креатив связываются с входом после явного согласия. Расход в названии ссылки — пометка, не подтверждённая сумма.",
        "",
        "Нажмите кнопку ниже, чтобы создать ссылку.",
    ]
    if tracking_enabled:
        lines += ["", "Tracking через сайт: /pay/r/<payload>. Прямые ссылки в боты тоже доступны."]
    else:
        lines += ["", "Tracking через сайт не настроен. Прямые ссылки в боты работают без него."]
    if links:
        lines += ["", "Последние ссылки:"]
        for item in links[:8]:
            spend = item.get("ad_spend") or "расход не указан"
            lines.append(
                f"#{item.get('id')} — {item.get('source_label')}: {item.get('campaign')} / {item.get('creative')} / {spend}\n{_display_url(item)}"
            )
            if (item.get("dimensions") or {}).get("destination_messenger") in DESTINATION_MESSENGERS:
                lines.append("Прямое назначение: " + item["dimensions"]["destination_messenger"])
            elif item.get("direct_targets"):
                lines.append(f"Прямая Telegram-ссылка: {item.get('url')}")
                lines.append("Прямые ссылки VK/MAX доступны при создании ссылки.")
            elif item.get("tracking_url"):
                lines.append(f"Прямая Telegram-ссылка: {item.get('url')}")
    else:
        lines += ["", "Пока ссылок нет."]
    return "\n".join(lines)


def format_created_ad_link(item: dict[str, Any]) -> str:
    lines = [
        "✅ Ссылка создана",
        "",
        f"Источник: {item.get('source_label')}",
        f"Кампания: {item.get('campaign')}",
        f"Креатив: {item.get('creative')}",
        f"Расход: {item.get('ad_spend') or 'можно добавить позже в названии ссылки'}",
        "",
    ]
    destination = (item.get("dimensions") or {}).get("destination_messenger")
    if destination in DESTINATION_MESSENGERS:
        lines += ["Прямая ссылка без сайта (разрешение площадки проверяется отдельно):", _display_url(item),
                  "Локальная атрибуция — после согласия, без вымышленного клика; сайт и Метрика не обязательны."]
        return "\n".join(lines)
    if item.get("direct_targets"):
        lines.extend(["Прямые ссылки без сайта (если разрешены рекламной площадкой):", *[f"{target['title']}: {target['url']}" for target in item["direct_targets"]], ""])
    if item.get("tracking_url"):
        lines += [
            "Tracking-ссылка для рекламы:",
            str(item.get("tracking_url") or ""),
            "",
            "Прямая Telegram-ссылка:",
            str(item.get("url") or ""),
        ]
    else:
        lines += [
            str(item.get("url") or ""),
            "",
            "Чтобы считать click→start, укажите GROWTH_CLICK_BASE_URL и используйте tracking-ссылку.",
        ]
    lines += ["", "Эту ссылку можно ставить в рекламу. Локальный учёт возможен после явного согласия пользователя."]
    return "\n".join(lines)
