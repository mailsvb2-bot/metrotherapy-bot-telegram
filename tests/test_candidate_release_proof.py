from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from handlers import start
from scripts import mobile_live_journey
from services.messenger import release_probe, text_ui_router

SHA = "a" * 40
NONCE = "c" * 24
PAYLOAD = "release_probe_" + NONCE
MESSAGE = "/start " + PAYLOAD
PROOF = f"METRO_CANDIDATE_PROOF {NONCE} {SHA}"


@pytest.fixture
def isolated_stage(monkeypatch):
    monkeypatch.setenv("APP_ENV", "stage")
    monkeypatch.setenv("METRO_CANDIDATE_PROOF_ENABLED", "1")
    monkeypatch.setenv("METRO_CANDIDATE_PROOF_ACTORS", '{"telegram":["11"],"vk":["12"],"max":["13"]}')
    monkeypatch.setattr(release_probe, "BOOTED_RELEASE_SHA", SHA)


@pytest.mark.parametrize("platform,actor", [("telegram", 11), ("vk", "12"), ("max", 13)])
def test_stage_probe_requires_provider_actor_and_fresh_nonce(isolated_stage, platform, actor):
    assert release_probe.candidate_probe_response(PAYLOAD, platform=platform, external_user_id=actor) == PROOF
    assert release_probe.candidate_probe_response(PAYLOAD, platform=platform, external_user_id="999") is None
    assert release_probe.candidate_probe_response(PAYLOAD + "bad", platform=platform, external_user_id=actor) is None
    assert release_probe.candidate_probe_response(PAYLOAD, platform=platform, external_user_id=None) is None


@pytest.mark.parametrize("key,value", [("APP_ENV", "prod"), ("APP_ENV", "production"), ("APP_ENV", "dev"), ("METRO_CANDIDATE_PROOF_ENABLED", "0"), ("METRO_CANDIDATE_PROOF_ACTORS", '{"vk":["*"]}'), ("METRO_CANDIDATE_PROOF_ACTORS", '{"vk":[12]}'), ("METRO_CANDIDATE_PROOF_ACTORS", "not-json")])
def test_probe_inert_outside_explicitly_configured_stage(isolated_stage, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert release_probe.candidate_probe_response(PAYLOAD, platform="vk", external_user_id="12") is None


def test_unsealed_checkout_is_not_a_release(isolated_stage, monkeypatch):
    monkeypatch.setattr(release_probe, "BOOTED_RELEASE_SHA", None)
    assert release_probe.candidate_probe_response(PAYLOAD, platform="vk", external_user_id="12") is None


@pytest.mark.asyncio
async def test_telegram_proof_uses_real_start_handler_without_user_write(isolated_stage, monkeypatch):
    register = Mock(side_effect=AssertionError("probe must not use normal Telegram registration"))
    monkeypatch.setattr(start, "_register_user_entry_safe", register)
    answer = AsyncMock()
    await start.start_cmd(SimpleNamespace(text=MESSAGE, chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=11), answer=answer))
    answer.assert_awaited_once_with(PROOF)
    register.assert_not_called()


@pytest.mark.parametrize("platform,actor", [("vk", "12"), ("max", "13")])
def test_cross_messenger_probe_uses_existing_canonical_reply_route(isolated_stage, monkeypatch, platform, actor):
    registered = Mock(return_value=701)
    monkeypatch.setattr(text_ui_router, "_register", registered)
    user_id, replies = text_ui_router.handle_incoming_text(int(actor), platform=platform, external_user_id=actor, text=MESSAGE)
    assert user_id == 701
    assert len(replies) == 1 and replies[0].text == PROOF
    assert registered.call_args.kwargs["external_user_id"] == actor
    assert "payload" not in registered.call_args.kwargs


