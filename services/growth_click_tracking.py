from __future__ import annotations

import re
import sqlite3
from html import escape
from typing import Any
from urllib.parse import quote

from services.acquisition_attribution import start_attribution_meta
from services.admin_ad_links import build_start_url, resolve_ad_link_payload
from services.events import log_runtime_event
from services.messenger.links import build_entry_targets

_MAX_PAYLOAD_LEN = 512
_PLATFORM_ORDER = {"telegram": 0, "vk": 1, "max": 2}


def clean_click_payload(payload: Any) -> str:
    text = str(payload or "").strip()
    text = text.replace("\n", " ").replace("\r", " ")
    text = " ".join(text.split())
    return text[:_MAX_PAYLOAD_LEN]


def build_click_redirect_target(payload: Any) -> str:
    return build_start_url(clean_click_payload(payload))


def build_choice_targets(payload: Any) -> list[dict[str, str]]:
    cleaned_payload = clean_click_payload(payload)
    targets = build_entry_targets(cleaned_payload)
    return sorted(targets, key=lambda item: _PLATFORM_ORDER.get(item.get("platform", ""), 99))


def build_platform_redirect_target(payload: Any, platform: str) -> str:
    wanted = str(platform or "").strip().lower()
    for item in build_choice_targets(payload):
        if item.get("platform") == wanted:
            return str(item.get("url") or "")
    return ""


def build_choice_path(payload: Any, platform: str) -> str:
    cleaned_payload = clean_click_payload(payload)
    cleaned_platform = str(platform or "").strip().lower()
    return f"/pay/r/{quote(cleaned_payload, safe='')}/{quote(cleaned_platform, safe='')}"


def entry_payload_without_measurement(payload: Any) -> str:
    """Keep functional referrals, gifts and device hand-offs, but not campaign data."""
    token = clean_click_payload(payload)
    if re.fullmatch(r"ad_[1-9][0-9]{0,17}", token):
        # Carry only an explicit untracked entry marker. It resets prior
        # campaign consent without revealing which advertisement was opened.
        return "acq_none"
    return token if re.fullmatch(r"(?:ref|gift|bridge)_[A-Za-z0-9_-]{1,57}", token) else ""


def has_registered_ad_payload(payload: Any) -> bool:
    token = clean_click_payload(payload)
    if not re.fullmatch(r"ad_[1-9][0-9]{0,17}", token):
        return False
    try:
        return bool(resolve_ad_link_payload(token))
    except (sqlite3.Error, OSError):
        return False
    except RuntimeError:
        return False


def render_messenger_choice_html(payload: Any, *, allow_measurement: bool = False) -> str:
    targets = build_choice_targets(payload)
    buttons = "".join(
        (
            '<div class="choices"><a class="messenger" href="'
            + escape(build_choice_path(payload, item["platform"]), quote=True)
            + '">' + escape(item["title"]) + ' · без рекламного учёта</a>'
            + (
                '<form method="post" action="' + escape(build_choice_path(payload, item["platform"]), quote=True)
                + '"><button type="submit" name="measurement" value="allow">Открыть '
                + escape(item["title"]) + ' с учётом перехода</button></form>'
                if allow_measurement else ""
            ) + '</div>'
        )
        for item in targets
    )
    notice = (
        "<p>Если выберете кнопку с учётом перехода, Метротерапия запишет источник "
        "и выбранный мессенджер, а бот сможет локально связать с этой ссылкой вход, открытие тарифов и оплату. "
        "Мы не отправляем эти сведения рекламной площадке. Ссылка для учёта действует 20 минут; "
        "без учёта доступны те же практики. Отключить учёт позже можно командой /measurementoff в боте.</p>"
        if allow_measurement else ""
    )
    return (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Метротерапия — выберите мессенджер</title>"
        "<style>body{font-family:system-ui,-apple-system,sans-serif;background:#f6f7f9;color:#18212f;"
        "margin:0;padding:32px 18px}.card{max-width:520px;margin:8vh auto;background:#fff;border-radius:20px;"
        "padding:28px;box-shadow:0 12px 36px #00000012}h1{font-size:26px;margin:0 0 12px}"
        "p{line-height:1.5;color:#52606d}.messenger{display:block;text-decoration:none;text-align:center;"
        "padding:14px 18px;margin:12px 0;border-radius:12px;background:#172b4d;color:#fff;font-weight:700}"
        "small{display:block;margin-top:18px;color:#7b8794;line-height:1.4}</style></head><body><main class=\"card\">"
        "<h1>Где вам удобнее проходить аудиопрактики?</h1>"
        "<p>Выберите привычный мессенджер. Устанавливать отдельное приложение не нужно.</p>"
        + notice + buttons
        + "<small>Метротерапия — цифровые аудиопрактики для повседневной саморегуляции. "
        "Сервис не заменяет медицинскую или психологическую помощь.</small></main></body></html>"
    )


