from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any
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
        dimensions = _registered_dimensions(json.loads(str(item.get("dimensions_json") or "{}")))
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
                   ad_spend: str = "", dimensions: dict[str, str | int] | None = None) -> dict[str, Any]:
    registered = _registered_dimensions({} if dimensions is None else dimensions)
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
        # Historical databases without the dimensions migration still allow
        # legacy link creation, but may never silently discard supplied IDs.
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(admin_ad_links)").fetchall()}
        fields = "source, campaign, creative, ad_spend, start_payload, url, created_at"
        values = (src, campaign_token, creative_token, spend, attribution_payload, build_start_url(attribution_payload), created_at)
        if "dimensions_json" in columns:
            fields += ", dimensions_json"
            values += (json.dumps(registered, sort_keys=True),)
        elif registered:
            raise RuntimeError("Registered ad dimensions migration required")
        conn.execute(f"INSERT INTO admin_ad_links({fields}) VALUES({','.join('?' for _ in values)})", values)
        row = conn.execute("SELECT last_insert_rowid() AS id").fetchone()
        rid = _rowdict(row) or {}
        link_id = int(rid.get("id") or 0)
        payload = _short_start_payload(link_id)
        url = build_start_url(payload)
        conn.execute(
            "UPDATE admin_ad_links SET start_payload=?, url=? WHERE id=?",
            (payload, url, link_id),
        )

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


def direct_campaign_link(account: str, campaign_id: int, *, create: bool = False) -> dict[str, Any] | None:
    """One exact first-party link per Direct account/campaign, not a user id or a provider click id."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", account) or type(campaign_id) is not int or campaign_id <= 0:
        raise ValueError("Invalid Direct campaign scope")
    # Account login must not appear in public URLs or acquisition events.
    scope = hashlib.sha256(f"yandex_direct:{account}:{campaign_id}".encode()).hexdigest()
    campaign = f"direct_{campaign_id}_{scope[:12]}"
    # Manual labels can match; only this exact provider_scope can establish the binding.
    origin = growth_measurement_origin()
    if not re.fullmatch(r"https://(?:www[.])?metrotherapy[.]ru", origin):
        return None
    with db() as conn:
        if create:
            conn.execute(
                """INSERT INTO admin_ad_links(source,campaign,creative,ad_spend,start_payload,url,created_at,provider_scope)
                   VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                ("yandex_direct", campaign, "campaign", "", "", "", _utc_now().isoformat(), scope),
            )
        item = _rowdict(conn.execute(
            "SELECT id,source,campaign,creative,start_payload,created_at FROM admin_ad_links WHERE provider_scope=?",
            (scope,),
        ).fetchone())
        if not item:
            return None
        if (item["source"], item["campaign"], item["creative"]) != ("yandex_direct", campaign, "campaign"):
            raise ValueError("Invalid Direct campaign link")
        payload = _short_start_payload(int(item["id"]))
        if create and not item["start_payload"]:
            conn.execute("UPDATE admin_ad_links SET start_payload=?, url=? WHERE id=? AND start_payload=''",
                         (payload, build_start_url(payload), item["id"]))
        elif item["start_payload"] != payload:
            raise ValueError("Invalid Direct campaign payload")
        return {"payload": payload, "source": item["source"], "campaign": item["campaign"], "creative": item["creative"],
                "created_at": item["created_at"], "tracking_url": build_click_tracking_url(payload, base_url=origin)}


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
            item["source_label"] = "Яндекс Директ (кампания)" if item.pop("provider_scope", "") else _ALLOWED_SOURCES.get(str(item.get("source") or ""), str(item.get("source") or ""))
            out.append(_attach_tracking_url(item))
    return out


def ad_links_report() -> dict[str, Any]:
    links = list_ad_links(limit=8)
    return {"ok": True, "links": links, "sources": dict(_ALLOWED_SOURCES), "click_tracking_enabled": bool(_click_tracking_base_url())}


def _display_url(item: dict[str, Any]) -> str:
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
            if item.get("direct_targets"):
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