def test_mobile_candidate_rejects_unscoped_or_partial_run(monkeypatch):
    monkeypatch.setenv("METRO_LIVE_EXPECTED_SHA", SHA)
    monkeypatch.setenv("METRO_MOBILE_LIVE_CONFIG", "candidate.json")
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    cfg = {"environment": "isolated-candidate", "release_sha": SHA, "driver": "appium"}
    assert mobile_live_journey.expected_candidate_sha(cfg, True) == SHA
    for invalid, audio in [({}, True), ({**cfg, "release_sha": "b" * 40}, True), ({**cfg, "driver": "command"}, True), (cfg, False)]:
        with pytest.raises(RuntimeError, match="CANDIDATE_CONFIG_MISMATCH"):
            mobile_live_journey.expected_candidate_sha(invalid, audio)
    monkeypatch.delenv("METRO_MOBILE_LIVE_CONFIG")
    with pytest.raises(RuntimeError, match="CANDIDATE_CONFIG_MISMATCH"):
        mobile_live_journey.expected_candidate_sha(cfg, True)


def test_mobile_probe_does_not_accept_its_own_sent_text(monkeypatch):
    monkeypatch.setattr(mobile_live_journey.secrets, "token_hex", lambda length: NONCE)
    driver = SimpleNamespace(source=Mock(return_value="old chat"))
    send = Mock()
    wait = Mock()
    monkeypatch.setattr(mobile_live_journey, "_send_text", send)
    monkeypatch.setattr(mobile_live_journey, "_wait_new_fragment", wait)
    mobile_live_journey._prove_candidate_chat(driver, {}, "Android", SHA)
    send.assert_called_once_with(driver, {}, "Android", MESSAGE)
    wait.assert_called_once_with(driver, "old chat", (PROOF,), 45)
    assert PROOF not in MESSAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,actor", [("vk", "12"), ("max", "13")])
async def test_authenticated_candidate_webhook_durably_replies_to_same_actor(isolated_stage, monkeypatch, tmp_path, platform, actor):
    """Real inbound parsing, HMAC/secret admission, database and durable reply worker; provider transport stubbed."""
    import json

    from runtime import messenger_ingress_reliability as ingress
    from services.messenger import delivery_outbox

    monkeypatch.setenv("STORE_LOG_PATH", str(tmp_path / "store.log"))
    before_sent = delivery_outbox.outbox_snapshot()["sent"]
    monkeypatch.setattr(ingress.legacy.settings, "VK_SECRET", "fixture-vk-secret")
    monkeypatch.setattr(ingress.legacy.settings, "MAX_WEBHOOK_SECRET", "fixture-max-secret")
    if platform == "vk":
        payload = {"type": "message_new", "event_id": "candidate-event-vk", "secret": "fixture-vk-secret",
                   "object": {"message": {"id": 71, "from_id": int(actor), "peer_id": int(actor), "text": MESSAGE}}}
        headers = {}
        handler = ingress.vk_webhook
    else:
        payload = {"update_type": "message_created", "message": {"sender": {"user_id": int(actor)},
                   "body": {"mid": "candidate-event-max", "text": MESSAGE}}}
        headers = {"X-Max-Webhook-Secret": "fixture-max-secret"}
        handler = ingress.max_webhook
    request = SimpleNamespace(text=AsyncMock(return_value=json.dumps(payload)), headers=headers, query={})
    assert (await handler(request)).status == 200
    assert (await handler(request)).status == 200  # replay cannot create another reply
    item, = delivery_outbox.claim_due_deliveries(limit=5)
    assert item.platform == platform and item.external_user_id == actor
    delivered = AsyncMock()
    monkeypatch.setattr(delivery_outbox, "send_reply_bundle", delivered)
    await delivery_outbox._deliver_one(item)
    delivered.assert_awaited_once()
    assert delivered.call_args.args[0:2] == (platform, actor)
    reply, = delivered.call_args.args[3]
    assert reply.text == PROOF
    assert delivery_outbox.outbox_snapshot()["sent"] == before_sent + 1
    assert not delivery_outbox.claim_due_deliveries(limit=5)
