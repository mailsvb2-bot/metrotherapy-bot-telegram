from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime.messenger_vk_sender import VkBotSender
from services.messenger import max_audio
from services.messenger.media_assets import media_upload_lock


@pytest.mark.asyncio
async def test_vk_prewarm_and_request_share_one_upload(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "demo.ogg"
    source.write_bytes(b"synthetic audio")
    begun = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def vk_method(self, method, params):
        calls.append(method)
        if method == "docs.getMessagesUploadServer":
            begun.set()
            await release.wait()
            return {"response": {"upload_url": "https://example.invalid/upload"}}
        if method == "docs.save":
            return {"response": {"audio_message": {"owner_id": -10, "id": 20}}}
        assert method == "messages.send"
        assert params["attachment"] == "doc-10_20"
        return {"response": 1}

    monkeypatch.setattr(VkBotSender, "_vk_method", vk_method)
    monkeypatch.setattr("runtime.messenger_vk_sender.multipart_upload", lambda *args, **kwargs: {"file": "synthetic"})
    monkeypatch.setattr("runtime.messenger_vk_sender.require_candidate_actor", lambda *args: None)

    async def send():
        await begun.wait()
        return await VkBotSender(token="test").send_audio_file("42", source, caption="Practice")

    async def allow_upload():
        await begun.wait()
        await asyncio.sleep(0)
        release.set()

    result, _, _ = await asyncio.wait_for(asyncio.gather(
        VkBotSender(token="test").prewarm_audio_file("42", source),
        send(),
        allow_upload(),
    ), timeout=3)
    assert result == "doc-10_20"
    assert calls.count("docs.getMessagesUploadServer") == 1
    assert calls.count("docs.save") == 1
    assert calls.count("messages.send") == 1


@pytest.mark.asyncio
async def test_failed_upload_releases_lock_and_unrelated_assets_do_not_wait(tmp_path: Path) -> None:
    path = tmp_path / "one"
    other = tmp_path / "two"
    started = asyncio.Event()
    release = asyncio.Event()
    done = asyncio.Event()

    async def first():
        async with media_upload_lock("vk", path, media_type="audio"):
            started.set()
            await release.wait()
            raise ValueError("synthetic failed upload")

    async def second():
        await started.wait()
        async with media_upload_lock("vk", other, media_type="audio"):
            done.set()
        release.set()
        async with media_upload_lock("vk", path, media_type="audio"):
            assert done.is_set()

    results = await asyncio.wait_for(asyncio.gather(first(), second(), return_exceptions=True), timeout=3)
    assert isinstance(results[0], ValueError)
    assert results[1] is None


@pytest.mark.parametrize("platform, source_suffix", [("vk", ".mp3"), ("max", ".opus")])
@pytest.mark.asyncio
async def test_concurrent_conversion_prewarms_one_deterministic_artifact(monkeypatch, tmp_path, platform, source_suffix):
    source = tmp_path / ("audio" + source_suffix)
    source.write_bytes(b"synthetic audio")
    monkeypatch.setenv("VK_OPUS_CACHE_DIR", str(tmp_path / "vk"))
    monkeypatch.setenv("MAX_MP3_CACHE_DIR", str(tmp_path / "max"))
    monkeypatch.setattr(max_audio, "_ffmpeg_bin", lambda _platform: "ffmpeg")
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        entered.set()
        assert release.wait(2)
        Path(cmd[-1]).write_bytes(b"encoded")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(max_audio.subprocess, "run", fake_run)
    prepare = max_audio.ensure_vk_opus_file if platform == "vk" else max_audio.ensure_max_opus_file

    async def second():
        assert await asyncio.to_thread(entered.wait, 2)
        return await asyncio.to_thread(prepare, source)

    async def unblock():
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.sleep(0.03)
        release.set()

    one, two, _ = await asyncio.wait_for(asyncio.gather(asyncio.to_thread(prepare, source), second(), unblock()), timeout=3)
    assert one == two
    assert one.read_bytes() == b"encoded"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_max_prewarm_and_request_share_one_upload(monkeypatch, tmp_path):
    from runtime.messenger_max_sender import MaxBotSender

    source = tmp_path / "demo.mp3"
    source.write_bytes(b"synthetic audio")
    begun = threading.Event()
    release = threading.Event()
    calls = []

    def request(url, **kwargs):
        if "/uploads?" in url:
            calls.append("upload")
            begun.set()
            assert release.wait(2)
            return {"url": "https://example.invalid/upload", "token": "synthetic-token"}
        calls.append("send")
        assert kwargs["payload"]["attachments"][0]["payload"]["token"] == "synthetic-token"
        return {"message": {"ok": True}}

    monkeypatch.setattr("runtime.messenger_max_sender.json_request", request)
    monkeypatch.setattr("runtime.messenger_max_sender.multipart_upload", lambda *args, **kwargs: {"token": "synthetic-token"})
    monkeypatch.setattr("runtime.messenger_max_sender.require_candidate_actor", lambda *args: None)

    async def send():
        assert await asyncio.to_thread(begun.wait, 2)
        return await MaxBotSender(token="test").send_audio_file("42", source, caption="Practice")

    async def unblock():
        assert await asyncio.to_thread(begun.wait, 2)
        await asyncio.sleep(0.03)
        release.set()

    result, sent, _ = await asyncio.wait_for(asyncio.gather(
        MaxBotSender(token="test").prewarm_audio_file(source),
        send(),
        unblock(),
    ), timeout=3)
    assert result == "synthetic-token"
    assert sent == {"ok": True}
    assert calls == ["upload", "send"]
