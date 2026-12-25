from __future__ import annotations

import json

import pytest
from aiohttp import web

from runtime import health_server, messenger_ingress, messenger_webhooks
from services import growth_click_tracking
from services.growth_creative_diagnostics import build_creative_diagnostics, format_creative_diagnostics
from services.messenger import links as messenger_links


@pytest.fixture
def messenger_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(messenger_links.settings, "TELEGRAM_BOT_USERNAME", "metrotherapybot", raising=False)
    monkeypatch.setattr(messenger_links.settings, "MAX_BOT_NAME", "metrotherapy", raising=False)
    monkeypatch.setattr(messenger_links.settings, "MAX_BOT_LINK_BASE", "https://max.ru/metrotherapy", raising=False)
    monkeypatch.setattr(messenger_links.settings, "VK_GROUP_ID", "123456", raising=False)


def test_choice_targets_preserve_attribution_for_all_messengers(messenger_settings: None) -> None:
    payload = "src_partner__camp_launch__creative_email"
    targets = growth_click_tracking.build_choice_targets(payload)
    assert [item["platform"] for item in targets] == ["telegram", "vk", "max"]
    by_platform = {item["platform"]: item["url"] for item in targets}
    assert by_platform["telegram"] == f"https://t.me/metrotherapybot?start={payload}"
    assert by_platform["vk"] == f"https://vk.com/im?sel=-123456&start={payload}"
    assert by_platform["max"] == f"https://max.ru/metrotherapy?start={payload}"
    assert growth_click_tracking.build_platform_redirect_target(payload, "vk") == by_platform["vk"]
    assert growth_click_tracking.build_platform_redirect_target(payload, "unknown") == ""


def test_choice_page_uses_internal_tracking_routes(messenger_settings: None) -> None:
    payload = "src_partner__camp_launch__creative_email"
    html = growth_click_tracking.render_messenger_choice_html(payload)
    assert "Где вам удобнее проходить аудиопрактики?" in html
    assert "/pay/r/src_partner__camp_launch__creative_email/telegram" in html
    assert "/pay/r/src_partner__camp_launch__creative_email/vk" in html
    assert "/pay/r/src_partner__camp_launch__creative_email/max" in html
    assert html.index("Telegram") < html.index("ВКонтакте") < html.index("MAX")


def test_legacy_landing_and_choice_cannot_write_measurement_events(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict[str, object]] = []

    def fake_log(user_id: int, *, event_type: str, payload: dict, source: str, **_kwargs: object) -> None:
        captured.append({"user_id": user_id, "event_type": event_type, "payload": payload, "source": source})
    monkeypatch.setattr(growth_click_tracking, "log_runtime_event", fake_log)
    payload = "src_partner__camp_launch__creative_email"
    landing = growth_click_tracking.record_choice_landing(payload)
    choice = growth_click_tracking.record_messenger_choice(payload, platform="vk")

    assert landing["redirect_target"] == "messenger_choice"
    assert choice["messenger"] == "vk"
    assert captured == []
    assert "source" not in landing and "campaign" not in choice


