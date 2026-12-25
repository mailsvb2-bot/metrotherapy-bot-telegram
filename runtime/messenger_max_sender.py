from __future__ import annotations

import asyncio
import math
import os
import ssl
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.candidate_access import candidate_guarded_call, require_candidate_actor
from config.settings import settings
from runtime import messenger_max_ui as max_ui
from runtime.messenger_transport_errors import (
    MessengerMediaNotReadyError,
    MessengerMediaTokenRejectedError,
    MessengerTransportError,
)
from services.messenger.media_assets import (
    get_cached_media_token,
    invalidate_media_token,
    media_delivery_phase,
    media_upload_lock,
    store_media_token,
)
from services.messenger.provider_transport import (
    ProviderPermanentHTTPError,
    ProviderUploadURLRejected,
    json_request,
    multipart_upload,
)

MAX_API2_BASE_URL = "https://platform-api2.max.ru"
LEGACY_MAX_API_BASE_URLS = {
    "https://platform-api.max.ru",
    "https://botapi.max.ru",
}
_MEDIA_TOKEN_REJECT_CODES = {
    "attachment.invalid",
    "attachment.not.found",
    "attachment.not_found",
    "invalid_attachment",
    "invalid_token",
    "media.not.found",
}


def _attachment_retry_delays() -> tuple[float, ...]:
    raw = (os.getenv("MAX_ATTACHMENT_RETRY_DELAYS_SEC") or "0.5,1,2,4,8,16").strip()
    values: list[float] = []
    for part in raw.split(","):
        try:
            value = float(part.strip())
        except ValueError:
            continue
        if math.isfinite(value) and value >= 0:
            values.append(min(value, 60.0))
    return tuple(values) or (0.5, 1.0, 2.0, 4.0, 8.0, 16.0)


