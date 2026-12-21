import pytest

from runtime.messenger_senders import VkBotSender, provider_delivery_scope


@pytest.mark.asyncio
async def test_vk_random_ids_are_stable_per_durable_delivery(monkeypatch):
    calls: list[int] = []

    async def fake_vk_method(self, method, params):
        assert method == "messages.send"
        calls.append(int(params["random_id"]))
        return {"response": len(calls)}

    monkeypatch.setattr(VkBotSender, "_vk_method", fake_vk_method)

    with provider_delivery_scope("vk:event-100"):
        sender = VkBotSender(token="test")
        await sender.send_text("42", "one")
        await sender.send_text("42", "two")
    first_attempt = list(calls)

    calls.clear()
    with provider_delivery_scope("vk:event-100"):
        sender = VkBotSender(token="test")
        await sender.send_text("42", "one")
        await sender.send_text("42", "two")
    second_attempt = list(calls)

    assert first_attempt == second_attempt
    assert first_attempt[0] != first_attempt[1]
    assert all(0 < value <= 2_147_483_647 for value in first_attempt)


@pytest.mark.asyncio
async def test_different_outbox_events_get_different_vk_random_ids(monkeypatch):
    calls: list[int] = []

    async def fake_vk_method(self, method, params):
        calls.append(int(params["random_id"]))
        return {"response": 1}

    monkeypatch.setattr(VkBotSender, "_vk_method", fake_vk_method)

    with provider_delivery_scope("vk:event-a"):
        await VkBotSender(token="test").send_text("42", "same")
    with provider_delivery_scope("vk:event-b"):
        await VkBotSender(token="test").send_text("42", "same")

    assert calls[0] != calls[1]


@pytest.mark.asyncio
async def test_vk_refreshed_attachment_keeps_delivery_identity_and_next_reply(monkeypatch, tmp_path):
    from runtime.messenger_transport_errors import MessengerMediaTokenRejectedError

    attempts: list[tuple[str | None, int]] = []

    async def fake_vk_method(self, method, params):
        assert method == "messages.send"
        attachment = params.get("attachment")
        attempts.append((attachment, params["random_id"]))
        if attachment == "doc-cached":
            raise MessengerMediaTokenRejectedError("stale attachment", code="vk.messages.send.attachment_rejected")
        return {"response": 1}

    monkeypatch.setattr(VkBotSender, "_vk_method", fake_vk_method)
    monkeypatch.setattr("runtime.messenger_vk_sender.invalidate_media_token", lambda *_args, **_kwargs: True)
    sender = VkBotSender(token="test")

    async def sequence(*attachments: str) -> None:
        tokens = iter(attachments)

        async def attachment_factory():
            return next(tokens)

        with provider_delivery_scope("vk:delivery-with-media"):
            await sender._send_with_attachment_recovery(
                "42",
                tmp_path / "demo.ogg",
                caption="Demo",
                cache_media_type="audio:audio_message",
                attachment_factory=attachment_factory,
            )
            await sender.send_text("42", "Оценка после практики")

    await sequence("doc-cached", "doc-fresh")
    await sequence("doc-fresh")
    assert len(attempts) == 5
    audio_id = attempts[0][1]
    follow_up_id = attempts[2][1]
    assert audio_id != follow_up_id
    assert attempts == [
        ("doc-cached", audio_id),
        ("doc-fresh", audio_id),
        (None, follow_up_id),
        ("doc-fresh", audio_id),
        (None, follow_up_id),
    ]
