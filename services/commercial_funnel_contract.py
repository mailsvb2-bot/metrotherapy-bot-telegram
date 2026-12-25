from __future__ import annotations

"""Canonical event taxonomy for the commercial user journey.

This module is intentionally data-only: it defines which runtime telemetry names
belong to each commercial milestone. Analytics, payment-path reporting, and
large-table indexing import the same contract so they cannot silently drift into
three different definitions of the funnel.
"""

COMMERCIAL_STEP_EVENT_NAMES: dict[str, tuple[str, ...]] = {
    # ad_click_redirect is a confirmed entry-button action only when backed
    # by the measurement receipt. It is not a passive landing view.
    "landing": ("landing_view",),
    "cta": ("cta_click", "ad_click_redirect"),
    "messenger_choice": ("messenger_choice",),
    "start": ("start", "bot_start", "user_start", "funnel_start_command"),
    "demo_selected": ("funnel_demo_open", "funnel_demo_work", "funnel_demo_home"),
    "demo_delivered": ("demo_sent",),
    "demo_first_start": ("demo_first_start",),
    "demo_first_complete": ("demo_first_complete",),
    "demo_second_start": ("demo_second_start",),
    "demo_second_complete": ("demo_second_complete",),
    "demo": (
        "funnel_demo_open",
        "funnel_demo_work",
        "funnel_demo_home",
        "demo_sent",
    ),
    "listened": (
        "funnel_demo_ack",
        "audio_listened",
        "demo_ack",
    ),
    "offer": (
        "funnel_offer_shown",
        "view_tariffs",
        "sub_menu",
        "sub_menu_open",
    ),
    "subscription_select": ("subscription_select", "pay_selected"),
    "pay_click": (
        "funnel_offer_pay_clicked",
        "pay_selected",
        "payment_started",
    ),
    # ``checkout`` is deliberately stricter than ``pay_click``.  The canonical
    # payment_started event is emitted only after a provider adapter created a
    # payable invoice / confirmation surface.
    "checkout": ("payment_started",),
    "first_purchase": ("first_purchase",),
    "renewal": ("subscription_renewal",),
    "reactivation": ("subscription_reactivation",),
    "refund": ("payment_refund",),
    "payment_failed": ("payment_failed",),
    "payment_abandoned": ("payment_abandoned",),
    "subscription_cancel": ("subscription_cancel",),
    "subscription_expired": ("subscription_expired",),
    "referral_registration": ("referral_registration", "ref_joined"),
    "referral_purchase": ("referral_purchase",),
    "gift_purchase": ("gift_paid",),
    "program_start": ("program_start",),
    "program_complete": ("program_complete",),
    "paid_event": (
        "funnel_pay_success",
        "payment_success",
        "successful_payment",
        "invoice_paid",
        "sub_paid",
    ),
}

AD_PROVIDERS = frozenset({
    "yandex_direct", "vk_ads", "telegram_ads", "direct_placement",
    "organic", "referral", "unknown",
})
AD_PLACEMENTS = frozenset({
    "yandex_search", "yandex_network", "vk", "max", "telegram",
    "ok", "dzen", "external", "unknown",
})
DESTINATION_MESSENGERS = frozenset({"telegram", "vk", "max"})

GROUP_BY_DIMENSIONS = (
    "ad_provider", "ad_placement", "destination_messenger",
    "campaign_id", "creative_id", "plan_id",
)
# Compatibility names are aliases of the one owner, not parallel contracts.
COMMERCIAL_MESSENGERS = DESTINATION_MESSENGERS
COMMERCIAL_AD_PROVIDERS = AD_PROVIDERS
FUNNEL_DIMENSIONS = (*GROUP_BY_DIMENSIONS, "messenger", "payment_provider", "cohort_date")

# These events are useful for legacy campaign/funnel diagnostics and belong in
# the same selective large-table index, but they are not user milestones in the
# strict money chain.
COMMERCIAL_AUXILIARY_EVENT_NAMES: tuple[str, ...] = (
    "growth_direct_consent",
    "funnel_nudge_sent",
    "funnel_offer_sent",
    "funnel_deadline_sent",
    "funnel_lastcall_sent",
    "invoice_created",
)


def _ordered_unique(values: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for value in values if value))


COMMERCIAL_FUNNEL_EVENT_NAMES: tuple[str, ...] = _ordered_unique(
    [
        name
        for names in COMMERCIAL_STEP_EVENT_NAMES.values()
        for name in names
    ]
    + list(COMMERCIAL_AUXILIARY_EVENT_NAMES)
)

# Preserve the exact path vocabulary expected by the detailed per-payment admin
# report while sourcing it from this single contract.
PAYMENT_PATH_STEP_NAMES: dict[str, tuple[str, ...]] = {
    "start": COMMERCIAL_STEP_EVENT_NAMES["start"],
    "demo": COMMERCIAL_STEP_EVENT_NAMES["demo"],
    "listened": COMMERCIAL_STEP_EVENT_NAMES["listened"],
    "offer": COMMERCIAL_STEP_EVENT_NAMES["offer"],
    "pay_click": COMMERCIAL_STEP_EVENT_NAMES["pay_click"],
    "paid": COMMERCIAL_STEP_EVENT_NAMES["paid_event"],
}


__all__ = [
    "AD_PROVIDERS",
    "AD_PLACEMENTS",
    "DESTINATION_MESSENGERS",
    "GROUP_BY_DIMENSIONS",
    "COMMERCIAL_AUXILIARY_EVENT_NAMES",
    "COMMERCIAL_MESSENGERS",
    "COMMERCIAL_AD_PROVIDERS",
    "FUNNEL_DIMENSIONS",
    "COMMERCIAL_FUNNEL_EVENT_NAMES",
    "COMMERCIAL_STEP_EVENT_NAMES",
    "PAYMENT_PATH_STEP_NAMES",
]
