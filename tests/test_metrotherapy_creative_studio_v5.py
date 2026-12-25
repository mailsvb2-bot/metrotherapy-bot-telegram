from __future__ import annotations

import pytest

import services.metrotherapy_creative_studio as studio
from services.metrotherapy_creative_experiments import MarketingVariantPerformance, evaluate_marketing_experiment
from services.metrotherapy_creative_studio import (
    MetrotherapyBrandDNA,
    build_metrotherapy_studio_variants,
    poll_metrotherapy_studio_variant,
    submit_metrotherapy_studio_variant,
)
from services.visual_creative_gateway import VisualCreativeJob
from services.visual_creative_render_gateway import VisualRenderPack


def test_builds_three_stable_safe_staff_variants():
    first = build_metrotherapy_studio_variants("Тихий вечер после напряжённого дня")
    second = build_metrotherapy_studio_variants("Тихий вечер после напряжённого дня")
    assert first == second
    assert len(first) == 3
    assert len({item.variant_id for item in first}) == 3
    assert len({item.experiment_id for item in first}) == 1
    assert all(item.safety_score == 100 for item in first)
    assert all("do not depict a medical procedure" in item.brief.prompt.lower() for item in first)
    assert all("do not render readable promotional typography" in item.brief.prompt.lower() for item in first)