@pytest.mark.asyncio
async def test_growth_choice_http_handlers_do_not_track_reads_and_require_explicit_post(
    monkeypatch: pytest.MonkeyPatch, messenger_settings: None,
) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    calls: list[tuple[str, str]] = []
    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    monkeypatch.setattr(health_server, "has_registered_ad_payload", lambda payload: payload == "ad_47")
    receipt = "acq_" + "a" * 32
    monkeypatch.setattr(health_server, "issue_measurement_ticket", lambda payload, platform: calls.append((platform, payload)) or receipt)
    app = web.Application()
    messenger_webhooks._register_growth_routes(app)
    form = b"measurement=allow"

    def headers(origin="https://metrotherapy.ru", site="same-origin"):
        return {"Origin": origin, "Sec-Fetch-Site": site,
                "Content-Type": "application/x-www-form-urlencoded"}

    async with TestClient(TestServer(app)) as client:
        for method in ("get", "head"):
            page = await getattr(client, method)("/pay/r/ad_47?yclid=provider-click-sample")
            assert page.status == 200 and page.headers["Referrer-Policy"] == "no-referrer"
            if method == "get":
                html = await page.text()
                assert "с учётом перехода" in html and "без рекламного учёта" in html
                assert "provider-click-sample" not in html and 'method="post"' in html
        unknown = await client.get("/pay/r/src_claimed__camp_forged")
        assert 'method="post"' not in await unknown.text()
        for platform in ("telegram", "vk", "max"):
            link = await client.get(f"/pay/r/ad_47/{platform}", allow_redirects=False)
            assert link.status == 302 and "ad_47" not in link.headers["Location"]
            assert link.headers["Cache-Control"] == "no-store"
        old = await client.get("/a/ad_47", allow_redirects=False)
        assert "ad_47" not in old.headers["Location"]
        gift = await client.get("/pay/r/gift_9a/max", allow_redirects=False)
        assert "gift_9a" in gift.headers["Location"], "functional deep links are not marketing"
        for forged in (headers("https://elsewhere.invalid"), headers(site="cross-site")):
            denied = await client.post("/pay/r/ad_47/max", headers=forged, data=form, allow_redirects=False)
            assert denied.status == 403
        bad = await client.post("/pay/r/ad_47/max", headers=headers(), data=b"measurement=wrong", allow_redirects=False)
        assert bad.status == 400
        unregistered = await client.post("/pay/r/ad_48/max", headers=headers(), data=form, allow_redirects=False)
        assert unregistered.status == 303 and "ad_48" not in unregistered.headers["Location"]
        unavailable = await client.post("/pay/r/ad_47/invalid", headers=headers(), data=form, allow_redirects=False)
        assert unavailable.status == 404
        assert calls == []
        allowed = await client.post("/pay/r/ad_47/max?yclid=provider-click-sample", headers=headers(),
                                    data=form, allow_redirects=False)
        assert allowed.status == 303 and allowed.headers["Location"] == f"https://max.ru/metrotherapy?start={receipt}"
        assert allowed.headers["Referrer-Policy"] == "no-referrer"
        assert calls == [("max", "ad_47")]

    # Consent is one-shot: no cookie or durable IP/user-agent identity.
    assert "Set-Cookie" not in allowed.headers


@pytest.mark.asyncio
async def test_registered_consent_records_only_first_party_events(monkeypatch, messenger_settings):
    from aiohttp.test_utils import TestClient, TestServer

    from services.admin_ad_links import create_ad_link
    from services.db import db

    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    link = create_ad_link("telegram_ads", campaign="privacy_consent_e2e", creative="image")
    token = link["payload"]
    app = web.Application()
    messenger_webhooks._register_growth_routes(app)

    def saved_events():
        with db() as conn:
            return conn.execute(
                "SELECT user_id, name, meta FROM events WHERE meta LIKE ? ORDER BY id",
                ("%privacy_consent_e2e%",),
            ).fetchall()

    async with TestClient(TestServer(app)) as client:
        await client.get(f"/pay/r/{token}?yclid=example", allow_redirects=False)
        await client.get(f"/pay/r/{token}/telegram", allow_redirects=False)
        assert not saved_events()
        response = await client.post(f"/pay/r/{token}/telegram?yclid=example",
                                     headers={"Origin": "https://metrotherapy.ru", "Referer": "https://referer.invalid"},
                                     data={"measurement": "allow"}, allow_redirects=False)
        assert response.status == 303 and token not in response.headers["Location"]
        receipt = response.headers["Location"].split("start=", 1)[1]
        assert growth_click_tracking.is_measurement_ticket(receipt)
    rows = saved_events()
    assert [(row["user_id"], row["name"]) for row in rows] == [(0, "ad_click_redirect"), (0, "messenger_choice")]
    for item in rows:
        meta = json.loads(item["meta"])
        assert meta["campaign"] == "privacy_consent_e2e"
        assert meta["measurement_scope"] == "first_party_link_v2"
        assert receipt not in item["meta"]
        assert not ({"yclid", "referer", "user_agent", "click_id"} & meta.keys())


@pytest.mark.asyncio
async def test_opt_in_analytics_outage_does_not_block_messenger(monkeypatch, messenger_settings):
    from aiohttp.test_utils import TestClient, TestServer

    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    monkeypatch.setattr(health_server, "has_registered_ad_payload", lambda _: True)

    def offline(*_args, **_kwargs):
        raise OSError("analytics unavailable")

    monkeypatch.setattr(health_server, "issue_measurement_ticket", offline)
    app = web.Application()
    messenger_webhooks._register_growth_routes(app)
    async with TestClient(TestServer(app)) as client:
        response = await client.post("/pay/r/ad_47/vk", headers={"Origin": "https://metrotherapy.ru"},
                                     data={"measurement": "allow"}, allow_redirects=False)
        assert response.status == 303 and response.headers["Location"].startswith("https://vk.me/")
        assert "ad_47" not in response.headers["Location"] and "ref=acq_none" in response.headers["Location"]


