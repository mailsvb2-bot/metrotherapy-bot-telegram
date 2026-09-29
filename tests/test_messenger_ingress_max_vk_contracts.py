from __future__ import annotations

from runtime.messenger_ingress import _entry_start_text
from runtime.messenger_payloads import normalise_messenger_text


def test_vk_score_one_two_are_not_re_normalized_to_demo_routes_at_ingress() -> None:
    # The plain normalizer must keep legacy demo aliases for menu text.
    assert normalise_messenger_text("1") == "demo_work"
    assert normalise_messenger_text("2") == "demo_home"

    # The ingress layer receives already extracted VK text. Re-normalizing here
    # would convert pending score buttons 1/2 back into demo route selection.
    assert _entry_start_text("1") == "1"
    assert _entry_start_text("2") == "2"


def test_max_vk_start_payloads_are_routed_to_common_start_entrypoint() -> None:
    assert _entry_start_text("start bridge_abc") == "/start bridge_abc"
    assert _entry_start_text("/start ref_123") == "/start ref_123"
    assert _entry_start_text("bridge_token") == "/start bridge_token"
    assert _entry_start_text("ref_777") == "/start ref_777"
    assert _entry_start_text("gift_code") == "/start gift_code"


def test_non_entry_text_is_preserved_for_text_ui() -> None:
    assert _entry_start_text("pay") == "pay"
    assert _entry_start_text("+1") == "+1"
    assert _entry_start_text("weather") == "weather"



def test_demo_prewarm_scheduler_only_triggers_for_demo_actions(monkeypatch) -> None:
    from runtime import messenger_ingress as ingress

    created: list[tuple[object, str | None]] = []

    class FakeTM:
        def create(self, coro, *, name=None):
            created.append((coro, name))
            coro.close()
            return None

    monkeypatch.setattr(ingress, "tm", lambda: FakeTM())

    ingress._schedule_demo_prewarm(
        platform="vk",
        external_user_id="42",
        normalized_text="demo_work",
    )
    ingress._schedule_demo_prewarm(
        platform="max",
        external_user_id="99",
        normalized_text="demo_home",
    )
    ingress._schedule_demo_prewarm(
        platform="vk",
        external_user_id="42",
        normalized_text="pay",
    )

    assert [name for _, name in created] == [
        "vk-demo-prewarm-demo_work",
        "max-demo-prewarm-demo_home",
    ]
