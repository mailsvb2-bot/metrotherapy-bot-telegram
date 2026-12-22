from __future__ import annotations

from pathlib import Path

import pytest

from runtime import messenger_demo_prewarm as prewarm


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "action", "kind"),
    (("vk", "demo_work", "work"), ("max", "demo_home", "home")),
)
async def test_selected_demo_prewarm_uses_provider_cache_without_send(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    platform: str,
    action: str,
    kind: str,
) -> None:
    source = tmp_path / f"{kind}.ogg"
    source.write_bytes(b"demo-audio")
    calls: list[tuple[str, tuple[object, ...]]] = []

    monkeypatch.setattr(prewarm, "pick_demo_file", lambda selected: source if selected == kind else None)
    monkeypatch.setattr(prewarm, "ensure_vk_opus_file", lambda path: Path(path))
    monkeypatch.setattr(prewarm, "ensure_max_opus_file", lambda path: Path(path))

    class FakeVk:
        async def prewarm_audio_file(self, external_user_id: str, file_path: Path) -> str:
            calls.append(("vk", (external_user_id, file_path)))
            return "vk-token"

    class FakeMax:
        async def prewarm_audio_file(self, file_path: Path, *, external_user_id: str | None = None) -> str:
            calls.append(("max", (external_user_id, file_path)))
            return "max-token"

    monkeypatch.setattr(prewarm, "VkBotSender", FakeVk)
    monkeypatch.setattr(prewarm, "MaxBotSender", FakeMax)

    ok = await prewarm.prewarm_selected_demo_media(
        platform=platform,
        external_user_id="peer-42",
        action=action,
    )

    assert ok is True
    assert len(calls) == 1
    assert calls[0][0] == platform
    assert source in calls[0][1]


@pytest.mark.asyncio
async def test_demo_prewarm_failure_is_best_effort(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "work.ogg"
    source.write_bytes(b"demo-audio")
    monkeypatch.setattr(prewarm, "pick_demo_file", lambda _kind: source)
    monkeypatch.setattr(prewarm, "ensure_vk_opus_file", lambda path: Path(path))

    class FailingVk:
        async def prewarm_audio_file(self, external_user_id: str, file_path: Path) -> str:
            raise RuntimeError("provider unavailable")

    monkeypatch.setattr(prewarm, "VkBotSender", FailingVk)

    ok = await prewarm.prewarm_selected_demo_media(
        platform="vk",
        external_user_id="peer-42",
        action="demo_work",
    )

    assert ok is False
    assert prewarm._INFLIGHT == set()


@pytest.mark.asyncio
async def test_demo_prewarm_ignores_non_demo_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fail_pick(_kind: str):
        nonlocal called
        called = True
        raise AssertionError("non-demo action must not touch catalog")

    monkeypatch.setattr(prewarm, "pick_demo_file", fail_pick)

    assert await prewarm.prewarm_selected_demo_media(
        platform="vk",
        external_user_id="peer-42",
        action="pay",
    ) is False
    assert called is False