def test_registered_campaign_and_canonical_https_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.admin_ad_links import growth_measurement_origin

    looked_up = []
    monkeypatch.setattr(growth_click_tracking, "resolve_ad_link_payload",
                        lambda payload: looked_up.append(payload) or {"source": "local"} if payload == "ad_47" else None)
    for payload in ("src_vendor", "ad_00047", "ad_-1", "ad_922337203685477580799"):
        assert not growth_click_tracking.has_registered_ad_payload(payload)
    assert growth_click_tracking.has_registered_ad_payload("ad_47")
    assert looked_up == ["ad_47"]

    def disconnected(_payload):
        raise OSError("storage unavailable")

    monkeypatch.setattr(growth_click_tracking, "resolve_ad_link_payload", disconnected)
    assert not growth_click_tracking.has_registered_ad_payload("ad_47")
    for url in ("http://metrotherapy.ru", "https://user:pass@metrotherapy.ru", "https://metrotherapy.ru?token=x", "https://[broken"):
        monkeypatch.setenv("GROWTH_CLICK_BASE_URL", url)
        assert not growth_measurement_origin()
    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru/pay")
    assert growth_measurement_origin() == "https://metrotherapy.ru"


def test_acquisition_payloads_become_common_start_entrypoints(monkeypatch: pytest.MonkeyPatch) -> None:
    tokens = [
        "site",
        "ad_12",
        "src_partner__camp_launch__creative_email",
        "utm_source=partner&utm_campaign=launch",
    ]
    for token in tokens:
        assert messenger_ingress._entry_start_text(token) == f"/start {token}"
    assert messenger_ingress._entry_start_text("ad_sale") == "ad_sale"

    events: list[tuple[int, str, dict]] = []
    monkeypatch.setattr(
        messenger_ingress,
        "log_runtime_event",
        lambda uid, *, event_type, payload, source: events.append((uid, event_type, payload)),
    )
    messenger_ingress._log_acquisition_start_if_needed(
        77,
        platform="vk",
        normalized_text="/start src_partner__camp_launch__creative_email",
    )
    assert events[0][0:2] == (77, "funnel_start_command")
    assert events[0][2] == {"platform": "vk", "measurement_declined": True}
    for platform in ("vk", "max"):
        messenger_ingress._log_acquisition_start_if_needed(
            77, platform=platform, normalized_text="/start",
        )
        assert events[-1] == (77, "funnel_start_command", {"platform": platform})
        messenger_ingress._log_acquisition_start_if_needed(
            77, platform=platform, normalized_text="/start yclid=secret",
        )
        assert events[-1] == (77, "funnel_start_command", {"platform": platform, "measurement_declined": True})


def test_messenger_choice_is_visible_in_creative_diagnostics() -> None:
    meta = {"source": "partner", "campaign": "launch", "creative": "email", "messenger": "vk"}
    summary = build_creative_diagnostics(
        ad_links={"latest": []},
        event_rows=[
            {"name": "ad_click_redirect", "meta": json.dumps(meta)},
            {"name": "messenger_choice", "meta": json.dumps(meta)},
            {"name": "messenger_choice", "meta": json.dumps({**meta, "messenger": "max"})},
        ],
    )
    item = summary["items"][0]
    assert item["clicks"] == 1
    assert item["messenger_choices"] == 2
    assert item["messenger_breakdown"] == {"vk": 1, "max": 1}
    report = "\n".join(format_creative_diagnostics(summary))
    assert "выбор мессенджера 2" in report
    assert "VK 1" in report
    assert "MAX 1" in report


def test_public_growth_routes_include_choice_and_platform_redirect() -> None:
    app = web.Application()
    messenger_webhooks._register_growth_routes(app)
    routes = {(route.method, route.resource.canonical) for route in app.router.routes()}
    assert ("GET", "/a/{payload}") in routes
    assert ("GET", "/pay/r/{payload}") in routes
    assert ("GET", "/pay/r/{payload}/{platform}") in routes
    assert ("POST", "/pay/r/{payload}/{platform}") in routes
