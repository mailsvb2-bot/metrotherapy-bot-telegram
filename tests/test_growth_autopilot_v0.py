from services.growth_autopilot_core import (
    build_growth_action_cards,
    diagnose_growth_snapshot,
    find_growth_action_card,
    format_growth_action_card,
    format_growth_action_inbox,
    format_growth_autopilot_report,
    parse_ad_spend_to_minor,
)


def test_parse_ad_spend_to_minor_keeps_legacy_human_labels():
    assert parse_ad_spend_to_minor("340rub") == 34000
    assert parse_ad_spend_to_minor("1 250 RUB") == 125000
    assert parse_ad_spend_to_minor("1.250 руб") == 125000
    assert parse_ad_spend_to_minor("") is None


def test_growth_autopilot_recommendations_are_read_only_and_guarded():
    snapshot = {
        "funnel": {
            "start_users": 180,
            "demo_sent_users": 97,
            "demo_ack_users": 61,
            "tariff_open_users": 10,
            "payment_started_users": 0,
            "paid_users": 0,
        },
        "payments": {"payments": 0, "revenue_minor": 0},
        "ad_links": {"links": 3, "with_spend": 1, "without_spend": 2},
        "access_alerts": {"count": 0},
        "data_quality": {"confidence": "medium"},
    }

    recs = diagnose_growth_snapshot(snapshot)

    assert any(r["kind"] == "creative_offer_mismatch" for r in recs)
    assert any(r["kind"] == "tariff_to_checkout_drop" for r in recs)
    assert any(r["kind"] == "data_quality" for r in recs)
    assert all(r["autopilot_can_apply_now"] is False for r in recs)
    assert all(r["apply_mode"] == "manual_review_required" for r in recs)
    raw = [r for r in recs if r["kind"] in {"creative_offer_mismatch", "tariff_to_checkout_drop"}]
    assert len(raw) == 2
    assert all(r["priority"] == "yellow" and r["confidence"] != "high" for r in raw)
    assert all(any("причина потери не доказаны" in evidence for evidence in r["evidence"]) for r in raw)


def test_growth_autopilot_separates_checkout_friction_from_offer_friction():
    snapshot = {
        "funnel": {
            "start_users": 100,
            "demo_sent_users": 80,
            "demo_ack_users": 40,
            "tariff_open_users": 12,
            "payment_started_users": 5,
            "paid_users": 0,
        },
        "payments": {"payments": 0, "revenue_minor": 0},
        "ad_links": {"links": 4, "with_spend": 4, "without_spend": 0},
        "access_alerts": {"count": 0},
        "data_quality": {"confidence": "high"},
    }

    recs = diagnose_growth_snapshot(snapshot)
    kinds = {r["kind"] for r in recs}

    assert "checkout_to_payment_drop" in kinds
    assert "tariff_to_checkout_drop" not in kinds
    checkout = next(r for r in recs if r["kind"] == "checkout_to_payment_drop")
    assert any("checkout_started: 5" in item for item in checkout["evidence"])
    assert "платёжный UX" in checkout["recommended_action"]


def test_growth_autopilot_report_surfaces_checkout_conversion():
    snapshot = {
        "period": "week",
        "autopilot_mode": "read_only_plan_only",
        "funnel": {
            "ad_clicks": 100,
            "start_users": 50,
            "demo_sent_users": 30,
            "demo_ack_users": 20,
            "tariff_open_users": 10,
            "payment_started_users": 4,
            "paid_users": 2,
            "click_to_start_pct": 50.0,
            "start_to_demo_pct": 60.0,
            "demo_to_ack_pct": 66.7,
            "ack_to_tariff_pct": 50.0,
            "start_to_paid_pct": 4.0,
        },
        "payments": {"payments": 2, "paid_users": 2, "revenue_minor": 839800},
        "ad_links": {"links": 2, "without_spend": 0, "spend_minor_low_confidence": 100000},
        "data_quality": {"confidence": "high", "gaps": []},
        "recommendations": [],
    }

    text = format_growth_autopilot_report(snapshot)

    assert "checkout начали: 4 (40.0% от тарифов)" in text
    assert "оплатили пользователей: 2 (50.0% от checkout" in text


