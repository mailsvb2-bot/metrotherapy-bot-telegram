from __future__ import annotations

import sqlite3
from services.db import schema as db_schema
from services.schema_core import ensure_prod_tables
from services.migrations.price_rub_migration_v1 import apply as _apply_price
from services.migrations.scheduled_jobs_to_jobs_v1 import apply as _apply_sched
from services.migrations.jobs_job_key_unique_v2 import apply as _apply_jobs_job_key_unique_v2
from services.migrations.events_decision_tracking_v1 import apply as _apply_events
from services.migrations.payments_decision_attribution_v1 import apply as _apply_pay_decision
from services.migrations.user_channel_routing_v1 import apply as _apply_channel_routing
from services.migrations.user_channel_bridge_and_audio_progress_v1 import apply as _apply_channel_bridge_audio
from services.migrations.account_identity_v1 import apply as _apply_account_identity_v1
from services.migrations.user_audio_access_tokens_v1 import apply as _apply_audio_access_tokens
from services.migrations.user_privacy_export_tokens_v1 import apply as _apply_privacy_export_tokens
from services.migrations.user_audio_progress_state_v2 import apply as _apply_audio_progress_state_v2
from services.migrations.user_messenger_runtime_v3 import apply as _apply_messenger_runtime_v3
from services.migrations.messenger_delivery_outbox_v1 import apply as _apply_messenger_delivery_outbox_v1
from services.migrations.messenger_delivery_reply_progress_v2 import apply as _apply_messenger_delivery_reply_progress_v2
from services.migrations.user_audio_timeline_v4 import apply as _apply_audio_timeline_v4
from services.migrations.messenger_media_assets_v5 import apply as _apply_messenger_media_assets_v5
from services.migrations.messenger_media_assets_v6 import apply as _apply_messenger_media_assets_v6
from services.migrations.messenger_media_assets_mtime_double_v7 import apply as _apply_messenger_media_assets_mtime_double_v7
from services.migrations.user_delivery_preferences_v6 import apply as _apply_delivery_preferences_v6
from services.migrations.admin_ad_links_v1 import apply as _apply_admin_ad_links_v1
from services.migrations.admin_ad_links_provider_scope_v2 import apply as _apply_admin_ad_links_provider_scope_v2
from services.migrations.admin_ad_links_dimensions_v3 import apply as _apply_admin_ad_links_dimensions_v3
from services.migrations.admin_ad_links_request_v4 import apply as _apply_admin_ad_links_request_v4
from services.migrations.growth_measurement_cohort_v1 import apply as _apply_growth_measurement_cohort_v1
from services.migrations.growth_measurement_ticket_v1 import apply as _apply_growth_measurement_ticket_v1
from services.migrations.growth_conversion_outbox_v1 import apply as _apply_growth_conversion_outbox_v1
from services.migrations.growth_conversion_bridge_state_v2 import apply as _apply_growth_conversion_bridge_state_v2
from services.migrations.growth_conversion_bridge_event_marker_v3 import apply as _apply_growth_conversion_bridge_event_marker_v3
from services.migrations.growth_apply_gateway_v3 import apply as _apply_growth_apply_gateway_v3
from services.migrations.growth_apply_review_confirmations_v4 import apply as _apply_growth_apply_review_confirmations_v4
from services.migrations.growth_apply_execution_v1 import apply as _apply_growth_apply_execution_v1
from services.migrations.growth_budget_reservations_v1 import apply as _apply_growth_budget_reservations_v1
from services.migrations.growth_budget_weekly_v2 import apply as _apply_growth_budget_weekly_v2
from services.migrations.growth_budget_observation_identity_v1 import apply as _apply_growth_budget_observation_identity_v1
from services.migrations.growth_funding_requests_v1 import apply as _apply_growth_funding_requests_v1
from services.migrations.growth_funding_planning_intent_v1 import apply as _apply_growth_funding_planning_intent_v1
from services.migrations.growth_funding_warning_policy_v1 import apply as _apply_growth_funding_warning_policy_v1
from services.migrations.growth_funding_notification_preference_v1 import apply as _apply_growth_funding_notification_preference_v1
from services.migrations.messenger_funding_warning_delivery_v1 import apply as _apply_messenger_funding_warning_delivery_v1
from services.migrations.growth_budget_notifications_v1 import apply as _apply_growth_budget_notifications_v1
from services.migrations.growth_budget_limits_v3 import apply as _apply_growth_budget_limits_v3
from services.migrations.growth_direct_balance_observation_v1 import apply as _apply_growth_direct_balance_observation_v1
from services.migrations.growth_moderation_history_indexes_v1 import apply as _apply_growth_moderation_history_indexes_v1
from services.migrations.sales_desk_v5 import apply as _apply_sales_desk_v5
from services.migrations.sales_desk_revenue_v6 import apply as _apply_sales_desk_revenue_v6
from services.migrations.practice_token_economy_v1 import apply as _apply_practice_token_economy_v1
from services.migrations.practice_token_audit_v2 import apply as _apply_practice_token_audit_v2
from services.migrations.practice_token_lots_v4 import apply as _apply_practice_token_lots_v4
from services.migrations.practice_reward_grants_v1 import apply as _apply_practice_reward_grants_v1
from services.migrations.practice_journey_consistency_v3 import apply as _apply_practice_journey_consistency_v3
from services.migrations.premium_entitlements_v1 import apply as _apply_premium_entitlements_v1
from services.migrations.premium_delivery_claim_v2 import apply as _apply_premium_delivery_claim_v2
from services.migrations.gift_claims_v1 import apply as _apply_gift_claims_v1
from services.migrations.gift_claims_recipient_hint_v2 import apply as _apply_gift_claims_recipient_hint_v2
from services.migrations.telegram_stars_refunds_v1 import apply as _apply_telegram_stars_refunds_v1
from services.migrations.stars_unbound_receipts_v1 import apply as _apply_stars_unbound_receipts_v1
from services.migrations.yookassa_checkout_quotes_v1 import apply as _apply_yookassa_checkout_quotes_v1
from services.migrations.practice_package_prices_v1 import apply as _apply_practice_package_prices_v1
from services.migrations.yookassa_refunds_v1 import apply as _apply_yookassa_refunds_v1
from services.migrations.payment_reconciliation_retry_v1 import apply as _apply_payment_reconciliation_retry_v1
from services.migrations.postgres_identity_bigint_v1 import apply as _apply_postgres_identity_bigint_v1
from services.migrations.postgres_account_width_v1 import apply as _apply_postgres_account_width_v1
from services.migrations.postgres_referral_identity_width_v1 import apply as _apply_postgres_referral_identity_width_v1
from services.migrations.postgres_growth_identity_width_v1 import apply as _apply_postgres_growth_identity_width_v1
from services.migrations.postgres_legacy_gift_identity_width_v1 import apply as _apply_postgres_legacy_gift_identity_width_v1


