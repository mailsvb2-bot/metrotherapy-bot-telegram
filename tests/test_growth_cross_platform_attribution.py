from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services import growth_creative_diagnostics as diagnostics
from services.acquisition_attribution import registered_acquisition_dimensions
from services.admin_ad_links import create_ad_link, resolve_ad_link_payload
from services.commercial_funnel_contract import AD_PROVIDERS, AD_PLACEMENTS, DESTINATION_MESSENGERS, GROUP_BY_DIMENSIONS
from services.growth_click_tracking import issue_measurement_ticket, redeem_measurement_ticket
from services.db import db


def _evidence(meta, *, index=1, paid=True):
    return {"correlation_id": "growth-measurement:" + f"{index:064x}",
            "meta": {**meta, "measurement_scope": "first_party_link_v2"},
            "created_at": "2099-12-01T10:00:00+00:00",
            "starts": 1, "demo_ack": 1, "tariff_open": 1,
            "paid_yookassa": int(paid), "paid_stars": 0, "withdrawn": 0}


def test_dimensions_contract_and_independent_registered_link():
    assert "direct_placement" in AD_PROVIDERS and "max" in AD_PLACEMENTS
    assert DESTINATION_MESSENGERS == {"max", "vk", "telegram"}
    assert GROUP_BY_DIMENSIONS == ("ad_provider","ad_placement","destination_messenger","campaign_id","creative_id","plan_id")
    link = create_ad_link("yandex_direct", dimensions={"ad_placement":"max", "campaign_id":"42", "creative_id":"7"})
    meta = resolve_ad_link_payload(link["payload"])
    assert meta["ad_provider"] == "yandex_direct" and meta["ad_placement"] == "max"
    assert "destination_messenger" not in meta
    token = issue_measurement_ticket(link["payload"], platform="vk", now_epoch=1000)
    assert redeem_measurement_ticket(881273991, platform="vk", token=token, now_epoch=1001)
    import json
    with db() as conn:
        row = conn.execute("SELECT meta FROM events WHERE user_id=? AND name='funnel_start_command'", (881273991,)).fetchone()
    persisted = json.loads(row["meta"])
    dims = registered_acquisition_dimensions(persisted, actual_messenger="vk")
    assert dims == {"ad_provider":"yandex_direct","ad_placement":"max","destination_messenger":"vk",
                    "campaign_id":"42","creative_id":"7","plan_id":"unknown"}
    assert registered_acquisition_dimensions({"source":"telegram_ads", "messenger":"max"}, actual_messenger="max")["ad_placement"] == "unknown"


def test_invalid_placement_and_destination_rejected_at_registration():
    for fields in ({"ad_placement":"invented_api"}, {"destination_messenger":"ok"},
                   {"placement":"max", "ad_placement":"telegram"}):
        with pytest.raises(ValueError):
            create_ad_link("direct_placement", dimensions=fields)
    unknown = create_ad_link("unrecognized-source")
    meta = resolve_ad_link_payload(unknown["payload"])
    assert meta["ad_provider"] == meta["ad_placement"] == "unknown"


def test_cross_platform_cohorts_do_not_merge_same_labels_or_invent_financial_metrics():
    common = {"source":"yandex_direct","campaign":"same","creative":"same","campaign_id":"1","creative_id":"2"}
    rows = [_evidence({**common,"ad_placement":"max","messenger":"vk"}, index=1),
            _evidence({**common,"ad_placement":"vk","messenger":"max"}, index=2, paid=False),
            _evidence({**common,"messenger":"max", "plan_id":"arbitrary_url_plan", "ad_spend":"9999rub"}, index=3)]
    result = diagnostics.build_verified_acquisition_cohorts(rows, complete=True,
                    now=datetime(2099,12,3,12,tzinfo=timezone.utc))
    assert len(result["items"]) == 3 and result["paid"] == 2
    cross = diagnostics.build_cross_platform_attribution(result)
    assert cross["complete"] is True and not cross["profitability_comparison_allowed"]
    assert {(item["ad_placement"],item["destination_messenger"]) for item in cross["items"]} == {("max","vk"),("vk","max"),("unknown","max")}
    for item in cross["items"]:
        assert item["plan_id"] == "unknown"
        assert item["verified_ad_spend_minor"] is None and item["roas"] is None and item["profit_minor"] is None
    text = "\n".join(diagnostics.format_cross_platform_attribution(cross))
    assert "yandex_direct → max → vk" in text
    assert "Никакая площадка или мессенджер не объявлены выгоднее" in text


def test_conflicting_destination_is_not_used_for_optimization():
    rows = [_evidence({"source":"vk_ads","campaign":"x","creative":"y","messenger":"vk",
                       "ad_placement":"max","destination_messenger":"max"})]
    cohort = diagnostics.build_verified_acquisition_cohorts(rows, complete=True, now=datetime(2099,12,3,tzinfo=timezone.utc))
    assert cohort["complete"] is False
    report = diagnostics.build_cross_platform_attribution(cohort)
    assert report["complete"] is False and report["items"] == []


def test_registered_destination_is_configured_not_inferred():
    link = create_ad_link("direct_placement", dimensions={"placement":"max", "destination_messenger":"telegram"})
    meta = resolve_ad_link_payload(link["payload"])
    assert meta["ad_placement"] == "max" and meta["destination_messenger"] == "telegram"
    # Configured destination is not proof: only a real route is authoritative.
    result = registered_acquisition_dimensions(meta, actual_messenger="vk")
    assert result["destination_messenger"] == "vk" and result["ad_placement"] == "max"