def test_growth_autopilot_prioritizes_payment_access_guard():
    snapshot = {
        "funnel": {
            "start_users": 50,
            "demo_sent_users": 30,
            "demo_ack_users": 20,
            "tariff_open_users": 12,
            "payment_started_users": 7,
            "paid_users": 5,
        },
        "payments": {"payments": 5, "revenue_minor": 500000},
        "ad_links": {"links": 5, "with_spend": 5, "without_spend": 0},
        "access_alerts": {"count": 2},
        "data_quality": {"confidence": "high"},
    }

    recs = diagnose_growth_snapshot(snapshot)

    first = recs[0]
    assert first["priority"] == "red"
    assert first["kind"] == "payment_access_guard"
    assert "не масштабировать" in first["recommended_action"].lower()


def test_growth_action_inbox_keeps_manual_review_safety_contract():
    recs = [
        {
            "priority": "red",
            "kind": "payment_access_guard",
            "title": "Деньги есть, но доступ не найден",
            "evidence": ["alerts=2"],
            "recommended_action": "Проверить доступ вручную.",
            "confidence": "high",
            "risk": "high",
        }
    ]

    cards = build_growth_action_cards(recs)

    assert cards[0]["id"] == "ga:1:payment_access_guard"
    assert cards[0]["apply_mode"] == "manual_review_required"
    assert cards[0]["autopilot_can_apply_now"] is False
    assert find_growth_action_card(cards, "ga:1") == cards[0]
    assert find_growth_action_card(cards, "ga:1:payment_access_guard") == cards[0]


def test_growth_action_inbox_format_is_read_only():
    cards = build_growth_action_cards([
        {
            "priority": "yellow",
            "kind": "data_quality",
            "title": "Закрыть дыры в рекламной разметке",
            "evidence": ["без расхода: 2"],
            "recommended_action": "Внести расход вручную.",
            "confidence": "high",
            "risk": "low",
        }
    ])

    inbox_text = format_growth_action_inbox(cards, period="today")
    card_text = format_growth_action_card(cards[0], period="today")

    assert "Growth Action Inbox" in inbox_text
    assert "не меняют бюджеты" in inbox_text
    assert "manual_review_required" in card_text
    assert "autopilot_can_apply_now=False" in card_text


def test_aggregate_payment_observation_requires_clean_real_ruble_evidence():
    from services.growth_autopilot_core import money_rub_from_minor

    base = {
        "funnel": {"paid_users": 3},
        "payments": {"payments": 3, "paid_users": 3, "rub_paid_users": 3,
                     "revenue_minor": 300099, "evidence_available": True},
        "ad_links": {"links": 1, "without_spend": 0},
        "access_alerts": {"count": 0},
        "data_quality": {"confidence": "high"},
    }
    assert "observed_payments" in {r["kind"] for r in diagnose_growth_snapshot(base)}
    assert "scale_candidate" not in {r["kind"] for r in diagnose_growth_snapshot(base)}
    for override in ({"evidence_available": False}, {"rub_paid_users": 2}, {"unverified_count": 1}, {"refund_review_count": 1}):
        candidate = {**base, "payments": {**base["payments"], **override}}
        assert "observed_payments" not in {r["kind"] for r in diagnose_growth_snapshot(candidate)}
    assert money_rub_from_minor(300099) == "3000,99 ₽"
    assert money_rub_from_minor(300000) == "3000 ₽"


