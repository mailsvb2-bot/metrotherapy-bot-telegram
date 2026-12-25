from services import growth_click_tracking
from services.acquisition_attribution import unmeasured_start_meta
from services.admin_ad_links import create_ad_link
from services.db import db
from services.demo_analytics import ordered_demo_evidence, record_demo_ack, record_demo_sent
from services.funnel_analytics import measured_entry_breakdown, format_conversion_report


def test_private_unmeasured_starts_never_persist_raw_fields():
    for value in ("ad_42", "yclid=secret&utm_campaign=bogus", "ref_private-person", "site"):
        assert unmeasured_start_meta(value, platform="telegram") == {
            "platform": "telegram", "measurement_declined": True,
        }


def test_real_registered_receipt_dimensions_and_choice_readback():
    link = create_ad_link("vk_ads", dimensions={"campaign_id": 125, "creative_id": 42})
    baseline = measured_entry_breakdown()
    token = growth_click_tracking.issue_measurement_ticket(link["payload"], platform="vk", now_epoch=1000)
    assert growth_click_tracking.redeem_measurement_ticket(78291910, platform="vk", token=token, now_epoch=1001)
    assert growth_click_tracking.redeem_measurement_ticket(78291910, platform="vk", token=token, now_epoch=1002)
    after = measured_entry_breakdown()
    assert after["vk"]["choices"] == baseline["vk"]["choices"] + 1
    assert after["vk"]["starts"] == baseline["vk"]["starts"] + 1
    with db() as conn:
        row = conn.execute("SELECT meta FROM events WHERE user_id=? AND name='funnel_start_command'", (78291910,)).fetchone()
    import json
    meta = json.loads(row["meta"])
    assert meta["campaign_id"] == "125" and meta["creative_id"] == "42"
    assert token not in str(meta) and "yclid" not in meta


def test_demo_distinct_order_and_manual_evidence_only():
    uid = -978012
    one = "2099-12-01T10:00:00+00:00"
    two = "2099-12-01T11:00:00+00:00"
    three = "2099-12-01T12:00:00+00:00"
    record_demo_sent(uid, "home", 901, one, 60)
    record_demo_sent(uid, "home", 901, one, 60)
    record_demo_sent(uid, "home", 902, two, 60)
    record_demo_sent(uid, "work", 903, two, 60)
    assert not record_demo_ack(uid, "work", 903, one)
    assert record_demo_ack(uid, "home", 901, two)
    assert record_demo_ack(uid, "home", 901, two)
    with db() as conn:
        conn.execute("INSERT INTO user_audio_timeline(user_id,sequence_key,event_type,anchor,platform,created_at) VALUES(?,?,?,?,?,?)",
                     (uid, "demo", "manual_confirmed", 1, "max", three))
    evidence = ordered_demo_evidence("2099-12-01", "2099-12-02")
    assert evidence == {"first_delivered": 1, "first_confirmed": 1, "second_delivered": 1, "second_confirmed": 1}
    narrow = ordered_demo_evidence(two, "2099-12-02")
    assert narrow["first_delivered"] == 0 and narrow["second_delivered"] == 1
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='demo_ack'", (uid,)).fetchone()[0] == 1
    assert "Подтверждение не доказывает воспроизведение" in format_conversion_report({"ordered_demo_evidence": evidence})