def test_risky_therapeutic_claim_fails_before_paid_submit(monkeypatch):
    variant = build_metrotherapy_studio_variants("100% вылечит тревогу")[0]
    assert variant.safety_score < 70
    called = False

    def fake_submit(*args, **kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(studio, "submit_visual", fake_submit)
    with pytest.raises(ValueError, match="unsafe_metrotherapy"):
        submit_metrotherapy_studio_variant(variant, staff_user_id=42)
    assert called is False


def test_submit_and_poll_keep_exact_staff_scope_and_stable_render_idempotency(monkeypatch):
    variant = build_metrotherapy_studio_variants("Городские огни и спокойный ритм")[0]
    calls = []

    def fake_submit(brief, *, scope_id, idempotency_key, wait_seconds=0):
        calls.append(("submit", scope_id, idempotency_key))
        return VisualCreativeJob("job1", "fake", scope_id, "image", "succeeded", asset_ready=True)

    def fake_render(job, *, formats, composition, idempotency_key):
        calls.append(("render", job.scope_id, idempotency_key))
        return VisualRenderPack("pack1", job.scope_id, job.id, "succeeded", "", ())

    def fake_poll(job_id, *, scope_id):
        calls.append(("poll", scope_id, job_id))
        return VisualCreativeJob(job_id, "fake", scope_id, "image", "succeeded", asset_ready=True)

    monkeypatch.setattr(studio, "submit_visual", fake_submit)
    monkeypatch.setattr(studio, "render_visual_pack", fake_render)
    monkeypatch.setattr(studio, "poll_visual", fake_poll)
    job, pack = submit_metrotherapy_studio_variant(variant, staff_user_id=42)
    assert job.scope_id == "staff:42"
    assert pack is not None
    assert calls[0][2] == f"metrotherapy:{variant.variant_id}:generate"
    assert calls[1][2] == f"metrotherapy:{variant.variant_id}:render"
    current, repack = poll_metrotherapy_studio_variant(job, variant, staff_user_id=42)
    assert current.scope_id == "staff:42"
    assert repack is not None
    with pytest.raises(ValueError, match="staff_scope_mismatch"):
        poll_metrotherapy_studio_variant(job, variant, staff_user_id=43)


def test_brand_colors_fail_closed():
    with pytest.raises(ValueError, match="brand_color"):
        MetrotherapyBrandDNA(primary_color="red").normalized()


def test_marketing_experiment_uses_only_observed_marketing_outcomes():
    result = evaluate_marketing_experiment(
        (
            MarketingVariantPerformance(
                "a", impressions=1000, clicks=80, opens=30, purchases=5, spend_micros=5_000_000
            ),
            MarketingVariantPerformance(
                "b", impressions=1000, clicks=70, opens=40, purchases=9, spend_micros=6_000_000
            ),
            MarketingVariantPerformance("tiny", impressions=20, clicks=15, opens=10, purchases=2),
        ),
        objective="purchase_rate",
        minimum_impressions=100,
    )
    assert result.leader == "b"
    assert result.winner is None
    assert "tiny" not in result.eligible
    assert result.reason == "observed_rate_leader_not_significant"


def test_english_coercive_or_cure_claim_is_blocked_before_provider(monkeypatch):
    variant = build_metrotherapy_studio_variants("Guaranteed cure through mind control", kind="image")[0]
    called = False

    def forbidden_submit(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("provider must not be called")

    monkeypatch.setattr(studio, "submit_visual", forbidden_submit)
    with pytest.raises(ValueError, match="unsafe_metrotherapy"):
        submit_metrotherapy_studio_variant(variant, staff_user_id=42)
    assert called is False


def test_country_route_is_bound_into_experiment_and_provider_brief():
    ru = build_metrotherapy_studio_variants("Тихий вечер", country_code="ru")[0]
    nl = build_metrotherapy_studio_variants("Тихий вечер", country_code="nl")[0]
    assert ru.experiment_id != nl.experiment_id
    assert ru.variant_id != nl.variant_id
    assert ru.brief.country_code == "RU"
    assert nl.brief.country_code == "NL"


def test_marketing_experiment_confirms_rate_winner_only_with_95_percent_separation():
    result = evaluate_marketing_experiment(
        (
            MarketingVariantPerformance("a", impressions=10000, clicks=1600, opens=900, purchases=500),
            MarketingVariantPerformance("b", impressions=10000, clicks=1000, opens=550, purchases=250),
        ),
        objective="purchase_rate",
    )
    assert result.leader == "a"
    assert result.winner == "a"
    assert result.reason == "statistically_supported_observed_rate"


def test_marketing_metrics_fail_closed_when_rate_would_exceed_one():
    with pytest.raises(ValueError, match="exceed_impressions"):
        MarketingVariantPerformance("bad", impressions=10, clicks=11, opens=2, purchases=3).normalized()


def test_marketing_metrics_do_not_invent_a_cross_channel_funnel():
    normalized = MarketingVariantPerformance(
        "email",
        impressions=100,
        clicks=10,
        opens=60,
        purchases=12,
    ).normalized()
    assert normalized.opens == 60
    assert normalized.clicks == 10
    assert normalized.purchases == 12


def test_variant_identity_binds_render_and_brand_spec():
    base = build_metrotherapy_studio_variants("Тихий вечер")[0]
    changed_cta = build_metrotherapy_studio_variants("Тихий вечер", cta="Записаться")[0]
    changed_format = build_metrotherapy_studio_variants("Тихий вечер", formats=("story",))[0]
    changed_brand = build_metrotherapy_studio_variants(
        "Тихий вечер",
        brand=MetrotherapyBrandDNA(accent_color="#112233"),
    )[0]
    assert len({base.variant_id, changed_cta.variant_id, changed_format.variant_id, changed_brand.variant_id}) == 4
    assert base.experiment_id == changed_cta.experiment_id == changed_format.experiment_id == changed_brand.experiment_id


def test_price_change_renders_a_new_pack_without_generating_a_new_visual(monkeypatch):
    from services.practice_package_prices import change_price, current_price

    package_id = "practice_start_7"
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.delenv("TELEGRAM_STARS_PRICE_PRACTICE_START_7", raising=False)
    concept = "Тихий вечер. Пакет за [[price:practice_start_7:rub]] или [[price:practice_start_7:xtr]]"
    old = studio.build_metrotherapy_studio_variants(concept)[0]
    assert change_price(package_id, expected=current_price(package_id), rub=3199, xtr=1900, changed_by=101)
    new = studio.build_metrotherapy_studio_variants(concept)[0]
    assert "2499 ₽ или 1500 XTR" in old.composition["body"]
    assert "3199 ₽ или 1900 XTR" in new.composition["body"]
    assert old.brief == new.brief and "3199" not in new.brief.prompt
    assert old.generation_id == new.generation_id
    assert old.variant_id != new.variant_id and old.experiment_id != new.experiment_id
    generation_keys, render_keys = [], []
    from types import SimpleNamespace
    def submit(*_args, **kwargs):
        generation_keys.append(kwargs["idempotency_key"])
        return SimpleNamespace(status="succeeded", asset_ready=True)
    def render(*_args, **kwargs):
        render_keys.append(kwargs["idempotency_key"])
        return None
    monkeypatch.setattr(studio, "submit_visual", submit)
    monkeypatch.setattr(studio, "render_visual_pack", render)
    for variant in (old, new):
        studio.submit_metrotherapy_studio_variant(variant, staff_user_id=101)
    assert generation_keys[0] == generation_keys[1]
    assert render_keys[0] != render_keys[1]


def test_hidden_or_malformed_price_references_are_rejected_before_rendering():
    for ref in ("[[price:practice_5:rub]]", "[[price:made_up:rub]]", "[[price:practice_start_7:usd]]",
                "[[price:practice_start_7:rub"):
        with pytest.raises(ValueError):
            studio.build_metrotherapy_studio_variants("Тихий вечер " + ref)


def test_funnel_copy_reads_current_package_price_without_rewriting_stored_template(monkeypatch, tmp_path):
    import sqlite3
    from contextlib import contextmanager
    from services import funnel_copies
    from services.practice_package_prices import change_price, current_price

    path = tmp_path / "copy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE funnel_copies (id INTEGER PRIMARY KEY, key TEXT, variant TEXT, text TEXT, created_by INTEGER, created_at TEXT, is_active INTEGER)")
    @contextmanager
    def connection():
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            yield conn
    monkeypatch.setattr(funnel_copies, "db", connection)
    template = "Стартовый пакет — [[price:practice_start_7:rub]]."
    funnel_copies.upsert_copy("offer", "A", template, created_by=7)
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    price = current_price("practice_start_7")
    assert funnel_copies.get_active_copy("offer", "A") == f"Стартовый пакет — {price.rub} ₽."
    assert change_price("practice_start_7", expected=price, rub=3199, xtr=price.xtr, changed_by=7)
    assert funnel_copies.get_active_copy("offer", "A") == "Стартовый пакет — 3199 ₽."
    assert funnel_copies.list_latest("offer")[0]["preview"] == template
    funnel_copies.upsert_copy("offer", "A", "Устаревший пакет [[price:practice_5:wrong]].", created_by=7)
    assert funnel_copies.get_active_copy("offer", "A") is None


def test_commercial_experiment_uses_receipt_denominators_not_impressions():
    a = MarketingVariantPerformance("a", messenger_choices=100, messenger_starts=80, first_purchases=8)
    b = MarketingVariantPerformance("b", messenger_choices=100, messenger_starts=40, first_purchases=12)
    start = evaluate_marketing_experiment((a, b), objective="messenger_start_rate", minimum_impressions=20)
    first = evaluate_marketing_experiment((a, b), objective="first_purchase_rate", minimum_impressions=20)
    assert start.values == {"a": .8, "b": .4} and start.leader == "a"
    assert first.values == {"a": .1, "b": .3} and first.leader == "b"
    assert start.winner is first.winner is None
    assert start.reason == "observed_commercial_leader_no_causal_or_budget_claim"
    unobserved = evaluate_marketing_experiment((MarketingVariantPerformance("x", impressions=100, purchases=10),),
                                               objective="first_purchase_rate", minimum_impressions=1)
    assert unobserved.values == {"x": None} and not unobserved.eligible


def test_commercial_financial_objectives_require_exact_rub_evidence_and_no_fake_winner():
    common = dict(messenger_choices=100, messenger_starts=80, first_purchases=10, financial_currency="RUB")
    a = MarketingVariantPerformance("a", **common, verified_ad_spend_minor=1000, verified_net_revenue_minor=5000,
                                    verified_contribution_after_ads_minor=-100)
    b = MarketingVariantPerformance("b", **common, verified_ad_spend_minor=3000, verified_net_revenue_minor=9000,
                                    verified_contribution_after_ads_minor=200)
    cac = evaluate_marketing_experiment((a, b), objective="cac", minimum_impressions=1)
    roas = evaluate_marketing_experiment((a, b), objective="roas", minimum_impressions=1)
    margin = evaluate_marketing_experiment((a, b), objective="contribution_after_ads", minimum_impressions=1)
    assert cac.values == {"a": 100.0, "b": 300.0} and cac.leader == "a"
    assert roas.values == {"a": 5.0, "b": 3.0} and roas.leader == "a"
    assert margin.values == {"a": -100.0, "b": 200.0} and margin.leader == "b"
    assert not any(result.winner for result in (cac, roas, margin))
    with pytest.raises(ValueError, match="currency"):
        MarketingVariantPerformance("x", financial_currency="XTR", verified_ad_spend_minor=1).normalized()
    with pytest.raises(ValueError, match="denominator"):
        MarketingVariantPerformance("x", messenger_choices=4, messenger_starts=5).normalized()


def test_campaign_creative_brief_reuses_studio_identity_without_spend_or_fake_experiment_assignment():
    variants = build_metrotherapy_studio_variants("Тихий вечер")
    brief = studio.build_campaign_creative_brief(variants, provider="vk_ads")
    assert brief["experiment_id"] == variants[0].experiment_id
    assert brief["control_variant_id"] == variants[0].variant_id
    assert brief["variant_ids"] == tuple(v.variant_id for v in variants)
    assert brief["objective"] == "first_purchase_rate"
    assert brief["generation_budget_minor"] == 0
    assert not any(brief[key] for key in ("generation_authorized", "assignment_confirmed", "publication_authorized"))
    with pytest.raises(ValueError):
        studio.build_campaign_creative_brief(variants, provider="invented")