def test_optimization_cards_require_mature_same_receipt_campaign_evidence():
    weak = {"campaign":"landing", "creative":"first", "platform":"vk",
            "mature_choices":20, "mature_starts":3, "mature_paid":0}
    strong = {"campaign":"good", "creative":"second", "platform":"telegram",
              "mature_choices":20, "mature_starts":10, "mature_paid":3}
    recent = {**strong, "campaign":"too_recent", "mature_choices":0, "mature_starts":0, "mature_paid":0}
    snapshot = {"funnel":{"paid_users":100}, "payments":{"revenue_minor":200000,"evidence_available":True,"rub_paid_users":100},
                "ad_links":{"links":3}, "verified_acquisition":{"complete":True,"items":[weak,strong,recent]}}
    cards = diagnose_growth_snapshot(snapshot)
    assert any(c["kind"] == "verified_entry_drop" and "landing" in c["title"] for c in cards)
    assert any(c["kind"] == "verified_cost_review" and "good" in c["title"] for c in cards)
    assert not any("too_recent" in c["title"] or c["kind"] == "scale_candidate" or c["autopilot_can_apply_now"] for c in cards)
    snapshot["verified_acquisition"]["complete"] = False
    assert not any(c["kind"].startswith("verified_") for c in diagnose_growth_snapshot(snapshot))
    snapshot["verified_acquisition"]["complete"] = True
    snapshot["access_alerts"] = {"count":1}
    assert not any(c["kind"].startswith("verified_") or c["kind"]=="observed_payments" for c in diagnose_growth_snapshot(snapshot))


def test_growth_report_displays_verified_money_and_unknown_costs_without_mixing_stars():
    snapshot = {"period": "week", "payments": {"evidence_available": True, "commercial_economics": {
        "evidence_available": True, "currencies": {
            "RUB": {"gross_captured_minor": 125000, "confirmed_refund_minor": 25000,
                    "net_receipts_before_fees_minor": 100000, "purchase_kinds": {"first_purchase": 1}},
            "XTR": {"gross_captured_minor": 50, "confirmed_refund_minor": None,
                    "net_receipts_before_fees_minor": None, "purchase_kinds": {"repeat_package_purchase": 1}},
        }}}}
    text = format_growth_autopilot_report(snapshot)
    assert "RUB: получено 1250 ₽; возвраты 250 ₽; остаток до комиссий 1000 ₽" in text
    assert "XTR: получено 50 XTR; возвраты не подтверждено; остаток до комиссий не подтверждено" in text
    assert "прибыль, CAC и LTV: не подтверждены" in text


def test_budget_readiness_distinguishes_unknown_exhaustion_and_cash():
    from services.growth_autopilot_core import budget_admission_context, format_budget_admission_context
    budget = {"available": True, "policy": {"version":1,"currency":"RUB","weekly_limit_minor":500000,"emergency_stop":False},
              "confirmed_expenses_minor":100000,"active_commitments_minor":300000,"pending_reservations_minor":0,
              "observation_at":"2026-12-25T05:10:00+00:00","observation_scope":"CURRENT_BINDING","available_minor":100000,"needs_reduction":False,
              "active_reservations":0,"pending_without_reservation":0,"local_limits":{"generation":10000}}
    valid=budget_admission_context(budget)
    assert valid["state"]=="LOCAL_HEADROOM" and valid["available_minor"]==100000 and valid["generation_limit_minor"]==10000
    assert valid["autopilot_can_apply_now"] is False
    assert "Рекламный лимит не является балансом" in "\n".join(format_budget_admission_context(valid))
    for changes,state in (
        ({"policy":None},"POLICY_UNAVAILABLE"),
        ({"policy":{**budget["policy"],"emergency_stop":True}},"EMERGENCY_STOP"),
        ({"needs_reduction":True},"REDUCTION_NEEDED"),
        ({"pending_without_reservation":1},"RECONCILIATION_REQUIRED"),
        ({"confirmed_expenses_minor":None},"EVIDENCE_UNAVAILABLE"),
        ({"observation_scope":"CREDENTIAL_CHANGED"},"EVIDENCE_UNAVAILABLE"),
        ({"available_minor":1},"EVIDENCE_UNAVAILABLE"),
        ({"unverified_provider_sources":["vk_ads"]},"EVIDENCE_UNAVAILABLE"),
        ({"confirmed_expenses_minor":200000,"available_minor":0},"EXHAUSTED"),
    ):
        result=budget_admission_context({**budget,**changes})
        assert result["state"]==state and result["autopilot_can_apply_now"] is False
        if state!="EXHAUSTED":
            assert result["available_minor"] is None
        recs=diagnose_growth_snapshot({"budget_readiness":result})
        assert any(row["kind"]=="advertising_budget_guard" and row["autopilot_can_apply_now"] is False for row in recs)