def record_click_redirect(
    payload: Any,
    *,
    redirect_target: str = "telegram_start",
    first_party_opt_in: bool = False,
) -> dict[str, Any]:
    cleaned_payload = clean_click_payload(payload)
    meta = start_attribution_meta(cleaned_payload)
    meta["payload"] = cleaned_payload
    meta["click_event"] = "ad_click_redirect"
    if first_party_opt_in:
        meta["measurement_scope"] = "first_party_link_v1"
    meta["redirect_target"] = "messenger_choice" if redirect_target == "messenger_choice" else "telegram_start"
    log_runtime_event(0, event_type="ad_click_redirect", payload=meta, source="growth_redirect")
    return meta


def record_choice_landing(
    payload: Any, *, first_party_opt_in: bool = False,
) -> dict[str, Any]:
    return record_click_redirect(
        payload, redirect_target="messenger_choice", first_party_opt_in=first_party_opt_in
    )


def record_messenger_choice(
    payload: Any,
    *,
    platform: str,
    first_party_opt_in: bool = False,
) -> dict[str, Any]:
    cleaned_payload = clean_click_payload(payload)
    cleaned_platform = str(platform or "").strip().lower()[:32]
    meta = start_attribution_meta(cleaned_payload)
    meta["payload"] = cleaned_payload
    meta["messenger"] = cleaned_platform
    meta["choice_event"] = "messenger_choice"
    if first_party_opt_in:
        meta["measurement_scope"] = "first_party_link_v1"
    log_runtime_event(0, event_type="messenger_choice", payload=meta, source="growth_redirect")
    return meta

# A user may enter via any messenger or forward a link. A public campaign ID
# is not proof of consent. Only the single-use token issued after a validated
# first-party measurement POST can authorize a verified campaign attribution.
_TICKET_PREFIX = "acq_"
_TICKET_PATTERN = re.compile(r"acq_[A-Za-z0-9_-]{32}")
_TICKET_TTL_SECONDS = 20 * 60


def is_measurement_ticket(payload: Any) -> bool:
    return _TICKET_PATTERN.fullmatch(str(payload or "").strip()) is not None


def _ticket_hash(token: str) -> str:
    from hashlib import sha256

    return sha256(token.encode("ascii")).hexdigest()


def prune_measurement_tickets(*, conn=None, now_epoch: int | None = None) -> int:
    from time import time
    from services.db import db
    from services.migrations._helpers import table_exists

    if conn is None:
        with db() as managed:
            return prune_measurement_tickets(conn=managed, now_epoch=now_epoch)
    if not table_exists(conn, "growth_measurement_tickets"):
        return 0
    now = int(time()) if now_epoch is None else int(now_epoch)
    return max(0, conn.execute("""DELETE FROM growth_measurement_tickets WHERE token_hash IN
        (SELECT token_hash FROM growth_measurement_tickets WHERE expires_at<=? ORDER BY expires_at LIMIT 5000)""",
        (now,)).rowcount)


def issue_measurement_ticket(payload: str, *, platform: str, now_epoch: int | None = None) -> str:
    import json
    from secrets import token_urlsafe
    from time import time
    from services.db import db, tx

    if not re.fullmatch(r"ad_[1-9][0-9]{0,17}", payload) or platform not in _PLATFORM_ORDER:
        return ""
    now = int(time()) if now_epoch is None else int(now_epoch)
    token = _TICKET_PREFIX + token_urlsafe(24)
    with db() as conn, tx(conn):
        attribution = resolve_ad_link_payload(payload, conn=conn)
        if not attribution:
            return ""
        meta = {**attribution, "payload": payload, "measurement_scope": "first_party_link_v2"}
        prune_measurement_tickets(conn=conn, now_epoch=now)
        conn.execute(
            "INSERT INTO growth_measurement_tickets(token_hash,platform,attribution_json,expires_at) VALUES(?,?,?,?)",
            (_ticket_hash(token), platform, json.dumps(meta, ensure_ascii=False), now + _TICKET_TTL_SECONDS),
        )
        receipt = "growth-measurement:" + _ticket_hash(token)
        log_runtime_event(0, event_type="ad_click_redirect",
                          payload={**meta, "click_event": "ad_click_redirect", "redirect_target": "messenger_choice"},
                          source="growth_redirect", correlation_id=receipt, conn=conn, strict=True)
        log_runtime_event(0, event_type="messenger_choice",
                          payload={**meta, "messenger": platform, "choice_event": "messenger_choice"},
                          source="growth_redirect", correlation_id=receipt, conn=conn, strict=True)
    return token