def _max_error_code(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    code = data.get("code")
    error = data.get("error")
    if not code and isinstance(error, dict):
        code = error.get("code")
    return str(code or "").strip().casefold()[:120]


def _deployed_env() -> bool:
    return (os.getenv("APP_ENV") or getattr(settings, "APP_ENV", "") or "dev").strip().lower() in {
        "prod",
        "production",
        "stage",
        "staging",
    }


def _truthy_env(name: str) -> bool:
    return str(os.getenv(name, "") or "").strip().lower() in {"1", "true", "yes", "on"}


def _max_error(operation: str, code: str) -> MessengerTransportError:
    safe_code = str(code or "provider_error").strip().casefold().replace(" ", "_")[:120]
    return MessengerTransportError(
        f"MAX provider {operation} failed",
        code=f"max.{operation}.{safe_code}",
    )


@dataclass
class MaxBotSender:
    token: str | None = None
    api_base_url: str | None = None

    _main_menu_attachment = staticmethod(max_ui.main_menu_attachment)
    _demo_kind_attachment = staticmethod(max_ui.demo_kind_attachment)
    _score_scale_attachment = staticmethod(max_ui.score_scale_attachment)

    def _token(self) -> str:
        token = (self.token or settings.MAX_BOT_TOKEN or "").strip()
        if not token:
            raise MessengerTransportError("MAX_BOT_TOKEN is empty", code="max.config.token_empty")
        return token

    def _api_base(self) -> str:
        base = (
            self.api_base_url
            or os.getenv("MAX_API_BASE_URL")
            or getattr(settings, "MAX_API_BASE_URL", "")
            or MAX_API2_BASE_URL
        )
        clean = str(base or "").strip().rstrip("/")
        if clean in LEGACY_MAX_API_BASE_URLS:
            clean = MAX_API2_BASE_URL
        if clean == MAX_API2_BASE_URL:
            return clean
        if not clean.startswith("https://"):
            raise MessengerTransportError(
                "MAX_API_BASE_URL must start with https://",
                code="max.config.https_required",
            )
        if _deployed_env() or not _truthy_env("ALLOW_CUSTOM_MAX_API_BASE_URL"):
            raise MessengerTransportError(
                "MAX_API_BASE_URL must use https://platform-api2.max.ru",
                code="max.config.official_api_required",
            )
        return clean

    def _ssl_context(self) -> ssl.SSLContext | None:
        bundle = str(os.getenv("MAX_CA_BUNDLE") or getattr(settings, "MAX_CA_BUNDLE", "") or "").strip()
        if not bundle:
            return None
        path = Path(bundle)
        if not path.is_file():
            raise MessengerTransportError(
                "MAX_CA_BUNDLE points to a missing file",
                code="max.config.ca_bundle_missing",
            )
        try:
            return ssl.create_default_context(cafile=str(path))
        except (OSError, ssl.SSLError) as exc:
            raise MessengerTransportError(
                f"MAX_CA_BUNDLE is invalid: {type(exc).__name__}",
                code="max.config.ca_bundle_invalid",
            ) from exc

    @staticmethod
    def _http_media_error_code(exc: ProviderPermanentHTTPError) -> str:
        """Extract a MAX media status safely from a JSON HTTP error body.

        Only the stable error code is used; never log the provider response,
        authorization header, media token or one-time upload URL.
        """
        return str(getattr(exc, "provider_code", "") or "") if exc.status_code == 400 else ""

    @staticmethod
    def _permanent_http_error(exc: ProviderPermanentHTTPError) -> MessengerTransportError:
        return MessengerTransportError(
            f"MAX provider HTTP {exc.status_code}",
            code=f"max.http.{exc.status_code}",
        )

    @staticmethod
    def _upload_payload(upload_meta: dict[str, Any], uploaded: Any, *, media_type: str) -> dict[str, Any]:
        if isinstance(uploaded, dict):
            if uploaded.get("token"):
                return {"token": str(uploaded["token"])}
            payload = uploaded.get("payload")
            if isinstance(payload, dict) and payload.get("token"):
                return {"token": str(payload["token"])}
            for key in (f"{media_type}_token", "file_token"):
                if uploaded.get(key):
                    return {"token": str(uploaded[key])}
            # MAX's image upload returns {"photos": {"<photo_id>": {"token": "..."}}}
            # rather than a top-level token. A single-file upload must yield
            # exactly one valid photo token; never guess among multiple photos.
            if media_type == "image":
                photos = uploaded.get("photos")
                if isinstance(photos, dict) and len(photos) == 1:
                    photo = next(iter(photos.values()))
                    if isinstance(photo, dict):
                        photo_token = photo.get("token")
                        if isinstance(photo_token, str) and photo_token.strip():
                            return {"token": photo_token.strip()}
        elif uploaded is not None:
            value = str(uploaded).strip()
            if value:
                return {"token": value}
        if isinstance(upload_meta, dict) and upload_meta.get("token"):
            return {"token": str(upload_meta["token"])}
        raise _max_error(f"{media_type}_upload", "token_missing")

    async def send_text(self, external_user_id: str, text: str, **kwargs: Any):
        require_candidate_actor("max", external_user_id)
        token = self._token()
        url = f"{self._api_base()}/messages?user_id={urllib.parse.quote(str(external_user_id))}"
        attachments = (list(kwargs.get("attachments") or []) if kwargs.get("administrative_funding") else
                       list(kwargs.get("attachments") or max_ui.native_keyboard_attachments(str(text or ""))))
        payload: dict[str, Any] = {"text": max_ui.prepare_text(text, has_native_keyboard=bool(attachments))}
        if attachments:
            payload["attachments"] = attachments
        if kwargs.get("disable_link_preview") is not None:
            url += f"&disable_link_preview={'true' if kwargs['disable_link_preview'] else 'false'}"
        if kwargs.get("format"):
            payload["format"] = kwargs["format"]
        if kwargs.get("notify") is not None:
            payload["notify"] = bool(kwargs["notify"])
        try:
            data = await asyncio.to_thread(
                candidate_guarded_call,
                json_request,
                url,
                method="POST",
                headers={"Authorization": token},
                payload=payload,
                retries=1,
                ssl_context=self._ssl_context(),
            )
        except ProviderPermanentHTTPError as exc:
            raise self._permanent_http_error(exc) from exc
        if isinstance(data, dict) and data.get("error"):
            raise _max_error("send_text", _max_error_code(data) or "provider_error")
        return data["message"] if isinstance(data, dict) and data.get("message") is not None else data

    async def _ensure_media_token(self, file_path: Path, *, media_type: str) -> str:
        async with media_upload_lock("max", file_path, media_type=media_type):
            cached = await asyncio.to_thread(get_cached_media_token, "max", file_path, media_type=media_type)
            if cached is not None:
                return cached.remote_token
            token = self._token()
            ssl_context = self._ssl_context()
            try:
                with media_delivery_phase("max", media_type, "upload_url"):
                    upload_meta = await asyncio.to_thread(
                        candidate_guarded_call,
                        json_request,
                        f"{self._api_base()}/uploads?type={urllib.parse.quote(media_type)}",
                        method="POST",
                        headers={"Authorization": token},
                        payload=None,
                        retries=1,
                        ssl_context=ssl_context,
                    )
            except ProviderPermanentHTTPError as exc:
                raise self._permanent_http_error(exc) from exc
            upload_url = str(upload_meta.get("url") or "").strip()
            if not upload_url:
                raise _max_error(f"{media_type}_upload", "url_missing")
            try:
                with media_delivery_phase("max", media_type, "upload_bytes"):
                    uploaded = await asyncio.to_thread(
                        candidate_guarded_call,
                        multipart_upload,
                        upload_url,
                        field_name="data",
                        path=file_path,
                        ssl_context=ssl_context,
                    )
            except ProviderPermanentHTTPError as exc:
                raise self._permanent_http_error(exc) from exc
            except ProviderUploadURLRejected as exc:
                raise _max_error(f"{media_type}_upload", exc.code) from exc
            media_token = str(self._upload_payload(upload_meta, uploaded, media_type=media_type).get("token") or "").strip()
            if not media_token:
                raise _max_error(f"{media_type}_upload", "token_missing")
            await asyncio.to_thread(store_media_token, "max", file_path, media_token, media_type=media_type)
            return media_token

    async def _send_media_payload(
        self,
        external_user_id: str,
        *,
        text: str,
        media_type: str,
        media_token: str,
        notify: bool | None = None,
    ) -> Any:
        token = self._token()
        url = f"{self._api_base()}/messages?user_id={urllib.parse.quote(str(external_user_id))}"
        payload: dict[str, Any] = {
            "text": text,
            "attachments": [{"type": media_type, "payload": {"token": media_token}}],
        }
        if notify is not None:
            payload["notify"] = bool(notify)
        delays = _attachment_retry_delays()
        attempt_delays = (0.0, *delays)
        last_error: Exception | None = None
        ssl_context = self._ssl_context()
        for delay in attempt_delays:
            if delay:
                await asyncio.sleep(delay)
            try:
                data = await asyncio.to_thread(
                    candidate_guarded_call,
                    json_request,
                    url,
                    method="POST",
                    headers={"Authorization": token},
                    payload=payload,
                    retries=1,
                    ssl_context=ssl_context,
                )
            except ProviderPermanentHTTPError as exc:
                code = self._http_media_error_code(exc)
                if code == "attachment.not.ready":
                    last_error = MessengerMediaNotReadyError(
                        "MAX attachment is not ready",
                        code="max.attachment.not_ready",
                    )
                    continue
                if code in _MEDIA_TOKEN_REJECT_CODES:
                    raise MessengerMediaTokenRejectedError(
                        "MAX media token rejected", code=f"max.attachment.{code}",
                    ) from exc
                raise self._permanent_http_error(exc) from exc
            except (OSError, ValueError, TypeError) as exc:  # pragma: no cover
                last_error = exc
                continue
            code = _max_error_code(data)
            if code == "attachment.not.ready":
                last_error = MessengerMediaNotReadyError(
                    "MAX attachment is not ready",
                    code="max.attachment.not_ready",
                )
                continue
            if code in _MEDIA_TOKEN_REJECT_CODES:
                raise MessengerMediaTokenRejectedError(
                    "MAX media token rejected",
                    code=f"max.attachment.{code}",
                )
            if isinstance(data, dict) and (data.get("error") or code):
                raise _max_error(f"send_{media_type}", code or "provider_error")
            return data.get("message", data) if isinstance(data, dict) else data
        if last_error is not None:
            if isinstance(last_error, MessengerTransportError):
                raise last_error
            raise _max_error(f"send_{media_type}", type(last_error).__name__.casefold())
        raise _max_error(f"send_{media_type}", "no_result")

    async def _send_media_file(
        self,
        external_user_id: str,
        file_path: Path,
        *,
        media_type: str,
        caption: str,
        notify: bool | None,
    ) -> Any:
        media_token = await self._ensure_media_token(file_path, media_type=media_type)
        try:
            return await self._send_media_payload(
                external_user_id,
                text=caption,
                media_type=media_type,
                media_token=media_token,
                notify=notify,
            )
        except MessengerMediaTokenRejectedError:
            await asyncio.to_thread(
                invalidate_media_token,
                "max",
                file_path,
                media_type=media_type,
                expected_remote_token=media_token,
            )
            fresh_token = await self._ensure_media_token(file_path, media_type=media_type)
            return await self._send_media_payload(
                external_user_id,
                text=caption,
                media_type=media_type,
                media_token=fresh_token,
                notify=notify,
            )

    async def send_image_file(
        self,
        external_user_id: str,
        file_path: Path,
        *,
        caption: str | None = None,
        **kwargs: Any,
    ):
        require_candidate_actor("max", external_user_id)
        return await self._send_media_file(
            external_user_id,
            file_path,
            media_type="image",
            caption=caption or "",
            notify=kwargs.get("notify"),
        )

    async def prewarm_audio_file(self, file_path: Path, *, external_user_id: str | None = None) -> str:
        """Prepare and cache a reusable MAX audio token without sending it."""

        require_candidate_actor("max", external_user_id)
        return await self._ensure_media_token(file_path, media_type="audio")

    async def send_audio_file(
        self,
        external_user_id: str,
        file_path: Path,
        *,
        caption: str | None = None,
        **kwargs: Any,
    ):
        require_candidate_actor("max", external_user_id)
        return await self._send_media_file(
            external_user_id,
            file_path,
            media_type="audio",
            caption=caption or "",
            notify=kwargs.get("notify"),
        )

    async def send_document_file(
        self,
        external_user_id: str,
        file_path: Path,
        *,
        caption: str | None = None,
        **kwargs: Any,
    ):
        require_candidate_actor("max", external_user_id)
        return await self._send_media_file(
            external_user_id,
            file_path,
            media_type="file",
            caption=caption or "",
            notify=kwargs.get("notify"),
        )

