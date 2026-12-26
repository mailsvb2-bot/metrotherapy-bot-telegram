"""Commercial goal inventory. A goal name is NOT authorization to send an event.

The service's user and payment context is sensitive, regardless of the event's
name. The local measurement receipt is not a third-party consent receipt. This
contract deliberately admits *no* user-level provider delivery.
"""

from __future__ import annotations

from typing import Any

METRIKA_GOAL_MAPPING = {
    "cta_click": "cta_click",
    "pricing_view": "pricing_view",
    "messenger_choice": "messenger_click",
}
MESSENGER_CLICK_GOALS = {
    "telegram": "telegram_click",
    "vk": "vk_click",
    "max": "max_click",
}
CANDIDATE_OFFLINE_GOALS = frozenset({
    "bot_start", "first_purchase", "payment_success", "subscription_renewal",
    "telegram_start", "vk_start", "max_start",
    "telegram_purchase", "vk_purchase", "max_purchase",
})
INTERNAL_ONLY_EVENTS = frozenset({
    "demo_ack", "audio_listened", "demo_first_start", "demo_second_start",
    "demo_first_complete", "demo_second_complete", "program_start", "program_complete", "mood_score",
})
DELIVERY_STATUSES = frozenset({
    "blocked", "pending", "dispatching", "submitted", "confirmed",
    "retry_wait", "rejected", "unknown", "cancelled",
})

# Only an inventory of possible site-side goals. No goal creation or site-side
# reachGoal is performed by this module.
SITE_GOALS = tuple(dict.fromkeys((*METRIKA_GOAL_MAPPING.values(), *MESSENGER_CLICK_GOALS.values())))
# Explicit owner-only authorization is deliberately narrower than any future
# expansion of the ordinary site goal catalog. New codes need separate review.
OWNER_CONFIRMABLE_SITE_GOALS = frozenset({
    "cta_click", "pricing_view", "messenger_click", "telegram_click", "vk_click", "max_click",
})


def external_delivery_policy(conversion_type: Any, provider: Any) -> tuple[str, str]:
    """Fail closed even if flags/receipt claim consent. No identifier leaves the bot."""
    if provider not in {"yandex_metrika", "yandex_direct", "vk_ads"}:
        return "blocked", "unsupported_external_provider"
    if conversion_type in INTERNAL_ONLY_EVENTS:
        return "blocked", "internal_only_sensitive_event"
    return "blocked", "third_party_measurement_legal_and_privacy_review_required"


def desired_site_goals() -> tuple[dict[str, Any], ...]:
    """Official Metrika action-goal shape, used only to compare readback."""
    return tuple({"name": code, "type": "action", "conditions": [{"type": "exact", "url": code}]}
                 for code in SITE_GOALS)