MEASUREMENT_WITHDRAWAL_TEXT = (
    "✅ Локальный рекламный учёт отключён для Вашего аккаунта. "
    "Новые действия не будут связаны с прежними рекламными переходами; "
    "они исключены из рекомендаций. Исторические записи и оплаченный доступ сохранены. "
    "Учёт возобновится только после нового явного выбора на странице перехода. "
    "Рекламным площадкам данные не передаются."
)
MEASUREMENT_WITHDRAWAL_FAILED = "Не удалось подтвердить отключение учёта. Повторите /measurementoff позже."


def is_measurement_withdrawal_command(text: str) -> bool:
    normalized = " ".join(str(text or "").casefold().replace("ё", "е").split())
    return normalized in {"measurementoff", "/measurementoff", "отключить рекламный учет"}


class MeasurementWithdrawalError(RuntimeError):
    """An authenticated consent marker could not be committed."""


def withdraw_local_measurement(user_id: int, *, platform: str) -> None:
    """Append a strict account-level consent revocation, not a synthetic start."""
    from services.db import db, tx

    if int(user_id) <= 0 or platform not in _PLATFORM_ORDER:
        raise MeasurementWithdrawalError("invalid_measurement_actor")
    with db() as conn, tx(conn):
        # Serialize against redemption for a real canonical account. The same
        # row is already owned by account entry; no new state or identity.
        conn.execute("UPDATE accounts SET account_id=account_id WHERE account_id=?", (int(user_id),))
        try:
            log_runtime_event(int(user_id), event_type="growth_measurement_withdrawn", source=platform,
                              payload={"measurement_declined": True}, conn=conn, strict=True)
        except RuntimeError as exc:
            # The strict receipt contract signals an unavailable event schema.
            # Raising rolls back the transaction instead of acknowledging withdrawal.
            raise MeasurementWithdrawalError("measurement_receipt_unavailable") from exc


def redeem_measurement_ticket(user_id: int, *, platform: str, token: str, now_epoch: int | None = None) -> bool:
    """Consume once and attach the canonical user's entry event atomically."""
    import json
    from time import time
    from services.db import db, tx

    if not is_measurement_ticket(token) or int(user_id) <= 0 or platform not in _PLATFORM_ORDER:
        return False
    now = int(time()) if now_epoch is None else int(now_epoch)
    receipt = "growth-measurement:" + _ticket_hash(token)
    with db() as conn, tx(conn):
        conn.execute("UPDATE accounts SET account_id=account_id WHERE account_id=?", (int(user_id),))
        row = conn.execute(
            """DELETE FROM growth_measurement_tickets
               WHERE token_hash=? AND platform=? AND expires_at>?
               RETURNING attribution_json""",
            (_ticket_hash(token), platform, now),
        ).fetchone()
        if row is None:
            # A duplicate from the same canonical account is not a second
            # start and must not overwrite the original attribution. A
            # different account cannot inherit the already-spent capability.
            return conn.execute(
                "SELECT 1 FROM events WHERE user_id=? AND name='funnel_start_command' AND source=? AND correlation_id=? LIMIT 1",
                (int(user_id), platform, receipt),
            ).fetchone() is not None
        # A ticket issued before a later explicit account withdrawal cannot
        # restore consent, even if it is still within its original expiry.
        if conn.execute(
            """SELECT 1 FROM events w WHERE w.user_id=? AND w.name='growth_measurement_withdrawn'
               AND NOT EXISTS(SELECT 1 FROM events c WHERE c.user_id=0
                   AND c.name='messenger_choice' AND c.source='growth_redirect'
                   AND c.correlation_id=? AND c.id>w.id) LIMIT 1""",
            (int(user_id), receipt),
        ).fetchone() is not None:
            return False
        metadata = json.loads(row[0])
        if not isinstance(metadata, dict) or metadata.get("measurement_scope") != "first_party_link_v2":
            raise ValueError("invalid_measurement_ticket")
        log_runtime_event(int(user_id), event_type="funnel_start_command", source=platform,
                          payload={**metadata, "platform": platform}, correlation_id=receipt, conn=conn, strict=True)
    return True


def record_measured_start_safe(user_id: int | None, *, platform: str, payload: str) -> bool:
    """A ticket is never logged verbatim, even when expired, forged or consumed."""
    if not str(payload or "").casefold().startswith(_TICKET_PREFIX):
        return False
    try:
        if user_id and redeem_measurement_ticket(int(user_id), platform=platform, token=payload):
            return True
    except (sqlite3.Error, OSError):
        # A local attribution-store outage must not block the menu.
        pass
    except (RuntimeError, TypeError, ValueError):
        # Missing migration or invalid receipt: never count it as consent.
        pass
    if user_id:
        meta: dict[str, Any] = {"platform": platform}
        if str(payload).casefold() == "acq_none":
            # Explicit untracked entry is a reset of earlier campaign consent.
            # Do not keep which advertisement was opened or the raw marker.
            meta["measurement_declined"] = True
        log_runtime_event(int(user_id), event_type="funnel_start_command", payload=meta, source=platform)
    return True
