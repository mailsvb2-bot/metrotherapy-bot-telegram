from __future__ import annotations

from datetime import timedelta

import pytest

from core.time_utils import utc_now
from services.messenger import media_assets


def test_media_token_ttl_is_provider_specific_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MESSENGER_MEDIA_TOKEN_MAX_AGE_SEC", "100")
    monkeypatch.setenv("MAX_MEDIA_TOKEN_MAX_AGE_SEC", "25")
    assert media_assets._token_max_age_sec("max") == 25
    assert media_assets._token_max_age_sec("vk") == 100

    monkeypatch.setenv("MAX_MEDIA_TOKEN_MAX_AGE_SEC", "broken")
    assert media_assets._token_max_age_sec("max") == media_assets._DEFAULT_TOKEN_MAX_AGE_SEC

    monkeypatch.setenv("MAX_MEDIA_TOKEN_MAX_AGE_SEC", str(10**12))
    assert media_assets._token_max_age_sec("max") == 365 * 24 * 60 * 60


def test_media_token_expiry_uses_issuance_time_not_last_use() -> None:
    old = (utc_now() - timedelta(seconds=61)).isoformat()
    fresh = (utc_now() - timedelta(seconds=5)).isoformat()

    assert media_assets._token_expired(old, max_age_sec=60) is True
    assert media_assets._token_expired(fresh, max_age_sec=60) is False
    assert media_assets._token_expired("not-a-date", max_age_sec=60) is True
    assert media_assets._token_expired(old, max_age_sec=0) is False


def test_empty_remote_media_token_is_rejected(tmp_path) -> None:
    source = tmp_path / "audio.mp3"
    source.write_bytes(b"audio")

    with pytest.raises(ValueError, match="remote media token is required"):
        media_assets.store_media_token("max", source, "", media_type="audio")


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["vk", "max"])
async def test_two_rejected_old_tokens_share_one_refresh(platform, monkeypatch, tmp_path, isolated_job_db):
    import asyncio
    from runtime.messenger_transport_errors import MessengerMediaTokenRejectedError
    from runtime.messenger_vk_sender import VkBotSender
    from runtime.messenger_max_sender import MaxBotSender

    source = tmp_path / "sample.ogg"
    source.write_bytes(b"synthetic")
    kind = "audio:audio_message" if platform == "vk" else "audio"
    media_assets.store_media_token(platform, source, "old-token", media_type=kind)
    refreshed = asyncio.Event()
    second_has_old = asyncio.Event()
    uploads = []
    sends = []

    async def ensure():
        async with media_assets.media_upload_lock(platform, source, media_type=kind):
            cached = await asyncio.to_thread(media_assets.get_cached_media_token, platform, source, media_type=kind)
            if cached:
                return cached.remote_token
            uploads.append("new-token")
            await asyncio.to_thread(media_assets.store_media_token, platform, source, "new-token", media_type=kind)
            refreshed.set()
            return "new-token"

    async def send(user, ref):
        sends.append((user, ref))
        if ref == "old-token":
            if user == "2":
                second_has_old.set()
                await refreshed.wait()
            else:
                await second_has_old.wait()
            raise MessengerMediaTokenRejectedError("synthetic rejected", code="test.rejected")
        return {"ok": True}

    if platform == "vk":
        async def fake_send(_self, user, _caption, *, attachment, **kwargs):
            return await send(user, attachment)
        monkeypatch.setattr(VkBotSender, "send_text", fake_send)
        sender = VkBotSender(token="fixture")
        results = await asyncio.wait_for(asyncio.gather(*(sender._send_with_attachment_recovery(
            user, source, caption="fixture", cache_media_type=kind, attachment_factory=ensure) for user in ("1", "2"))), 5)
    else:
        async def fake_ensure(_self, path, *, media_type):
            return await ensure()
        async def fake_send(_self, user, *, text, media_type, media_token, notify=None):
            return await send(user, media_token)
        monkeypatch.setattr(MaxBotSender, "_ensure_media_token", fake_ensure)
        monkeypatch.setattr(MaxBotSender, "_send_media_payload", fake_send)
        sender = MaxBotSender(token="fixture")
        results = await asyncio.wait_for(asyncio.gather(*(sender._send_media_file(
            user, source, media_type=kind, caption="fixture", notify=None) for user in ("1", "2"))), 5)
    assert results == [{"ok": True}, {"ok": True}]
    assert uploads == ["new-token"]
    assert sorted(sends) == [("1", "new-token"), ("1", "old-token"), ("2", "new-token"), ("2", "old-token")]
    assert media_assets.get_cached_media_token(platform, source, media_type=kind).remote_token == "new-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["vk", "max"])
async def test_native_cache_lookup_never_blocks_event_loop(platform, monkeypatch, tmp_path):
    import asyncio
    import threading
    from types import SimpleNamespace
    from runtime import messenger_vk_sender, messenger_max_sender
    main_thread = threading.get_ident()
    source = tmp_path / "sample.ogg"
    source.write_bytes(b"synthetic")
    observed = []
    def cache(*args, **kwargs):
        observed.append(threading.get_ident())
        return SimpleNamespace(remote_token="cached")
    if platform == "vk":
        monkeypatch.setattr(messenger_vk_sender, "get_cached_media_token", cache)
        result = await messenger_vk_sender.VkBotSender(token="fixture").prewarm_audio_file("1", source)
    else:
        monkeypatch.setattr(messenger_max_sender, "get_cached_media_token", cache)
        result = await messenger_max_sender.MaxBotSender(token="fixture").prewarm_audio_file(source, external_user_id="1")
    assert result == "cached" and observed and observed[0] != main_thread