def apply_all_migrations(conn: sqlite3.Connection) -> None:
    """Apply repo migrations safely even on a fresh/empty SQLite file."""

    db_schema.create_or_update_tables(conn)
    ensure_prod_tables(conn)
    _apply_sched(conn)
    _apply_jobs_job_key_unique_v2(conn)
    _apply_events(conn)
    _apply_pay_decision(conn)
    _apply_channel_routing(conn)
    _apply_channel_bridge_audio(conn)
    _apply_account_identity_v1(conn)
    _apply_audio_access_tokens(conn)
    _apply_privacy_export_tokens(conn)
    _apply_audio_progress_state_v2(conn)
    _apply_messenger_runtime_v3(conn)
    _apply_messenger_delivery_outbox_v1(conn)
    _apply_messenger_delivery_reply_progress_v2(conn)
    _apply_audio_timeline_v4(conn)
    _apply_messenger_media_assets_v5(conn)
    _apply_messenger_media_assets_v6(conn)
    _apply_messenger_media_assets_mtime_double_v7(conn)
    _apply_delivery_preferences_v6(conn)
    _apply_admin_ad_links_v1(conn)
    _apply_admin_ad_links_provider_scope_v2(conn)
    _apply_admin_ad_links_dimensions_v3(conn)
    _apply_admin_ad_links_request_v4(conn)
    _apply_growth_conversion_outbox_v1(conn)
    _apply_growth_measurement_ticket_v1(conn)
    _apply_growth_measurement_cohort_v1(conn)
    _apply_growth_conversion_bridge_state_v2(conn)
    _apply_growth_conversion_bridge_event_marker_v3(conn)
    _apply_growth_apply_gateway_v3(conn)
    _apply_growth_apply_review_confirmations_v4(conn)
    _apply_growth_apply_execution_v1(conn)
    _apply_growth_moderation_history_indexes_v1(conn)
    _apply_sales_desk_v5(conn)
    _apply_sales_desk_revenue_v6(conn)
    _apply_practice_token_economy_v1(conn)
    _apply_practice_token_audit_v2(conn)
    _apply_practice_token_lots_v4(conn)
    _apply_practice_reward_grants_v1(conn)
    _apply_practice_journey_consistency_v3(conn)
    _apply_premium_entitlements_v1(conn)
    _apply_gift_claims_v1(conn)
    _apply_gift_claims_recipient_hint_v2(conn)
    _apply_telegram_stars_refunds_v1(conn)
    _apply_yookassa_refunds_v1(conn)
    _apply_yookassa_checkout_quotes_v1(conn)
    _apply_practice_package_prices_v1(conn)
    _apply_payment_reconciliation_retry_v1(conn)
    _apply_postgres_identity_bigint_v1(conn)
    _apply_postgres_account_width_v1(conn)
    _apply_postgres_referral_identity_width_v1(conn)
    _apply_postgres_growth_identity_width_v1(conn)
    _apply_postgres_legacy_gift_identity_width_v1(conn)
    _apply_growth_budget_reservations_v1(conn)
    _apply_growth_budget_weekly_v2(conn)
    _apply_growth_budget_observation_identity_v1(conn)
    _apply_growth_funding_requests_v1(conn)
    _apply_growth_budget_limits_v3(conn)
    _apply_growth_direct_balance_observation_v1(conn)
    _apply_growth_funding_planning_intent_v1(conn)
    _apply_growth_funding_warning_policy_v1(conn)
    _apply_growth_funding_notification_preference_v1(conn)
    _apply_messenger_funding_warning_delivery_v1(conn)
    _apply_growth_budget_notifications_v1(conn)
    _apply_price(conn)
    # Reader-first ownership contract; no linked invoice emission is enabled.
    _apply_stars_unbound_receipts_v1(conn)
    _apply_premium_delivery_claim_v2(conn)
