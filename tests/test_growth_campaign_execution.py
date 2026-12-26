from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import requests

from handlers import admin
from handlers.admin_inline_common import AdminCtx
from handlers.admin_reports import growth_autopilot
from services import growth_apply_gateway as gateway
from services import growth_apply_review as review
from services import growth_yandex_campaigns as direct

def _search_keyword_rows(phrase):
    """Provider-shaped manual phrase plus distinct required search autotargeting."""
    manual = {**phrase, "State": "ON"}
    return [manual, {
        "Id": 901, "Keyword": "---autotargeting", "CampaignId": phrase["CampaignId"],
        "AdGroupId": phrase["AdGroupId"], "Status": phrase["Status"], "State": "ON",
        "Bid": phrase.get("Bid", 25_000_000), "AutotargetingSearchBidIsAuto": "NO",
        "AutotargetingSettings": {
            "Categories": {"Exact": "YES", "Narrow": "YES", "Alternative": "NO", "Accessory": "NO", "Broader": "NO"},
            "BrandOptions": {"WithoutBrands": "YES", "WithAdvertiserBrand": "YES", "WithCompetitorsBrand": "NO"},
        },
    }]


@pytest.fixture
def test_provider(monkeypatch, tmp_path, verified_ad_policy):
    import sqlite3
    from contextlib import contextmanager

    from services.migrations.growth_apply_execution_v1 import apply as migrate_execution
    from services.migrations.growth_budget_reservations_v1 import apply as migrate_budget
    from services.migrations.growth_apply_gateway_v3 import apply as migrate_requests
    from services.migrations.growth_apply_review_confirmations_v4 import apply as migrate_review

    path = tmp_path / "campaigns.db"

    @contextmanager
    def isolated_db():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    with isolated_db() as conn:
        migrate_requests(conn)
        migrate_review(conn)
        migrate_execution(conn)
        conn.execute("CREATE TABLE engine_state(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_at INTEGER)")
        migrate_budget(conn)
    monkeypatch.setattr(gateway, "db", isolated_db)
    monkeypatch.setattr(review, "db", isolated_db)

    state = {"Id": 765, "Type": "UNIFIED_CAMPAIGN", "Currency": "RUB", "TimeZone": "Europe/Moscow", "State": "ON",
             "Status": "ACCEPTED", "StatusPayment": "ALLOWED",
             "UnifiedCampaign": {"BiddingStrategy": {
                 "Search": {"BiddingStrategyType": "HIGHEST_POSITION",
                            "HighestPosition": {"WeeklySpendLimit": 500_000_000}},
                 "Network": {"BiddingStrategyType": "SERVING_OFF"},
             }, "PackageBiddingStrategy": None, "WeeklyBudgetRollover": 0}}
    methods = []
    for k, v in {
        "GROWTH_AD_EXECUTION_ENABLED": "true", "GROWTH_APPLY_ALLOW_PAUSE_RESUME": "true",
        "GROWTH_APPLY_KILL_SWITCH": "false", "GROWTH_YANDEX_CAMPAIGN_IDS": "765",
        "GROWTH_YANDEX_CLIENT_LOGIN": "test-agency", "GROWTH_YANDEX_TOKEN": "unused-fixture",
        "GROWTH_YANDEX_TOKEN_EXPIRES_AT": "2099-01-01T00:00:00+00:00",
        "GROWTH_YANDEX_TOKEN_SCOPE": "direct:api",
        "GROWTH_YANDEX_MAX_WEEKLY_MINOR": "100000", "GROWTH_APPLY_MAX_BUDGET_DELTA_MINOR": "20000",
        "GROWTH_YANDEX_MONTHLY_MONITOR_MINOR": "10000000",
        "GROWTH_APPLY_MAX_BUDGET_DELTA_PCT": "30",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("services.admin.is_superadmin", lambda uid: uid == 3)
    monkeypatch.setattr("services.admin.staff_roles", lambda uid: {"marketing"} if uid == 1 else set())
    monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda uid, perm: uid == 1)
    monkeypatch.setattr(review, "is_superadmin", lambda uid: uid == 2)

    def simulate(url, *, json, **kwargs):
        # Campaign-specific calls are recorded in ``methods``. The admission
        # inventory/report uses real adapter parsing against a separate fixture.
        if url.endswith("/reports"):
            assert json["params"]["IncludeVAT"] == "YES"
            return SimpleNamespace(status_code=200, content=b"CampaignId\tImpressions\tClicks\tCost\n765\t0\t0\t0.00\n")
        if url.endswith("/campaigns") and "States" in json["params"].get("SelectionCriteria", {}):
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": [dict(state)]}})
        assert url == "https://api.direct.yandex.com/json/v501/campaigns"
        assert not kwargs["allow_redirects"]
        assert kwargs["headers"]["Client-Login"] == "test-agency"
        method, params = json["method"], json["params"]
        methods.append(method)
        if method == "get":
            assert params["SelectionCriteria"]["Ids"] == [765]
            result = {"Campaigns": [dict(state)]}
        else:
            if method == "suspend":
                state["State"] = "SUSPENDED"
            elif method == "resume":
                state["State"] = "ON"
            elif method == "update":
                state["UnifiedCampaign"].update(params["Campaigns"][0]["UnifiedCampaign"])
            else:
                pytest.fail(f"unexpected mutation {method}")
            result = {f"{method.title()}Results": [{"Id": 765}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", simulate)
    return state, methods


def _approve(row):
    prepare = review.prepare_review_confirmation(request_id=row["id"], decision="approve", admin_id=2)
    return review.consume_review_confirmation(token=prepare["token"], admin_id=2)["request"]


def test_same_message_is_deduplicated_but_later_intent_can_be_reviewed(test_provider):
    _, calls = test_provider
    def create(ref):
        return gateway.create_campaign_change(action="campaign_pause", campaign_id=765,
                                              actor=1, submission_id=ref)

    assert create("50")["id"] == create("50")["id"]
    assert create("50")["id"] != create("51")["id"]
    assert calls == []


@pytest.mark.asyncio
async def test_command_review_preview_and_provider_proof_are_separate(test_provider, monkeypatch):
    state, calls = test_provider
    msg = SimpleNamespace(text="/ad_request pause 765", from_user=SimpleNamespace(id=1),
                          message_id=5, chat=SimpleNamespace(type="private"), answer=AsyncMock())
    await admin.ad_request_cmd(msg)
    latest = gateway.apply_gateway_snapshot()["latest"][0]
    assert latest["status"] == "pending_review"
    assert calls == []
    with pytest.raises(ValueError):
        gateway.execute_campaign_change(request_id=latest["id"], actor=1)
    assert calls == []
    assert _approve(latest)["status"] == "approved"
    assert calls == []
    preview = gateway.preview_campaign_execution(request_id=latest["id"], actor=1)
    assert preview["campaign_id"] == 765 and preview["account"] == "test-agency"
    assert calls == []
    result = gateway.execute_campaign_change(request_id=latest["id"], actor=1)
    assert result == {"status": "verified", "state": "SUSPENDED", "campaign_id": 765, "changed": True}
    assert state["State"] == "SUSPENDED"
    assert calls == ["get", "suspend", "get"]
    with pytest.raises(ValueError):
        gateway.execute_campaign_change(request_id=latest["id"], actor=1)
    assert calls == ["get", "suspend", "get"]
    assert gateway.apply_gateway_snapshot()["latest"][0]["execution_status"] == "verified"


def test_resume_and_budget_check_absolute_bound_and_fresh_provider_state(test_provider):
    state, calls = test_provider
    state["State"] = "SUSPENDED"
    change = gateway.create_campaign_change(action="budget_change", campaign_id=765, actor=1,
                                            previous_weekly_minor=50000, weekly_budget_minor=60000)
    _approve(change)
    assert gateway.execute_campaign_change(request_id=change["id"], actor=1)["status"] == "verified"
    assert state["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] == 600_000_000
    resume = gateway.create_campaign_change(action="campaign_resume", campaign_id=765, actor=1,
                                            previous_weekly_minor=60000, weekly_budget_minor=60000)
    _approve(resume)
    state["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] = 900_000_000
    assert gateway.execute_campaign_change(request_id=resume["id"], actor=1)["status"] == "blocked"
    assert calls == ["get", "update", "get", "get"]
    assert state["State"] == "SUSPENDED"


def test_revoking_action_or_kill_switch_during_read_prevents_write(test_provider, monkeypatch):
    _, calls = test_provider
    row = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    original = direct.requests.post

    def change_permission(*args, **kwargs):
        res = original(*args, **kwargs)
        monkeypatch.setenv("GROWTH_APPLY_KILL_SWITCH", "true")
        return res

    monkeypatch.setattr(direct.requests, "post", change_permission)
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "blocked"
    assert calls == ["get"]


def test_unknown_response_blocks_repeating_same_campaign(test_provider, monkeypatch):
    _, calls = test_provider
    row = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    original = direct.requests.post

    def lose_reply(*args, **kwargs):
        res = original(*args, **kwargs)
        if kwargs["json"]["method"] == "suspend":
            raise requests.Timeout
        return res

    monkeypatch.setattr(direct.requests, "post", lose_reply)
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "unknown"
    new = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    with pytest.raises(ValueError):
        gateway.execute_campaign_change(request_id=new["id"], actor=1)
    assert calls == ["get", "suspend"]


def test_dispatch_disabled_by_default_and_cannot_borrow_review_permission(test_provider, monkeypatch):
    _, calls = test_provider
    row = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    with pytest.raises(PermissionError):
        gateway.execute_campaign_change(request_id=row["id"], actor=2)
    monkeypatch.delenv("GROWTH_AD_EXECUTION_ENABLED")
    with pytest.raises(ValueError):
        gateway.execute_campaign_change(request_id=row["id"], actor=1)
    assert calls == []


@pytest.mark.asyncio
async def test_ui_rejects_confirmation_without_preview(monkeypatch):
    cb = SimpleNamespace(message=Mock(), data="admin:growth:autopilot:apply:go:987:testtoken")
    cb.message.chat.type = "private"
    monkeypatch.setattr(growth_autopilot, "Message", Mock)
    answer = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    execute = Mock(side_effect=AssertionError("unexpected execution"))
    monkeypatch.setattr(gateway, "execute_campaign_change", execute)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False, allowed_perms=None)
    await growth_autopilot.run(cb, SimpleNamespace(get_data=AsyncMock(return_value={})), ctx, None)
    execute.assert_not_called()
    assert "отсутствует" in answer.await_args.args[1]


def test_provider_report_returns_real_contract_numbers_not_attribution_estimate(test_provider, monkeypatch):
    from services.growth_autopilot import build_provider_campaign_report

    _, calls = test_provider
    original = direct.requests.post

    def fake_report(url, **kwargs):
        if not url.endswith("/reports"):
            return original(url, **kwargs)
        assert not kwargs["allow_redirects"]
        params = kwargs["json"]["params"]
        assert params["SelectionCriteria"]["Filter"][0]["Values"] == ["765"]
        assert params["IncludeVAT"] == "YES"
        assert params["IncludeSubscriptionDiscount"] == "YES" and "IncludeDiscount" not in params
        calls.append("reports")
        return SimpleNamespace(status_code=200,
                               content=b"CampaignId\tImpressions\tClicks\tCost\n765\t42\t3\t12.34\n")

    monkeypatch.setattr(direct.requests, "post", fake_report)
    report = build_provider_campaign_report(campaign_id=765, staff_id=1)
    assert "12.34 ₽" in report and "Клики: 3" in report and "есть принятые объявления" in report
    assert calls == ["get", "reports"]


def test_direct_report_separates_provider_cost_from_exact_consented_link(test_provider, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services import growth_autopilot as metrics
    from services.admin_ad_links import direct_campaign_link
    from services.growth_click_tracking import issue_measurement_ticket, redeem_measurement_ticket

    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    link = direct_campaign_link("test-agency", 765, create=True)
    foreign = direct_campaign_link("other-cabinet", 765, create=True)
    assert link and foreign
    for target, uid in [(link, 99870001), (foreign, 99870002)]:
        token = issue_measurement_ticket(target["payload"], platform="vk")
        assert redeem_measurement_ticket(uid, platform="vk", token=token)
    monkeypatch.setattr(metrics, "_utc_now", lambda: datetime.now(timezone.utc)+timedelta(days=2))
    original = direct.requests.post
    href = link["tracking_url"]
    requests_seen = []

    def provider(url, **kwargs):
        if url.endswith("/reports"):
            return SimpleNamespace(status_code=200,
                content=b"CampaignId\tImpressions\tClicks\tCost\n765\t42\t3\t12.34\n")
        if url.endswith("/ads"):
            assert kwargs["json"]["method"] == "get"
            requests_seen.append("read_ad")
            return SimpleNamespace(status_code=200, json=lambda: {"result":{"Ads":[{
                "Id": 20, "CampaignId": 765, "Type": "RESPONSIVE_AD", "ResponsiveAd": {"Href": href}
            }]}})
        return original(url, **kwargs)

    monkeypatch.setattr(direct.requests, "post", provider)
    report = metrics.build_provider_campaign_report(staff_id=1,campaign_id=765)
    assert "12.34 ₽" in report and "Клики: 3" in report
    assert "Выбрали канал: 1; вошли в бот: 1" in report
    assert "не все клики Директа" in report and "данные не передаются Директу" in report
    assert link["payload"] not in report and foreign["payload"] not in report
    href = foreign["tracking_url"]
    stale = metrics.build_provider_campaign_report(staff_id=1,campaign_id=765)
    assert "Учёт переходов по ссылке этой кампании не подтверждён" in stale
    assert "Выбрали канал:" not in stale
    assert requests_seen == ["read_ad", "read_ad"]


@pytest.mark.asyncio
@pytest.mark.parametrize("days,begin,empty", [("1", "2026-12-19", False), ("30", "2026-11-20", True)])
async def test_ad_results_command_uses_closed_moscow_dates_and_distinguishes_empty_reports(
    test_provider, monkeypatch, days, begin, empty,
):
    from datetime import UTC, datetime

    from handlers.admin import ad_results_cmd
    from services import growth_autopilot as service

    _, calls = test_provider
    original = direct.requests.post
    monkeypatch.setattr(service, "_utc_now", lambda: datetime(2026, 12, 19, 21, 15, tzinfo=UTC))

    def reply(url, **kwargs):
        if not url.endswith("/reports"):
            return original(url, **kwargs)
        criteria = kwargs["json"]["params"]["SelectionCriteria"]
        assert (criteria["DateFrom"], criteria["DateTo"]) == (begin, "2026-12-19")
        calls.append("reports")
        header = b"CampaignId\tImpressions\tClicks\tCost\n"
        return SimpleNamespace(status_code=200, content=header if empty else header + b"765\t0\t0\t0.00\n")

    monkeypatch.setattr(direct.requests, "post", reply)
    message = SimpleNamespace(
        text=f"/ad_results 765 {days}", from_user=SimpleNamespace(id=1),
        chat=SimpleNamespace(type="private"), answer=AsyncMock(),
    )
    await ad_results_cmd(message)
    shown = message.answer.await_args.args[0]
    assert ("не подтверждены" in shown) is empty
    assert ("0.00 ₽" in shown) is not empty
    assert calls == ["get", "reports"]


@pytest.mark.asyncio
async def test_ad_results_rejects_bad_period_without_provider_call(test_provider):
    from handlers.admin import ad_results_cmd

    _, calls = test_provider
    message = SimpleNamespace(
        text="/ad_results 765 100", from_user=SimpleNamespace(id=1),
        chat=SimpleNamespace(type="private"), answer=AsyncMock(),
    )
    await ad_results_cmd(message)
    assert "1|7|30" in message.answer.await_args.args[0]
    assert calls == []


@pytest.mark.parametrize("data", [
    b"CampaignId\tImpressions\tClicks\tCost\n766\t1\t1\t0.00\n",
    b"CampaignId\tImpressions\tClicks\tCost\n765\t1\t1\t--\n",
])
def test_provider_report_rejects_foreign_or_missing_cost(test_provider, monkeypatch, data):
    from services.growth_autopilot import build_provider_campaign_report

    original = direct.requests.post
    monkeypatch.setattr(direct.requests, "post", lambda url, **kwargs:
                        SimpleNamespace(status_code=200, content=data)
                        if url.endswith("/reports") else original(url, **kwargs))
    with pytest.raises(direct.CampaignUnconfirmed):
        build_provider_campaign_report(campaign_id=765, staff_id=1)


def test_draft_does_not_publish_ads_or_bypass_campaign_allowlist(test_provider, monkeypatch):
    from datetime import date, timedelta

    state, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE", "true")
    create = gateway.create_campaign_change(
        action="campaign_create", campaign_id=0, actor=1, weekly_budget_minor=50000,
        draft_name="Тестовый черновик", start_date=(date.today() + timedelta(days=2)).isoformat(),
    )
    _approve(create)
    assert calls == []

    def fixture(url, *, json, **_kwargs):
        assert url.endswith("/campaigns")
        method = json["method"]
        calls.append(method)
        if method == "add":
            item, = json["params"]["Campaigns"]
            assert set(item) == {"Name", "StartDate", "TimeZone", "UnifiedCampaign"}
            state.update(Id=999, Name=item["Name"], Type="UNIFIED_CAMPAIGN", State="OFF",
                         Status="DRAFT", StartDate=item["StartDate"], TimeZone=item["TimeZone"],
                         UnifiedCampaign={**item["UnifiedCampaign"],
                                                          "WeeklyBudgetRollover": None})
            result = {"AddResults": [{"Id": 999}]}
        else:
            assert method == "get"
            assert json["params"]["SelectionCriteria"]["Ids"] == [999]
            result = {"Campaigns": [state]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", fixture)
    result = gateway.execute_campaign_change(request_id=create["id"], actor=1)
    assert result["status"] == "verified" and result["draft"] and result["campaign_id"] == 999
    assert calls == ["add", "get"]
    assert gateway.verified_managed_campaign_ids("test-agency") == frozenset({999})
    assert 999 in direct.YandexCampaigns.from_env().allowed_ids
    with pytest.raises(ValueError):
        gateway.create_campaign_change(action="campaign_pause", campaign_id=998, actor=1)


@pytest.mark.parametrize("drift", [
    None, "second_ad", "headline", "region", "bid", "image", "video", "missing_video_field", "landing", "retargeting", "keyword_inventory",
    "empty_copy", "invalid_bid", "foreign_ad_type", "invalid_image", "campaign_state", "legacy_approval",
    "auto_category", "auto_bid", "auto_missing", "auto_malformed", "audience_drift",
])
def test_launch_moderates_only_the_reviewed_ad_and_never_resumes_a_draft(test_provider, monkeypatch, drift):
    state, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    state.update(State="OFF", Status="DRAFT")
    campaign_call = direct.requests.post
    copy = {"Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}],
            "Href": "https://metrotherapy.ru/listen", "AdImages": None, "VideoExtensions": None}
    ad = {"Id": 27, "CampaignId": 765, "AdGroupId": 25, "Status": "DRAFT",
          "Type": "RESPONSIVE_AD", "State": "OFF", "ResponsiveAd": copy}
    inventory = [ad]
    group = {"Id": 25, "CampaignId": 765, "Type": "UNIFIED_AD_GROUP",
             "RegionIds": [47], "UnifiedAdGroup": {"OfferRetargeting": "NO"}}
    phrase = {"Id": 56, "AdGroupId": 25, "CampaignId": 765, "Status": "DRAFT",
              "Keyword": "аудио для отдыха", "Bid": 25_000_000}
    resume_auto_drift = False

    def fixture(url, *, json, **kwargs):
        if url.endswith(("/campaigns", "/reports")):
            return campaign_call(url, json=json, **kwargs)
        if url.endswith("/keywords"):
            assert json["method"] == "get" and json["params"]["SelectionCriteria"] == {"AdGroupIds": [25]}
            calls.append("get keywords")
            rows = _search_keyword_rows(phrase)
            if "change" in calls:
                if drift == "keyword_inventory":
                    rows.append(phrase)
                elif drift == "auto_category":
                    rows[1]["AutotargetingSettings"]["Categories"]["Broader"] = "YES"
                elif drift == "auto_bid":
                    rows[1]["Bid"] = 30_000_000
                elif drift == "auto_missing":
                    rows.pop()
                elif drift == "auto_malformed":
                    del rows[1]["AutotargetingSettings"]["Categories"]["Exact"]
            if resume_auto_drift:
                rows[1]["AutotargetingSettings"]["Categories"]["Broader"] = "YES"
            result = {"Keywords": rows}
        elif url.endswith("/audiencetargets"):
            assert json["method"] == "get" and json["params"]["SelectionCriteria"] == {"AdGroupIds": [25]}
            calls.append("get audience")
            result = {"AudienceTargets": [{"Id":70,"State":"ON"}] if drift == "audience_drift" and "change" in calls else []}
        elif url.endswith("/adgroups"):
            assert json["method"] == "get" and json["params"]["SelectionCriteria"] == {"CampaignIds": [765]}
            calls.append("get groups")
            result = {"AdGroups": [group]}
        elif json["method"] == "get":
            assert url.endswith("/ads")
            assert json["params"]["SelectionCriteria"] == {"CampaignIds": [765]}
            calls.append("get ads")
            result = {"Ads": inventory}
        else:
            assert url.endswith("/ads")
            assert json == {"method": "moderate", "params": {"SelectionCriteria": {"Ids": [27]}}}
            calls.append("moderate")
            ad["Status"] = "MODERATION"
            result = {"ModerateResults": [{"Id": 27}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", fixture)
    first = _approve(gateway.create_campaign_change(
        action="campaign_launch", campaign_id=765, actor=1, ad_id=27,
        previous_weekly_minor=50000, weekly_budget_minor=50000,
    ))
    preview = gateway.preview_campaign_execution(request_id=first["id"], actor=1)
    assert preview["ad_draft"]["ad_title"] == "Метротерапия" and preview["ad_draft"]["bid_minor"] == 2500
    preflight = ["get", "get ads", "get groups", "get keywords", "get audience"]
    assert calls == preflight, "submitting or approving the review must never write to Direct"

    calls.append("change")
    if drift == "second_ad":
        inventory.append({"Id": 28, "CampaignId": 765, "Status": "DRAFT"})
    elif drift == "headline":
        copy["Titles"] = [{"Title": "Другой текст"}]
    elif drift == "image":
        copy["AdImages"] = {"Items": [{"ImageHash": "another-image"}]}
    elif drift == "video":
        copy["VideoExtensions"] = {"Items": [{"CreativeId": 312}]}
    elif drift == "missing_video_field":
        del copy["VideoExtensions"]
    elif drift == "region":
        group["RegionIds"] = [5]
    elif drift == "bid":
        phrase["Bid"] = 20_000_000
    elif drift == "landing":
        copy["Href"] = "https://metrotherapy.ru/different"
    elif drift == "retargeting":
        group["UnifiedAdGroup"]["OfferRetargeting"] = "YES"
    elif drift == "empty_copy":
        copy["Texts"] = []
    elif drift == "invalid_bid":
        phrase["Bid"] = 20_000_001
    elif drift == "foreign_ad_type":
        ad["Type"] = "TEXT_AD"
    elif drift == "invalid_image":
        copy["AdImages"] = {"Items": [{"ImageHash": "not valid!"}]}
    elif drift == "campaign_state":
        state["Status"] = "ACCEPTED"
    elif drift == "legacy_approval":
        import json
        with gateway.db() as conn:
            payload = json.loads(first["payload_json"])
            del payload["moderation_review"]
            conn.execute("UPDATE growth_apply_requests SET payload_json=? WHERE id=?", (json.dumps(payload), first["id"]))
        with pytest.raises(direct.CampaignBlocked, match="Старая заявка"):
            gateway.execute_campaign_change(request_id=first["id"], actor=1)
        assert calls == [*preflight, "change"]
        return
    result = gateway.execute_campaign_change(request_id=first["id"], actor=1)
    if drift is not None:
        assert result["status"] == "blocked" and "moderate" not in calls
    else:
        assert result == {"status": "verified", "campaign_id": 765, "ad_id": 27,
                          "moderation": "MODERATION", "changed": True}
        assert calls == [*preflight, "change", *preflight, "moderate", "get ads"]
        state.update(State="SUSPENDED", Status="ACCEPTED")
        ad["Status"] = phrase["Status"] = "ACCEPTED"
        gateway.preview_campaign_control(actor=1, action="campaign_resume", campaign_id=765)
        resume_auto_drift = True
        with pytest.raises(direct.CampaignBlocked, match="таргетинг изменились"):
            gateway.preview_campaign_control(actor=1, action="campaign_resume", campaign_id=765)


def test_resume_blocks_rollover_and_legacy_budget_approval(test_provider):
    import json
    state, calls = test_provider
    state["State"] = "SUSPENDED"
    row = _approve(gateway.create_campaign_change(action="campaign_resume", campaign_id=765, actor=1,
                                                previous_weekly_minor=50000, weekly_budget_minor=50000))
    with gateway.db() as conn:
        payload = json.loads(row["payload_json"])
        payload["intent"] = "direct_campaign_v1"
        conn.execute("UPDATE growth_apply_requests SET payload_json=? WHERE id=?", (json.dumps(payload), row["id"]))
    with pytest.raises(direct.CampaignBlocked, match="Старая заявка"):
        gateway.execute_campaign_change(request_id=row["id"], actor=1)
    assert calls == []
    state["UnifiedCampaign"]["WeeklyBudgetRollover"] = 1000000
    new = _approve(gateway.create_campaign_change(action="campaign_resume", campaign_id=765, actor=1,
                                                previous_weekly_minor=50000, weekly_budget_minor=50000))
    assert gateway.execute_campaign_change(request_id=new["id"], actor=1)["status"] == "blocked"
    assert calls == ["get"]


def test_review_or_provider_binding_changes_block_execution(test_provider, monkeypatch):
    _, calls = test_provider
    row = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    with monkeypatch.context() as patch:
        patch.setattr(review, "can_review_growth_apply", lambda _uid: False)
        with pytest.raises(direct.CampaignBlocked, match="согласование"):
            gateway.execute_campaign_change(request_id=row["id"], actor=1)
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "different-client")
    with pytest.raises(direct.CampaignBlocked, match="кабинет изменился"):
        gateway.execute_campaign_change(request_id=row["id"], actor=1)
    assert calls == []


def test_http_ack_with_wrong_id_is_not_success(test_provider, monkeypatch):
    _, calls = test_provider
    row = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    original = direct.requests.post

    def wrong_id(*args, **kwargs):
        if kwargs["json"]["method"] == "suspend":
            calls.append("wrong id")
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"SuspendResults": [{"Id": 766}]}})
        return original(*args, **kwargs)

    monkeypatch.setattr(direct.requests, "post", wrong_id)
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "unknown"
    assert calls == ["get", "wrong id"]


@pytest.mark.asyncio
async def test_cancelled_confirmation_cannot_write_from_old_message(monkeypatch):
    action = "admin:growth:autopilot:apply:go:987:oldtoken"
    message = Mock()
    message.chat.type = "private"
    message.message_id = 42
    cb = SimpleNamespace(message=message, data=growth_autopilot._CAMPAIGN_CANCEL)
    memory = {growth_autopilot._CAMPAIGN_EXECUTION_KEY: [1, 987, 42, "oldtoken", 10**12]}

    async def patch_state(change):
        memory.update(change)

    state = SimpleNamespace(update_data=patch_state, get_data=AsyncMock(side_effect=lambda: dict(memory)))
    monkeypatch.setattr(growth_autopilot, "Message", Mock)
    monkeypatch.setattr(growth_autopilot, "safe_edit", AsyncMock())
    alert = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", alert)
    execute = Mock(side_effect=AssertionError("cancelled confirmation must not write"))
    monkeypatch.setattr(gateway, "execute_campaign_change", execute)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False, allowed_perms=None)
    await growth_autopilot.run(cb, state, ctx, None)
    cb.data = action
    await growth_autopilot.run(cb, state, ctx, None)
    execute.assert_not_called()
    assert "отсутствует" in alert.await_args.args[1]

@pytest.mark.asyncio
@pytest.mark.parametrize("lost_attachment", [False, True])
async def test_creative_studio_attaches_only_approved_image_to_draft(test_provider, monkeypatch, tmp_path, lost_attachment):
    import base64


    from handlers import admin_visual_creatives as ui
    from services import metrotherapy_visual_creatives as studio

    state, calls = test_provider
    state.update(State="OFF", Status="DRAFT")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", "true")
    monkeypatch.setattr(ui, "_can_use_visual_creatives", lambda uid: uid == 1)
    job = SimpleNamespace(id="my-image", kind="image", status="succeeded", asset_ready=True)

    def poll(*, job_id, scope_id):
        assert (job_id, scope_id) == ("my-image", "staff:1")
        return job

    def materialize(item):
        assert item is job
        path = tmp_path / "creative.png"
        path.write_bytes((Path(__file__).parent / "fixtures/native_chart/ad-480x600.png").read_bytes())
        return path

    monkeypatch.setattr(studio, "poll_metrotherapy_visual", poll)
    monkeypatch.setattr(studio, "materialize_metrotherapy_visual", materialize)
    ad = {"Id": 27, "CampaignId": 765, "Type": "RESPONSIVE_AD", "State": "OFF",
          "Status": "DRAFT", "ResponsiveAd": {"AdImages": None}}
    http = direct.requests.post

    def provider(url, *, json, **args):
        method = json["method"]
        if url.endswith("/campaigns"):
            assert method == "get"
            return http(url, json=json, **args)
        if url.endswith("/adimages"):
            calls.append("upload")
            item, = json["params"]["AdImages"]
            assert method == "add" and base64.b64decode(item["ImageData"]).startswith(b"\x89PNG")
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"AddResults": [{"AdImageHash": "img-abc"}]}})
        assert url.endswith("/ads")
        if method == "get":
            calls.append("get ad")
            result = {"Ads": [ad]}
        else:
            assert method == "update"
            calls.append("update ad")
            assert json["params"] == {"Ads": [{"Id": 27, "ResponsiveAd": {"AdImageHashes": {"Items": ["img-abc"]}}}]}
            ad["ResponsiveAd"]["AdImages"] = {"Items": [{"ImageHash": "img-abc"}]}
            if lost_attachment:
                raise direct.requests.Timeout("accepted but reply lost")
            result = {"UpdateResults": [{"Id": 27}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", provider)
    msg = SimpleNamespace(text="/creative_attach 765 27 my-image", from_user=SimpleNamespace(id=1),
                          chat=SimpleNamespace(type="private"), message_id=1002, answer=AsyncMock())
    await ui.creative_attach(msg)
    latest = _approve(gateway.apply_gateway_snapshot()["latest"][0])
    assert latest["action_type"] == "creative_attach" and calls == []
    view = gateway.preview_campaign_execution(request_id=latest["id"], actor=1)
    assert view["ad_id"] == 27 and view["creative_job_id"] == "my-image"
    result = gateway.execute_campaign_change(request_id=latest["id"], actor=1)
    attempts = ["get", "get ad", "upload", "get", "get ad", "update ad"]
    if lost_attachment:
        assert result["status"] == "unknown" and calls == attempts
        with pytest.raises(direct.CampaignBlocked, match="Повтора не будет"):
            gateway.execute_campaign_change(request_id=latest["id"], actor=1)
        assert calls == attempts
        ad["ResponsiveAd"]["AdImages"] = {"Items": [{"ImageHash": "wrong-img"}]}
        with pytest.raises(direct.CampaignUnconfirmed):
            gateway.reconcile_campaign_change(request_id=latest["id"], actor=1)
        ad["ResponsiveAd"]["AdImages"] = {"Items": [{"ImageHash": "img-abc"}]}
        edit = AsyncMock()
        monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
        ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                       allowed_perms={gateway.campaign_action_permission("creative_attach")})
        cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", message=msg)
        await growth_autopilot.run(cb, None, ctx, None)
        button = next(b for buttons in edit.await_args.kwargs["reply_markup"].inline_keyboard
                      for b in buttons if b.text == f"Сверить в Директе #{latest['id']}")
        cb.data = button.callback_data
        await growth_autopilot.run(cb, None, ctx, None)
        assert "изображение прикреплено" in edit.await_args.args[1]
        assert "Повторное действие не отправлялось" in edit.await_args.args[1]
        assert gateway.apply_gateway_snapshot()["latest"][0]["execution_status"] == "verified"
        assert calls == [*attempts, "get", "get ad", "get", "get ad"]
    else:
        assert result["status"] == "verified" and result["image_attached"]
        assert calls == [*attempts, "get", "get ad"]
    assert state["State"] == "OFF" and ad["Status"] == "DRAFT"
    assert not (tmp_path / "creative.png").exists()


@pytest.mark.parametrize("filename", ["ad-baseline.jpg", "ad-progressive.jpg", "ad-480x600.png", "ad-1080x1350.png"])
def test_studio_image_validation_preserves_original_bytes_and_cleans_temp(monkeypatch, tmp_path, filename):
    from services import metrotherapy_visual_creatives as studio

    original = (Path(__file__).parent / "fixtures/native_chart" / filename).read_bytes()
    path = tmp_path / filename
    path.write_bytes(original)
    job = SimpleNamespace(id="test-image", kind="image", status="succeeded", asset_ready=True)
    monkeypatch.setattr(studio, "poll_metrotherapy_visual", lambda **_: job)
    monkeypatch.setattr(studio, "materialize_metrotherapy_visual", lambda _: path)
    assert studio.read_metrotherapy_ad_image(job_id="test-image", staff_id=1) == original
    assert not path.exists()
    path.write_bytes(original[:-12])
    with pytest.raises(ValueError, match="неповреждённое"):
        studio.read_metrotherapy_ad_image(job_id="test-image", staff_id=1)
    assert not path.exists()


def test_studio_image_validation_unavailable_is_fail_closed(monkeypatch, tmp_path):
    from services import chart_renderer, metrotherapy_visual_creatives as studio

    original = (Path(__file__).parent / "fixtures/native_chart/ad-480x600.png").read_bytes()
    path = tmp_path / "creative.png"
    path.write_bytes(original)
    job = SimpleNamespace(id="test-image", kind="image", status="succeeded", asset_ready=True)
    monkeypatch.setattr(studio, "poll_metrotherapy_visual", lambda **_: job)
    monkeypatch.setattr(studio, "materialize_metrotherapy_visual", lambda _: path)
    monkeypatch.setattr(chart_renderer, "_paths", lambda: (tmp_path / "missing", None, None))
    with pytest.raises(ValueError, match="временно недоступна"):
        studio.read_metrotherapy_ad_image(job_id="test-image", staff_id=1)
    assert not path.exists()


def test_creative_image_content_cannot_change_after_approval(test_provider, monkeypatch):
    from services import metrotherapy_visual_creatives as studio

    _, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", "true")
    asset = Mock(side_effect=[b"original-image", b"unexpected-image"])
    monkeypatch.setattr(studio, "read_metrotherapy_ad_image", asset)
    row = _approve(gateway.create_campaign_change(
        action="creative_attach", campaign_id=765, actor=1, ad_id=27, creative_job_id="test-image",
    ))
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "blocked"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ordinary", "ordinary_measured", "lost_reply", "measured_lost_reply", "lost_readback", "wrong_ad_id", "missing_ad", "duplicate_ad", "wrong_account", "edited_copy", "foreign_keyword", "edited_budget", "revoked", "price_before_prepare", "price_before_moderation", "price_before_moderation_measured", "lost_reply_price", "price_resume_current", "price_resume_current_measured", "price_resume_changed", "price_resume_edited", "price_review"])
async def test_operator_prepares_group_keyword_and_ad_without_launch(test_provider, monkeypatch, case):
    from handlers import admin_inline

    from services.practice_package_prices import change_price, current_price

    lose_ad_reply = case not in {"ordinary", "ordinary_measured"} and not case.startswith("price_")
    measured = case in {"ordinary_measured", "measured_lost_reply", "price_before_moderation_measured", "price_resume_current_measured"}
    before = current_price("practice_start_7")
    text = "Аудио для спокойного вечера"
    source = text
    if case.startswith("price_") or case == "lost_reply_price":
        source = "Доступ: [[price:practice_start_7:rub]]"
        text = f"Доступ: {before.rub} ₽"
    state, calls = test_provider
    state.update(State="OFF", Status="DRAFT")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE", "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    if measured:
        monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_MEASUREMENT_ENABLED", "true")
        monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    stages = {"AdGroups": [], "Keywords": [], "Ads": []}
    http = direct.requests.post

    def provider(url, *, json, **args):
        if url.endswith("/reports"):
            return http(url, json=json, **args)
        method, params = json["method"], json["params"]
        if url.endswith("/campaigns"):
            assert method == "get" or (method == "resume" and case.startswith("price_resume_"))
            return http(url, json=json, **args)
        resource = {"adgroups": "AdGroups", "keywords": "Keywords", "ads": "Ads", "audiencetargets": "AudienceTargets"}[url.rsplit("/", 1)[-1]]
        calls.append((resource, method))
        if method == "get":
            if (resource == "Ads" and case in {"lost_readback", "wrong_ad_id"}
                    and calls.count(("Ads", "get")) == 1):
                raise direct.requests.Timeout("accepted but first readback lost")
            response = {resource: (_search_keyword_rows(stages[resource][0]) if resource == "Keywords" and stages[resource]
                                    else [] if resource == "AudienceTargets" else stages[resource])}
        else:
            assert method == "add"
            item, = params[resource]
            if resource == "AdGroups":
                assert item["CampaignId"] == 765 and item["RegionIds"] == [47]
                assert item["UnifiedAdGroup"] == {"OfferRetargeting": "NO"}
                row = {**item, "Id": 18, "Type": "UNIFIED_AD_GROUP"}
            elif resource == "Keywords":
                assert item == {"AdGroupId": 18, "Keyword": "аудио для отдыха", "Bid": 25_000_000}
                row = {**item, "Id": 19, "Status": "DRAFT", "CampaignId": 765}
            else:
                from services.admin_ad_links import direct_campaign_link
                link = direct_campaign_link("test-agency", 765) if measured else None
                assert not measured or link
                landing = link["tracking_url"] if link else "https://metrotherapy.ru/listen"
                assert item == {"AdGroupId": 18, "ResponsiveAd": {
                    "Titles": ["Метротерапия"], "Texts": [text],
                    "Href": landing,
                }}
                row = {"Id": 20, "CampaignId": 765, "AdGroupId": 18, "Type": "RESPONSIVE_AD",
                       "State": "OFF", "Status": "DRAFT", "ResponsiveAd": {
                           "Href": item["ResponsiveAd"]["Href"], "AdImages": None, "VideoExtensions": None, "Titles": [{"Title": "Метротерапия"}],
                           "Texts": [{"Text": text}],
                       }}
            stages[resource].append(row)
            if resource == "Ads" and lose_ad_reply and case not in {"lost_readback", "wrong_ad_id"}:
                raise direct.requests.Timeout("accepted but response lost")
            response = {"AddResults": [{"Id": row["Id"]}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": response})

    monkeypatch.setattr(direct.requests, "post", provider)
    msg = SimpleNamespace(
        text=f"/ad_request prepare 765 47 50000 2500 аудио для отдыха | Метротерапия | {source}",
        from_user=SimpleNamespace(id=1), chat=SimpleNamespace(type="private"), message_id=70, answer=AsyncMock(),
    )
    await admin.ad_request_cmd(msg)
    latest = _approve(gateway.apply_gateway_snapshot()["latest"][0])
    assert latest["action_type"] == "ad_draft_prepare" and calls == []
    view = gateway.preview_campaign_execution(request_id=latest["id"], actor=1)
    assert view["ad_draft"]["ad_title"] == "Метротерапия" and view["ad_draft"]["region_id"] == 47
    assert view["ad_draft"]["ad_text"] == text
    if case == "price_before_prepare":
        assert change_price("practice_start_7", expected=before, rub=before.rub + 1, xtr=before.xtr, changed_by=2)
        with pytest.raises(direct.CampaignBlocked, match="Тариф в тексте изменился"):
            gateway.execute_campaign_change(request_id=latest["id"], actor=1)
        assert calls == []
        return
    outcome = gateway.execute_campaign_change(request_id=latest["id"], actor=1)
    if lose_ad_reply:
        assert outcome["status"] == "unknown" and "группа #18" in outcome["reason"].lower()
        dupe = gateway.create_campaign_change(
            action="ad_draft_prepare", campaign_id=765, actor=1, weekly_budget_minor=50000,
            ad_draft=dict(region_id=47, bid_minor=2500, keyword="аудио для отдыха",
                          title="Метротерапия", text="Аудио для спокойного вечера"),
        )
        with pytest.raises(direct.CampaignBlocked, match="Повтора не будет"):
            gateway.execute_campaign_change(request_id=_approve(dupe)["id"], actor=1)

        ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                       allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission("ad_draft_prepare")})
        monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
        edit, answer = AsyncMock(), AsyncMock()
        monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
        monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
        cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=1),
                             message=SimpleNamespace(chat=SimpleNamespace(type="private")))
        await admin_inline.admin_gate(cb, AsyncMock())
        recheck = f"admin:growth:autopilot:apply:recheck:{latest['id']}"
        assert recheck in [b.callback_data for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        ad = stages["Ads"][0]
        if case == "missing_ad":
            stages["Ads"].clear()
        elif case == "duplicate_ad":
            stages["Ads"].append({**ad, "Id": 99})
        elif case == "wrong_account":
            monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "unrelated-cabinet")
        elif case == "wrong_ad_id":
            ad["Id"] = 21
        elif case == "edited_copy":
            ad["ResponsiveAd"]["Texts"] = [{"Text": "Другой текст"}]
        elif case == "foreign_keyword":
            stages["Keywords"][0]["Id"] = 98
        elif case == "edited_budget":
            state["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] += 10000
        elif case == "revoked":
            monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
        if case == "lost_reply_price":
            assert change_price("practice_start_7", expected=before, rub=before.rub + 1, xtr=before.xtr, changed_by=2)
        start = len(calls)
        cb.data = recheck
        await admin_inline.admin_gate(cb, AsyncMock())
        with gateway.db() as conn:
            saved = conn.execute("SELECT status FROM growth_apply_executions WHERE request_id=?", (latest["id"],)).fetchone()
        if case in {"lost_reply", "measured_lost_reply", "lost_readback", "lost_reply_price"}:
            assert saved["status"] == "verified"
            assert "выключенный черновик объявления #20" in edit.await_args.args[1]
            assert "Повторное действие не отправлялось" in edit.await_args.args[1]
            if case == "lost_reply_price":
                assert "Подтвердить актуальную цену не удалось" in edit.await_args.args[1]
                monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "true")
                with pytest.raises(direct.CampaignBlocked, match="Тариф в тексте изменился"):
                    gateway.preview_moderation_candidate(actor=1, campaign_id=765)
            with pytest.raises(direct.CampaignBlocked):
                gateway.reconcile_campaign_change(request_id=latest["id"], actor=1)
        else:
            assert saved["status"] == "unknown"
            assert answer.await_args.kwargs["show_alert"] is True
        assert all(method == "get" or method[1] == "get" for method in calls[start:])
        if case in {"revoked", "wrong_account"}:
            assert len(calls) == start
    else:
        assert outcome.pop("targeting")["autotargeting"]["state"] == "ON"
        assert outcome == {"status": "verified", "campaign_id": 765, "group_id": 18, "ad_id": 20,
                           "ad_draft_ready": True, "changed": True}
    assert [entry for entry in calls if isinstance(entry, tuple) and entry[1] == "add"] == [
        ("AdGroups", "add"), ("Keywords", "add"), ("Ads", "add")]
    assert state["State"] == "OFF" and all(ad["Status"] == "DRAFT" for ad in stages["Ads"])
    if measured:
        from services.admin_ad_links import direct_campaign_link
        adapter = direct.YandexCampaigns.from_env()
        link = direct_campaign_link("test-agency", 765)
        assert adapter.observed_measurement_link(765) == link
        assert adapter.moderation_snapshot(765, 20, 50000)["landing_url"] == link["tracking_url"]
        # Switching off future tracked preparation preserves old exact links.
        monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_MEASUREMENT_ENABLED", "false")
        assert adapter.moderation_snapshot(765, 20, 50000)["landing_url"] == link["tracking_url"]
        foreign = direct_campaign_link("other-cabinet", 765, create=True)
        stages["Ads"][0]["ResponsiveAd"]["Href"] = foreign["tracking_url"]
        assert adapter.observed_measurement_link(765) is None
        with pytest.raises(direct.CampaignBlocked, match="Страница объявления"):
            adapter.moderation_snapshot(765, 20, 50000)
        # A foreign provider scope cannot be smuggled in as a generic URL.
        with monkeypatch.context() as patch:
            patch.setenv("GROWTH_YANDEX_LANDING_URL", foreign["tracking_url"])
            with pytest.raises(direct.CampaignBlocked, match="ручная ссылка"):
                direct.direct_landing_url()
        assert [x for x in calls if isinstance(x, tuple) and x[1] == "add"] == [
            ("AdGroups", "add"), ("Keywords", "add"), ("Ads", "add")]
        stages["Ads"][0]["ResponsiveAd"]["Href"] = link["tracking_url"]


    if case == "price_review":
        ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                       allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission("campaign_launch")})
        monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
        edit, answer = AsyncMock(), AsyncMock()
        monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
        monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
        cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=1),
                             message=SimpleNamespace(chat=SimpleNamespace(type="private")))
        start = len(calls)
        monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", ",".join(str(i) for i in range(758, 767)))
        await admin_inline.admin_gate(cb, AsyncMock())
        button = _find_button(edit, "🏷 Проверка цен в рекламе")
        cb.data = button
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Кампания #765: в сохранённых проверках цены актуальны" in edit.await_args.args[1]
        assert "Кампания #758: связь с тарифом не подтверждена" in edit.await_args.args[1]
        cb.data = _find_button(edit, "Далее →")
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Кампания #766:" in edit.await_args.args[1] and "Кампания #765:" not in edit.await_args.args[1]
        cb.data = _find_button(edit, "← Назад")
        monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
        assert change_price("practice_start_7", expected=before, rub=before.rub + 1, xtr=before.xtr, changed_by=2)
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Кампания #765: ⚠️ нужна сверка (текст: 1, изображение: 0)" in edit.await_args.args[1]
        assert "Не проверяет текущие показы" in edit.await_args.args[1]
        monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "unrelated-cabinet")
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Кампания #765: связь с тарифом не подтверждена" in edit.await_args.args[1]
        monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "test-agency")
        cb.message.chat.type = "supergroup"
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "только в личном" in answer.await_args.args[1]
        cb.message.chat.type = "private"
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Нет права" in answer.await_args.args[1]
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: True)
        cb.data = button.rsplit(":", 1)[0] + ":bad"
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Выберите страницу" in answer.await_args.args[1]
        cb.data = button.rsplit(":", 1)[0] + ":3"
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Актуальность рекламы не подтверждена" in edit.await_args.args[1]
        cb.data = button
        monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "966")
        ctx.allowed_perms.add(gateway.campaign_action_permission("campaign_pause"))
        await admin_inline.admin_gate(cb, AsyncMock())
        assert _find_button(edit, "Заявка на остановку").endswith(":pause:list:0")
        assert "Кампания #765" not in edit.await_args.args[1]
        cb.data = button.rsplit(":", 1)[0] + ":8"
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Нет кампаний на этой странице" in edit.await_args.args[1]
        cb.data = button
        monkeypatch.delenv("GROWTH_YANDEX_TOKEN")
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Проверка записей о ценах недоступна" in edit.await_args.args[1]
        monkeypatch.setenv("GROWTH_YANDEX_TOKEN", "unused-fixture")
        monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "765,766")
        original = gateway._verified_price_copy

        def changed_during_review(account, campaign_id):
            rows = original(account, campaign_id)
            if campaign_id == 766:
                current = current_price("practice_start_7")
                assert change_price("practice_start_7", expected=current, rub=current.rub + 1,
                                    xtr=current.xtr, changed_by=2)
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(gateway, "_verified_price_copy", changed_during_review)
            await admin_inline.admin_gate(cb, AsyncMock())
        assert "Актуальность рекламы не подтверждена" in edit.await_args.args[1]
        # A missing migration is not an empty campaign journal.
        with gateway.db() as conn:
            conn.execute("DROP TABLE growth_apply_executions")
        await admin_inline.admin_gate(cb, AsyncMock())
        assert "Актуальность рекламы не подтверждена" in edit.await_args.args[1]
        assert len(calls) == start, "no provider traffic, including after repricing"

    if case in {"price_before_moderation", "price_before_moderation_measured"}:
        monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "true")
        snapshot = gateway.preview_moderation_candidate(actor=1, campaign_id=765)
        assert snapshot["snapshot"]["ad_text"] == text
        launch = _approve(gateway.create_campaign_change(
            action="campaign_launch", campaign_id=765, actor=1, ad_id=20,
            previous_weekly_minor=50000, weekly_budget_minor=50000, reviewed_moderation=snapshot,
        ))
        creative = stages["Ads"][0]["ResponsiveAd"]
        creative["Texts"] = [{"Text": "Исправлено вручную"}]
        with pytest.raises(direct.CampaignBlocked, match="Текст с ценой изменён вне заявки"):
            gateway.preview_moderation_candidate(actor=1, campaign_id=765)
        creative["Texts"] = [{"Text": text}]
        assert change_price("practice_start_7", expected=before, rub=before.rub + 1, xtr=before.xtr, changed_by=2)
        with pytest.raises(direct.CampaignBlocked, match="Тариф в тексте изменился"):
            gateway.preview_moderation_candidate(actor=1, campaign_id=765)
        with pytest.raises(direct.CampaignBlocked, match="Тариф в тексте изменился"):
            gateway.execute_campaign_change(request_id=launch["id"], actor=1)
        assert state["State"] == "OFF" and stages["Ads"][0]["Status"] == "DRAFT"
        assert ("Ads", "moderate") not in calls


    if case.startswith("price_resume_"):
        state.update(State="SUSPENDED", Status="ACCEPTED", StatusPayment="ALLOWED")
        ad = stages["Ads"][0]
        ad["Status"] = "ACCEPTED"
        candidate = gateway.preview_campaign_control(actor=1, action="campaign_resume", campaign_id=765)
        resume = _approve(gateway.create_campaign_change(
            action="campaign_resume", campaign_id=765, actor=1,
            previous_weekly_minor=50000, weekly_budget_minor=50000, reviewed_control=candidate,
        ))
        if case == "price_resume_changed":
            assert change_price("practice_start_7", expected=before, rub=before.rub + 1, xtr=before.xtr, changed_by=2)
            with pytest.raises(direct.CampaignBlocked, match="Тариф в тексте изменился"):
                gateway.preview_campaign_control(actor=1, action="campaign_resume", campaign_id=765)
        elif case == "price_resume_edited":
            ad["ResponsiveAd"]["Texts"] = [{"Text": "Старая цена вручную"}]
        result = gateway.execute_campaign_change(request_id=resume["id"], actor=1)
        if case in {"price_resume_current", "price_resume_current_measured"}:
            assert result["status"] == "verified" and calls.count("resume") == 1
        else:
            assert result["status"] == "blocked" and "resume" not in calls
            assert state["State"] == "SUSPENDED"


def test_ad_draft_declines_worldwide_targeting_and_landing_switch(test_provider, monkeypatch):
    state, calls = test_provider
    state.update(State="OFF", Status="DRAFT")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE", "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    fields = dict(region_id=47, bid_minor=2500, keyword="аудиокурс", title="Метротерапия", text="Спокойный вечер")
    with pytest.raises(direct.CampaignBlocked):
        gateway.create_campaign_change(action="ad_draft_prepare", campaign_id=765, actor=1, weekly_budget_minor=50000,
                                       ad_draft={**fields, "region_id": "0"})
    row = _approve(gateway.create_campaign_change(action="ad_draft_prepare", campaign_id=765, actor=1,
                                                 weekly_budget_minor=50000, ad_draft=fields))
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/other")
    with pytest.raises(direct.CampaignBlocked, match="Страница объявления изменилась"):
        gateway.execute_campaign_change(request_id=row["id"], actor=1)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["confirmed", "empty", "unavailable", "multiple", "invalid"])
async def test_growth_report_opens_explicit_direct_cabinet_view(test_provider, monkeypatch, kind):
    _, calls = test_provider
    original = direct.requests.post
    edit = AsyncMock()
    answer = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setattr(growth_autopilot, "safe_edit_report", edit)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    monkeypatch.setattr(growth_autopilot, "_report_builder", lambda: lambda _: "Ручная оценка: 999 ₽")

    def reports(url, **kwargs):
        params = kwargs["json"]["params"]
        if params.get("FieldNames") == ["Id", "Name"]:
            calls.append("campaign_choices")
            assert set(params["SelectionCriteria"]["Ids"]) == {765, 766}
            return SimpleNamespace(status_code=200, json=lambda: {
                "result": {"Campaigns": [{"Id": 766, "Name": "Демо"}, {"Id": 765, "Name": "Основная кампания"}]},
            })
        if not url.endswith("/reports"):
            return original(url, **kwargs)
        calls.append("reports")
        assert kwargs["json"]["params"]["SelectionCriteria"]["Filter"][0]["Values"] == ["765"]
        content = b"CampaignId\tImpressions\tClicks\tCost\n"
        if kind == "confirmed":
            content += b"765\t0\t0\t0.00\n"
        return SimpleNamespace(status_code=202 if kind == "unavailable" else 200, content=content)

    monkeypatch.setattr(direct.requests, "post", reports)
    if kind == "multiple":
        monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "765,766")
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False, allowed_perms=None)
    cb = SimpleNamespace(data="admin:growth:autopilot:report:today",
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    await growth_autopilot.run(cb, None, ctx, None)
    button = next(b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard
                  for b in row if "Фактические расходы" in b.text)
    assert calls == []
    cb.data = button.callback_data if kind != "invalid" else "admin:growth:autopilot:direct:100"
    await growth_autopilot.run(cb, None, ctx, None)
    if kind == "invalid":
        assert "1, 7 или 30" in answer.await_args.args[1] and calls == []
    else:
        text = edit.await_args.args[1]
        assert "999" not in text
        expected = {"confirmed": "0.00 ₽", "empty": "не подтверждены",
                    "unavailable": "ещё готовит", "multiple": "Выберите кампанию"}
        assert expected[kind] in text
        assert calls == (["campaign_choices"] if kind == "multiple" else ["get", "reports"])
    if kind == "multiple":
        chosen = next(b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard
                      for b in row if "Основная кампания" in b.text)
        cb.data = chosen.callback_data
        await growth_autopilot.run(cb, None, ctx, None)
        assert calls == ["campaign_choices", "get", "reports"]
        assert "кампания #765" in edit.await_args.args[1]
        one_day = next(b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard
                       for b in row if b.text == "1 дн.")
        assert one_day.callback_data.endswith(":1:765")
        monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "766")
        await growth_autopilot.run(cb, None, ctx, None)
        assert "не входит в список" in edit.await_args.args[1]
        assert calls == ["campaign_choices", "get", "reports"]


@pytest.mark.parametrize("kind", ["ordered", "foreign", "duplicate", "empty", "limit", "malformed"])
def test_direct_chooser_bounds_provider_results(monkeypatch, kind):
    adapter = direct.YandexCampaigns("test", "unused", frozenset(range(100, 112)), 1)
    assert adapter.campaign_choices(16) == ([], False)
    rows = [{"Id": 102, "Name": "   Основная   "}, {"Id": 101, "Name": "Резерв"}]
    if kind == "foreign":
        rows[1] = {"Id": 999, "Name": "Не из этого списка"}
    elif kind == "duplicate":
        rows[1] = rows[0]
    elif kind == "empty":
        rows = []
    elif kind == "malformed":
        rows[0] = None

    def fake_call(self, method, params):
        assert self is adapter and method == "get"
        assert params["SelectionCriteria"]["Ids"] == list(range(100, 108))
        return {"Campaigns": rows, **({"LimitedBy": 2} if kind == "limit" else {})}

    monkeypatch.setattr(direct.YandexCampaigns, "_call", fake_call)
    if kind in {"foreign", "duplicate", "limit", "malformed"}:
        with pytest.raises(direct.CampaignUnconfirmed):
            adapter.campaign_choices(0)
    else:
        expected = [] if kind == "empty" else [(101, "Резерв"), (102, "Основная")]
        assert adapter.campaign_choices(0) == (expected, True)


@pytest.mark.asyncio
async def test_unknown_pause_can_be_reconciled_without_repeating_provider_write(test_provider, monkeypatch):
    state, calls = test_provider
    original = direct.requests.post

    def lost_receipt(url, **kwargs):
        reply = original(url, **kwargs)
        if kwargs["json"]["method"] == "suspend":
            raise requests.Timeout("mock: response lost after suspend")
        return reply

    monkeypatch.setattr(direct.requests, "post", lost_receipt)
    row = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "unknown"
    pending = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    with pytest.raises(direct.CampaignBlocked, match="ждёт сверки"):
        gateway.execute_campaign_change(request_id=pending["id"], actor=1)
    assert calls == ["get", "suspend"]
    with pytest.raises(PermissionError):
        gateway.reconcile_campaign_change(request_id=row["id"], actor=777)
    assert calls == ["get", "suspend"]
    state["State"] = "ON"
    with pytest.raises(direct.CampaignUnconfirmed, match="не подтвердил остановку"):
        gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
    state["State"] = "SUSPENDED"
    edit = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={gateway.campaign_action_permission("campaign_pause")})
    cb = SimpleNamespace(data="admin:growth:autopilot:campaigns",
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    await growth_autopilot.run(cb, None, ctx, None)
    button = next(b for buttons in edit.await_args.kwargs["reply_markup"].inline_keyboard
                  for b in buttons if b.text == f"Сверить в Директе #{row['id']}")
    cb.data = button.callback_data
    await growth_autopilot.run(cb, None, ctx, None)
    assert "Повторное действие не отправлялось" in edit.await_args.args[1]
    with pytest.raises(direct.CampaignBlocked, match="не ожидает сверки"):
        gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
    assert calls == ["get", "suspend", "get", "get"]

    with gateway.db() as conn:
        assert conn.execute(
            "SELECT status FROM growth_apply_executions WHERE request_id=?", (row["id"],),
        ).fetchone()["status"] == "verified"
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM growth_apply_audit WHERE request_id=? AND event_type='execution_reconciled'",
            (row["id"],),
        ).fetchone()["n"] == 1


def test_reconcile_budget_requires_exact_amount_and_account_binding(test_provider, monkeypatch):
    state, calls = test_provider
    original = direct.requests.post
    state["State"] = "SUSPENDED"

    def lost_receipt(url, **kwargs):
        reply = original(url, **kwargs)
        if kwargs["json"].get("method") == "update":
            raise requests.Timeout("mock: response lost after budget update")
        return reply

    monkeypatch.setattr(direct.requests, "post", lost_receipt)
    row = _approve(gateway.create_campaign_change(
        action="budget_change", campaign_id=765, actor=1, previous_weekly_minor=50000, weekly_budget_minor=55000,
    ))
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "unknown"
    with monkeypatch.context() as settings:
        settings.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "a-different-account")
        with pytest.raises(direct.CampaignBlocked, match="не совпадают"):
            gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
    assert calls == ["get", "update"]
    with monkeypatch.context() as settings:
        settings.setitem(state, "Currency", "USD")
        with pytest.raises(direct.CampaignUnconfirmed, match="бюджет не подтверждён"):
            gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
    result = gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
    assert result["weekly_budget_minor"] == 55000 and result["observed_only"] is True
    assert calls == ["get", "update", "get", "get"]



@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["direct:7", "apply:recheck:42"])
async def test_direct_provider_data_never_shown_in_admin_group(test_provider, monkeypatch, route):
    _, calls = test_provider
    edit = AsyncMock()
    answer = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    ctx = AdminCtx(uid=3, roles={"admin"}, staff_kb=None, is_superadmin=True, allowed_perms=None)
    cb = SimpleNamespace(data=f"admin:growth:autopilot:{route}",
                         message=SimpleNamespace(chat=SimpleNamespace(type="supergroup")))
    assert await growth_autopilot.run(cb, None, ctx, None)
    assert "только в личном чате" in answer.await_args.args[1]
    assert calls == []
    edit.assert_not_awaited()


def _find_button(mock, name):
    return next(
        button.callback_data for row in mock.await_args.kwargs["reply_markup"].inline_keyboard
        for button in row if button.text == name
    )


def _ad_ideas():
    return [
        {"name": "Пауза во время дня", "angle": "Предложить короткую паузу", "keyword": "аудио для перерыва",
         "title": "Пауза в середине дня", "text": "Послушайте аудиопрактику в своём темпе"},
        {"name": "Привычки в дороге", "angle": "Познакомить с практиками в поездке", "keyword": "аудио в дороге",
         "title": "Пауза по дороге", "text": "Выберите аудио для спокойной поездки"},
    ]


@pytest.mark.parametrize("kind", [
    "valid", "off", "no_reply", "wrong_type", "extra_key", "duplicate", "too_long",
    "promises", "hidden_markup", "operators", "bad_json", "huge_output", "long_name",
    "provider_error", "nested", "non_text",
])
def test_direct_ai_uses_canonical_client_and_rejects_unsuitable_output(monkeypatch, kind):
    import json
    from services import ai_copywriter as service

    ideas = _ad_ideas()
    if kind == "extra_key":
        ideas[0]["weekly_budget_minor"] = 100000
    elif kind == "duplicate":
        ideas[1]["keyword"] = ideas[0]["keyword"].upper()
    elif kind == "promises":
        ideas[0]["text"] = "Гарантируем лечение"
    elif kind == "hidden_markup":
        ideas[0]["title"] += "\u202e"
    elif kind == "too_long":
        ideas[0]["text"] = "Очень длинное предложение. " * 4
    elif kind == "long_name":
        ideas[0]["name"] = "Длинное название " * 6
    elif kind == "operators":
        ideas[0]["keyword"] = "пауза -отдых"
    elif kind == "wrong_type":
        ideas[0]["keyword"] = None
    raw = {
        "no_reply": None, "bad_json": "не JSON", "huge_output": " " * 4001,
        "nested": "[" * 1100 + "]" * 1100, "non_text": ideas,
    }.get(kind, json.dumps(ideas))
    client = SimpleNamespace(chat=Mock(return_value=raw, side_effect=AttributeError if kind == "provider_error" else None))
    monkeypatch.setattr(service.OpenAIClient, "from_settings", lambda: None if kind == "off" else client)
    assert service.suggest_direct_ads() == (ideas if kind == "valid" else [])
    if kind == "valid":
        prompt = client.chat.call_args.kwargs["messages"]
        assert [item["role"] for item in prompt] == ["system", "user"]
        assert "не применяются автоматически" in prompt[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manual", "ai", "unavailable", "revoked"])
async def test_ad_draft_button_creates_review_request_without_direct_write(test_provider, monkeypatch, kind):
    import json

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_draft as form
    from handlers import admin_inline

    _, calls = test_provider
    edit = AsyncMock()
    answer = AsyncMock()
    monkeypatch.setattr(form, "safe_edit", edit)
    monkeypatch.setattr(form, "safe_answer_callback", answer)
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE", "true")
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission("campaign_create")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx if uid == ctx.uid else None)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    chat = SimpleNamespace(type="private")
    sent = AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in range(100, 105)])
    cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=1),
                         message=SimpleNamespace(chat=chat, answer=sent))
    await admin_inline.admin_gate(cb, state)
    button = next(b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard
                  for b in row if b.text == "Новый черновик Директа")
    cb.data = button.callback_data
    await admin_inline.admin_gate(cb, state)
    assert "названием" in sent.await_args.args[0]

    async def reply(text, message_id):
        await admin_inline.admin_campaign_draft_input(
            SimpleNamespace(chat=chat, text=text, from_user=SimpleNamespace(id=1), answer=sent,
                            reply_to_message=SimpleNamespace(message_id=message_id)), state,
        )

    await reply("Не ответ на форму", 99)
    assert sent.await_count == 1
    if kind == "manual":
        await reply("Практики в декабре", 100)
        expected = "Практики в декабре"
    else:
        def suggest():
            if kind == "revoked":
                monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
            return [] if kind == "unavailable" else _ad_ideas()
        monkeypatch.setattr(form, "suggest_direct_ads", suggest)
        cb.data = _find_button(edit, "ИИ: идеи кампаний")
        await admin_inline.admin_gate(cb, state)
        assert not calls and not gateway.apply_gateway_snapshot()["latest"]
        if kind == "revoked":
            assert "Привычки в дороге" not in edit.await_args.args[1] and "права" in edit.await_args.args[1]
            return
        if kind == "unavailable":
            assert "не вернул" in edit.await_args.args[1]
            await reply("Практики в декабре", 100)
            expected = "Практики в декабре"
        else:
            assert "короткую паузу" in edit.await_args.args[1]
            cb.data = _find_button(edit, "Взять идею 2")
            await admin_inline.admin_gate(cb, state)
            expected = "Привычки в дороге"
    assert "в рублях" in sent.await_args.args[0]
    await reply("-10", 101)
    assert "положительная" in sent.await_args.args[0]
    await reply("500,50", 102)
    dates = sent.await_args.kwargs["reply_markup"].inline_keyboard
    cb.data = dates[0][1].callback_data
    await admin_inline.admin_gate(cb, state)
    assert "500.50 ₽" in edit.await_args.args[1] and expected in edit.await_args.args[1]
    assert gateway.apply_gateway_snapshot()["latest"] == [] and calls == []
    cb.data = edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    assert len(cb.data.encode()) <= 64
    submit = cb.data
    await admin_inline.admin_gate(cb, state)
    assert "В Директ ничего не отправлено" in edit.await_args.args[1]
    latest = gateway.apply_gateway_snapshot()["latest"]
    assert len(latest) == 1
    assert latest[0]["action_type"] == "campaign_create" and latest[0]["status"] == "pending_review"
    cb.data = submit
    await admin_inline.admin_gate(cb, state)
    assert "устарел" in answer.await_args.args[1]
    assert len(gateway.apply_gateway_snapshot()["latest"]) == 1 and calls == []
    def read_payload(request):
        with gateway.db() as conn:
            row = conn.execute("SELECT payload_json FROM growth_apply_requests WHERE id=?", (request["id"],)).fetchone()
        return json.loads(row["payload_json"])

    if kind != "ai":
        assert "brief_title" not in read_payload(latest[0])
        return

    from handlers import admin_campaign_prepare as preparation

    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")

    selected = _ad_ideas()[1]
    creation = latest[0]
    assert read_payload(creation)["brief_title"] == selected["title"]
    assert gateway._verified_draft_idea("test-agency", 765) is None
    _approve(creation)
    observed = {}

    def provider(url, *, json, **_kwargs):
        method = json["method"]
        calls.append(method)
        if method == "add":
            assert url.endswith("/campaigns") and calls == ["add"]
            item, = json["params"]["Campaigns"]
            assert set(item) == {"Name", "StartDate", "TimeZone", "UnifiedCampaign"}
            observed.update(item, Id=765, Type="UNIFIED_CAMPAIGN", State="OFF", Status="DRAFT", Currency="RUB")
            observed["UnifiedCampaign"]["WeeklyBudgetRollover"] = None
            result = {"AddResults": [{"Id": 765}]}
        else:
            assert method == "get"
            if url.endswith("/campaigns"):
                assert json["params"]["SelectionCriteria"]["Ids"] == [765]
                result = {"Campaigns": [observed]}
            elif url.endswith("/adgroups"):
                result = {"AdGroups": []}
            else:
                assert url.endswith("/dictionaries")
                result = {"GeoRegions": [{"GeoRegionId": 47, "GeoRegionName": "Нижний Новгород", "ParentId": None}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", provider)
    proof = gateway.execute_campaign_change(request_id=creation["id"], actor=1)
    assert proof["draft"] is True and proof["state"] == "OFF" and calls == ["add", "get"]
    assert gateway._verified_draft_idea("another-account", 765) is None
    assert gateway._verified_draft_idea("test-agency", 766) is None
    with pytest.raises(PermissionError):
        gateway.preview_ad_preparation(actor=9, campaign_id=765)

    # Start with a new FSM, as if the operator returned another day. Reuse
    # only the chosen brief, no additional model call or provider write.
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    sent.side_effect = [SimpleNamespace(message_id=i) for i in range(200, 220)]
    monkeypatch.setattr(preparation, "safe_edit", edit)
    monkeypatch.setattr(preparation, "safe_answer_callback", answer)
    model = Mock(side_effect=AssertionError("reusing the draft must not call AI"))
    monkeypatch.setattr(preparation, "suggest_direct_ads", model)
    cb.data = preparation.PREFIX + ":pick:765"
    await admin_inline.admin_gate(cb, state)
    assert selected["angle"] in edit.await_args.args[1]

    async def prep_reply(text, message_id):
        await admin_inline.admin_campaign_prepare_input(
            SimpleNamespace(chat=chat, text=text, from_user=SimpleNamespace(id=1), answer=sent,
                            reply_to_message=SimpleNamespace(message_id=message_id)), state,
        )

    await prep_reply("Нижний Новгород", 200)
    cb.data = sent.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await admin_inline.admin_gate(cb, state)
    await prep_reply("25,50", 202)
    cb.data = _find_button(sent, "Взять идею черновика")
    assert len(cb.data.encode()) <= 64
    await admin_inline.admin_gate(cb, state)
    for key in ("keyword", "title", "text"):
        assert selected[key] in sent.await_args.args[0]
    # The approved brief and the live package catalogue are separate sources.
    # A price change after preview must reissue the review without replacing the brief.
    from services.practice_package_prices import change_price, current_price
    from services.practice_token_contract import public_practice_packages

    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    package = public_practice_packages()[0]
    before = current_price(package.package_id)
    first_preview = _find_button(sent, "Подать заявку")
    cb.data = _find_button(sent, "Добавить цену пакета")
    await admin_inline.admin_gate(cb, state)
    cb.data = _find_button(edit, f"{package.title} · {before.rub} ₽")
    await admin_inline.admin_gate(cb, state)
    assert f"{selected['text']} · {before.rub} ₽" in sent.await_args.args[0]
    cb.data = first_preview
    await admin_inline.admin_gate(cb, state)
    assert len(gateway.apply_gateway_snapshot()["latest"]) == 1
    old_price_submit = _find_button(sent, "Подать заявку")
    assert change_price(package.package_id, expected=before, rub=before.rub + 1, xtr=before.xtr, changed_by=2)
    cb.data = old_price_submit
    await admin_inline.admin_gate(cb, state)
    assert len(gateway.apply_gateway_snapshot()["latest"]) == 1
    assert f"{selected['text']} · {before.rub + 1} ₽" in sent.await_args.args[0]
    cb.data = _find_button(sent, "Подать заявку")
    assert cb.data != old_price_submit
    await admin_inline.admin_gate(cb, state)
    prepared = gateway.apply_gateway_snapshot()["latest"][0]
    details = read_payload(prepared)
    assert (prepared["action_type"], prepared["status"], prepared["target_ref"]) == ("ad_draft_prepare", "pending_review", "765")
    assert (details["keyword"], details["ad_title"], details["ad_text"]) == (
        selected["keyword"], selected["title"], f"{selected['text']} · {before.rub + 1} ₽",
    )
    assert details["ad_text_template"] == f"{selected['text']} · [[price:{package.package_id}:rub]]"
    assert details["bid_minor"] == 2550 and details["region_id"] == 47
    assert calls.count("add") == 1 and {"add", "get"} == set(calls)
    model.assert_not_called()



@pytest.mark.asyncio
async def test_draft_requires_current_right_private_chat_and_uncancelled_form(test_provider, monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_draft as form
    from handlers.admin_inline_states import AdminManageState

    _, calls = test_provider
    edit = AsyncMock()
    answer = AsyncMock()
    monkeypatch.setattr(form, "safe_edit", edit)
    monkeypatch.setattr(form, "safe_answer_callback", answer)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False, allowed_perms=None)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    chat = SimpleNamespace(type="supergroup")
    sent = AsyncMock(return_value=SimpleNamespace(message_id=100))
    cb = SimpleNamespace(data=form.PREFIX + ":start", message=SimpleNamespace(chat=chat, answer=sent))
    await form.run(cb, state, ctx)
    assert "только в личном" in answer.await_args.args[1] and await state.get_state() is None

    chat.type = "private"
    await state.set_state(AdminManageState.waiting_sales_note)
    await form.run(cb, state, ctx)
    assert "другой ввод" in answer.await_args.args[1]
    await state.set_state(None)
    await form.run(cb, state, ctx)
    cancel = _find_button(edit, "Отмена")
    token = cancel.rsplit(":", 1)[-1]
    cb.data = f"{form.PREFIX}:submit:{token}"
    await form.run(cb, state, ctx)
    assert "Сначала заполните" in answer.await_args.args[1]
    cb.data = cancel
    await form.run(cb, state, ctx)
    assert await state.get_state() is None and "не создана" in edit.await_args.args[1]
    cb.data = form.PREFIX + ":start"
    await form.run(cb, state, ctx)
    monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
    await form.handle_text(SimpleNamespace(chat=chat, text="Практики", from_user=SimpleNamespace(id=1),
                                          answer=sent, reply_to_message=SimpleNamespace(message_id=100)), state)
    assert "Нет права" in sent.await_args.args[0]
    assert await state.get_state() is None and calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reached", "reached_no_perm", "partial_reached", "partial", "none", "first_day", "waiting", "foreign", "duplicates",
                                  "currency", "missing_campaign", "zero", "no_threshold", "bad_threshold"])
async def test_monthly_account_spend_via_admin_without_confusing_partial_and_zero(test_provider, monkeypatch, kind):
    from datetime import datetime, timezone

    found = []
    first_day = datetime(2026, 12, 31, 21, tzinfo=timezone.utc)  # January 1 in Moscow
    normal_day = datetime(2026, 12, 19, 21, tzinfo=timezone.utc)  # December 20 in Moscow
    monkeypatch.setattr("services.growth_autopilot._utc_now", lambda: first_day if kind == "first_day" else normal_day)
    monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "766,765")
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", {"no_threshold": "", "bad_threshold": "-1"}.get(kind, "1000"))
    edit = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setattr(growth_autopilot, "safe_edit_report", edit)
    monkeypatch.setattr(growth_autopilot, "_report_builder", lambda: lambda _: "Ручной расход 999 ₽")

    def report(url, *, json, **_):
        if url.endswith("/campaigns"):
            found.append("get")
            assert json == {"method": "get", "params": {"SelectionCriteria": {"Ids": [765, 766]}, "FieldNames": ["Id", "Currency"]}}
            campaigns = [{"Id": 765, "Currency": "RUB"}, {"Id": 766, "Currency": "RUB"}]
            if kind == "currency":
                campaigns[1]["Currency"] = "USD"
            if kind == "missing_campaign":
                campaigns.pop()
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": campaigns}})
        found.append("report")
        assert url.endswith("/reports")
        assert json["params"]["SelectionCriteria"] == {
            "DateFrom": "2026-12-01", "DateTo": "2026-12-19",
            "Filter": [{"Field": "CampaignId", "Operator": "IN", "Values": ["765", "766"]}],
        }
        assert json["params"]["IncludeVAT"] == json["params"]["IncludeSubscriptionDiscount"] == "YES"
        body = {
            "partial": b"765\t1\t1\t2.00\n",
            "partial_reached": b"765\t10\t1\t10.04\n",
            "none": b"",
            "foreign": b"999\t1\t1\t0.00\n",
            "duplicates": b"765\t1\t1\t2.00\n765\t1\t1\t3.00\n",
            "zero": b"765\t0\t0\t0.00\n766\t0\t0\t0.00\n",
        }.get(kind, b"765\t10\t2\t9.01\n766\t8\t1\t1.03\n")
        return SimpleNamespace(status_code=202 if kind == "waiting" else 200,
                               content=b"CampaignId\tImpressions\tClicks\tCost\n" + body)

    monkeypatch.setattr(direct.requests, "post", report)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False, allowed_perms=None if kind == "reached_no_perm" else {gateway.campaign_action_permission("campaign_pause")})
    cb = SimpleNamespace(data="admin:growth:autopilot:report:today",
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    await growth_autopilot.run(cb, None, ctx, None)
    button = next(b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard
                  for b in row if "Расход с начала месяца" in b.text)
    assert found == []
    cb.data = button.callback_data
    await growth_autopilot.run(cb, None, ctx, None)
    text = edit.await_args.args[1]
    expected = {
        "reached": "Подтверждённый расход достиг порога", "reached_no_perm": "достиг порога",
        "partial_reached": "достиг порога", "partial": "нельзя определить", "none": "Расход не подтверждён",
        "first_day": "ещё нет завершённых дней", "waiting": "ещё готовит", "foreign": "не подтверждены",
        "duplicates": "не подтверждены", "currency": "подтвердить валюту", "missing_campaign": "Не подтверждён полный список",
        "zero": "Расход по отчёту с НДС и с учётом абонемента: 0.00 ₽", "no_threshold": "Порог наблюдения не настроен",
        "bad_threshold": "Порог наблюдения задан некорректно",
    }
    assert expected[kind].lower() in text.lower() and "999 ₽" not in text
    assert found == ([] if kind == "first_day" else ["get"] if kind in {"currency", "missing_campaign"} else ["get", "report"])
    controls = edit.await_args.kwargs["reply_markup"].inline_keyboard
    has_pause = any(b.text == "Заявка на остановку" for row in controls for b in row)
    assert has_pause == (kind in {"reached", "partial_reached"})
    assert not gateway.apply_gateway_snapshot()["latest"]
    if kind == "reached":
        assert "10.04 ₽" in text and "Это не весь кабинет" in text
    elif kind == "partial":
        assert "Только подтверждённая часть" in text and "2.00 ₽" in text and "1 из 2" in text
    elif kind == "none":
        assert ": 0.00 ₽" not in text



@pytest.mark.asyncio
@pytest.mark.parametrize("actor, scopes, reached", [(3, [765, 766], True), (1, [765], False)])
async def test_monthly_threshold_shows_full_account_only_to_owner(test_provider, monkeypatch, actor, scopes, reached):
    from datetime import datetime, timezone

    monkeypatch.setattr("services.growth_autopilot._utc_now",
                        lambda: datetime(2026, 12, 19, 21, tzinfo=timezone.utc))
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "1000")
    edit = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    requests_seen = []

    def provider(url, *, json, **_):
        requests_seen.append(url.rsplit("/", 1)[-1])
        selection = json["params"]["SelectionCriteria"]
        if url.endswith("/campaigns"):
            if actor == 3:
                assert "ARCHIVED" in selection["States"] and "Ids" not in selection
            else:
                assert selection == {"Ids": [765]}
            return SimpleNamespace(status_code=200,
                                   json=lambda: {"result": {"Campaigns": [
                                       {"Id": campaign, "Currency": "RUB"} for campaign in scopes]}})
        assert url.endswith("/reports")
        assert selection["DateTo"] == ("2026-12-20" if actor == 3 else "2026-12-19")
        assert selection["Filter"][0]["Values"] == [str(campaign) for campaign in scopes]
        report = b"CampaignId\tImpressions\tClicks\tCost\n765\t15\t1\t3.00\n"
        if actor == 3:
            report += b"766\t12\t3\t8.00\n"
        return SimpleNamespace(status_code=200, content=report)

    monkeypatch.setattr(direct.requests, "post", provider)
    ctx = AdminCtx(uid=actor, roles={"marketing"}, staff_kb=None, is_superadmin=actor == 3,
                   allowed_perms={gateway.campaign_action_permission("campaign_pause")})
    cb = SimpleNamespace(data=growth_autopilot._DIRECT_REPORT + ":month",
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    await growth_autopilot.run(cb, None, ctx, None)
    report = edit.await_args.args[1]
    assert ("11.00 ₽" in report and "Кабинет целиком" in report) == reached
    assert ("3.00 ₽" in report and "Это не весь кабинет" in report) != reached
    keyboard = edit.await_args.kwargs["reply_markup"].inline_keyboard
    assert any("Заявка на остановку" == button.text for row in keyboard for button in row) == reached
    assert requests_seen == ["campaigns", "reports"]
    assert not gateway.apply_gateway_snapshot()["latest"]

@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approved", "changed_copy", "changed_budget", "stale", "group", "revoked",
                                  "different_account", "policy_off", "multiple_ads", "cancel", "unknown_callback",
                                  "lost_reply", "lost_reply_changed"])
async def test_moderation_buttons_bind_preview_and_never_bypass_gateway(test_provider, monkeypatch, kind):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_launch as launch, admin_inline

    campaign, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "false" if kind == "policy_off" else "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    campaign.update(State="OFF", Status="DRAFT", Name="Метротерапия · декабрь")
    original = direct.requests.post
    copy = {"Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}],
            "Href": "https://metrotherapy.ru/listen", "AdImages": None, "VideoExtensions": None}
    ad = {"Id": 27, "CampaignId": 765, "AdGroupId": 25, "Status": "DRAFT",
          "Type": "RESPONSIVE_AD", "State": "OFF", "ResponsiveAd": copy}
    group = {"Id": 25, "CampaignId": 765, "Type": "UNIFIED_AD_GROUP",
             "RegionIds": [47], "UnifiedAdGroup": {"OfferRetargeting": "NO"}}
    phrase = {"Id": 56, "AdGroupId": 25, "CampaignId": 765, "Status": "DRAFT",
              "Keyword": "аудио для отдыха", "Bid": 25_000_000}

    def fixture(url, *, json, **kwargs):
        if url.endswith("/reports"):
            return original(url, json=json, **kwargs)
        method = json["method"]
        if url.endswith("/campaigns"):
            if json["params"]["FieldNames"] == ["Id", "Name"]:
                calls.append("list")
                assert json["params"]["SelectionCriteria"]["Ids"] == [765]
                return SimpleNamespace(status_code=200, json=lambda: {"result": {
                    "Campaigns": [{"Id": 765, "Name": campaign["Name"]}],
                }})
            return original(url, json=json, **kwargs)
        calls.append(method)
        if url.endswith("/adgroups"):
            assert method == "get"
            data = {"AdGroups": [group]}
        elif url.endswith("/keywords"):
            assert method == "get"
            data = {"Keywords": _search_keyword_rows(phrase)}
        elif url.endswith("/audiencetargets"):
            assert method == "get"
            data = {"AudienceTargets": []}
        elif method == "moderate":
            assert json["params"]["SelectionCriteria"]["Ids"] == [27]
            ad["Status"] = "MODERATION"
            if kind.startswith("lost_reply"):
                campaign["Status"] = "MODERATION"
                if kind == "lost_reply_changed":
                    copy["Texts"] = [{"Text": "Изменено в рекламном кабинете"}]
                raise requests.Timeout("mock: moderation accepted but response lost")
            data = {"ModerateResults": [{"Id": 27}]}
        else:
            assert method == "get" and url.endswith("/ads")
            data = {"Ads": [ad, {**ad, "Id": 28}] if kind == "multiple_ads" else [ad]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": data})

    monkeypatch.setattr(direct.requests, "post", fixture)
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(launch, "safe_edit", edit)
    monkeypatch.setattr(launch, "safe_answer_callback", answer)
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission("campaign_launch")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx if uid == ctx.uid else None)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=1),
                         message=SimpleNamespace(chat=SimpleNamespace(type="supergroup" if kind == "group" else "private")))
    await admin_inline.admin_gate(cb, state)
    entry = next(b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard
                 for b in row if b.text == "Заявка на модерацию")
    assert calls == []
    cb.data = entry.callback_data if kind != "unknown_callback" else f"{launch.PREFIX}:unknown"
    await admin_inline.admin_gate(cb, state)
    if kind in {"policy_off", "unknown_callback", "group"}:
        assert calls == [] and answer.await_count == 1
        return

    target = edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert "Метротерапия · декабрь" in target.text and calls == ["list"]
    cb.data = target.callback_data
    await admin_inline.admin_gate(cb, state)
    if kind == "multiple_ads":
        assert "ровно одно" in answer.await_args.args[1] and gateway.apply_gateway_snapshot()["latest"] == []
        return
    assert "500.00 ₽" in edit.await_args.args[1] and "Спокойный вечер" in edit.await_args.args[1]
    assert "может начать показы" in edit.await_args.args[1]
    assert gateway.apply_gateway_snapshot()["latest"] == [] and "moderate" not in calls
    markup = edit.await_args.kwargs["reply_markup"]
    cb.data = next(b.callback_data for row in markup.inline_keyboard for b in row
                   if b.text == ("Отмена" if kind == "cancel" else "Подать заявку"))
    assert len(cb.data.encode()) <= 64
    if kind == "changed_copy":
        copy["Titles"] = [{"Title": "Другой текст"}]
    elif kind == "changed_budget":
        campaign["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] = 550_000_000
    elif kind == "stale":
        monkeypatch.setattr(launch, "time", lambda: 10**12)
    elif kind == "revoked":
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
    elif kind == "different_account":
        monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "other-cabinet")

    await admin_inline.admin_gate(cb, state)
    latest = gateway.apply_gateway_snapshot()["latest"]
    assert "moderate" not in calls
    if kind == "cancel":
        assert latest == [] and "отменена" in edit.await_args.args[1]
    elif kind.startswith("lost_reply"):
        request = _approve(latest[0])
        assert gateway.execute_campaign_change(request_id=request["id"], actor=1)["status"] == "unknown"
        with pytest.raises(direct.CampaignBlocked):
            gateway.execute_campaign_change(request_id=request["id"], actor=1)
        if kind == "lost_reply_changed":
            with pytest.raises(direct.CampaignUnconfirmed, match="не совпадает"):
                gateway.reconcile_campaign_change(request_id=request["id"], actor=1)
            assert gateway.apply_gateway_snapshot()["latest"][0]["execution_status"] == "unknown"
        else:
            campaign["Status"], ad["Status"] = "DRAFT", "DRAFT"
            with pytest.raises(direct.CampaignUnconfirmed):
                gateway.reconcile_campaign_change(request_id=request["id"], actor=1)
            campaign["Status"], ad["Status"] = "ACCEPTED", "MODERATION"
            with pytest.raises(direct.CampaignUnconfirmed):
                gateway.reconcile_campaign_change(request_id=request["id"], actor=1)
            campaign["Status"] = "MODERATION"
            cb.data = "admin:growth:autopilot:campaigns"
            await growth_autopilot.run(cb, None, ctx, None)
            button = next(b for buttons in edit.await_args.kwargs["reply_markup"].inline_keyboard
                          for b in buttons if b.text == f"Сверить в Директе #{request['id']}")
            cb.data = button.callback_data
            await growth_autopilot.run(cb, None, ctx, None)
            response = edit.await_args.args[1]
            assert "объявление #27 на модерации" in response and "Повторное действие не отправлялось" in response
            assert "Фактические показы не подтверждены" in response
            assert gateway.apply_gateway_snapshot()["latest"][0]["execution_status"] == "verified"
        assert calls.count("moderate") == 1 and "resume" not in calls
    elif kind != "approved":
        assert latest == [] and answer.await_count == 1
    else:
        assert len(latest) == 1 and latest[0]["status"] == "pending_review"
        request = latest[0]
        with pytest.raises(direct.CampaignBlocked, match="согласование отсутствует"):
            gateway.execute_campaign_change(request_id=request["id"], actor=1)
        _approve(request)
        assert "moderate" not in calls
        result = gateway.execute_campaign_change(request_id=request["id"], actor=1)
        assert result["moderation"] == "MODERATION"
        assert calls.count("moderate") == 1 and "resume" not in calls
        await admin_inline.admin_gate(cb, state)
        assert "устарела" in answer.await_args.args[1]


@pytest.mark.parametrize("kind", ["approved", "pending_video", "foreign_video", "existing_video",
                                  "lost_update_reply", "wrong_update", "changed_before_moderation"])
def test_ready_video_attachment_and_moderation_share_review_gateway(test_provider, monkeypatch, kind):
    campaign, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", "true")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    campaign.update(State="OFF", Status="DRAFT")
    original = direct.requests.post
    copy = {"Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}],
            "Href": "https://metrotherapy.ru/listen", "AdImages": None,
            "VideoExtensions": {"Items": [{"CreativeId": 123}]} if kind == "existing_video" else None}
    ad = {"Id": 27, "CampaignId": 765, "AdGroupId": 25, "Status": "DRAFT",
          "Type": "RESPONSIVE_AD", "State": "OFF", "ResponsiveAd": copy}
    group = {"Id": 25, "CampaignId": 765, "Type": "UNIFIED_AD_GROUP",
             "RegionIds": [47], "UnifiedAdGroup": {"OfferRetargeting": "NO"}}
    phrase = {"Id": 56, "AdGroupId": 25, "CampaignId": 765, "Status": "DRAFT",
              "Keyword": "аудио для отдыха", "Bid": 25_000_000}

    def fixture(url, *, json, **kwargs):
        method = json["method"]
        if url.endswith("/campaigns"):
            return original(url, json=json, **kwargs)
        calls.append(method + " " + url.rsplit("/", 1)[-1])
        if url.endswith("/advideos"):
            assert method == "get" and json["params"]["SelectionCriteria"]["Ids"] == ["ready-video"]
            data = {"AdVideos": [{"Id": "foreign-video" if kind == "foreign_video" else "ready-video",
                                   "Status": "CONVERTING" if kind == "pending_video" else "READY"}]}
        elif url.endswith("/creatives"):
            assert method == "add"
            assert json["params"] == {"Creatives": [{"VideoExtensionCreative": {"VideoId": "ready-video"}}]}
            data = {"AddResults": [{"Id": 311}]}
        elif url.endswith("/adgroups"):
            assert method == "get"
            data = {"AdGroups": [group]}
        elif url.endswith("/keywords"):
            assert method == "get"
            data = {"Keywords": _search_keyword_rows(phrase)}
        elif url.endswith("/audiencetargets"):
            assert method == "get"
            data = {"AudienceTargets": []}
        elif method == "update":
            assert json["params"] == {"Ads": [{"Id": 27, "ResponsiveAd": {"VideoExtensionIds": {"Items": [311]}}}]}
            copy["VideoExtensions"] = {"Items": [{"CreativeId": 311}]}
            if kind == "lost_update_reply":
                raise requests.Timeout("mock: response lost after video attachment")
            data = {"UpdateResults": [{"Id": 29 if kind == "wrong_update" else 27}]}
        elif method == "moderate":
            assert json["params"]["SelectionCriteria"]["Ids"] == [27]
            ad["Status"] = "MODERATION"
            data = {"ModerateResults": [{"Id": 27}]}
        else:
            assert method == "get" and "VideoExtensions" in json["params"]["ResponsiveAdFieldNames"]
            data = {"Ads": [ad]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": data})

    monkeypatch.setattr(direct.requests, "post", fixture)

    def request_video():
        return gateway.create_campaign_change(
            action="creative_attach", campaign_id=765, actor=1, ad_id=27, video_id="ready-video",
        )

    if kind in {"pending_video", "foreign_video"}:
        with pytest.raises(direct.CampaignBlocked, match="готовность"):
            request_video()
        assert calls == ["get advideos"] and gateway.apply_gateway_snapshot()["latest"] == []
        return
    row = _approve(request_video())
    assert calls == ["get advideos"]
    assert gateway.preview_campaign_execution(request_id=row["id"], actor=1)["video_id"] == "ready-video"
    evidence = gateway.execute_campaign_change(request_id=row["id"], actor=1)
    if kind == "existing_video":
        assert evidence["status"] == "blocked" and "add creatives" not in calls
        return
    if kind in {"lost_update_reply", "wrong_update"}:
        assert evidence["status"] == "unknown"
        assert calls.count("update ads") == calls.count("add creatives") == 1
        with pytest.raises(direct.CampaignBlocked, match="ждёт сверки"):
            gateway.execute_campaign_change(request_id=row["id"], actor=1)
        assert gateway.apply_gateway_snapshot()["latest"][0]["attachment_reconciliation"] is True
        copy["VideoExtensions"] = None
        with pytest.raises(direct.CampaignBlocked, match="не соответствует"):
            gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
        copy["VideoExtensions"] = {"Items": [{"CreativeId": 311}]}
        reconciled = gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
        assert reconciled["video_attached"] and reconciled["observed_only"]
        assert calls.count("update ads") == calls.count("add creatives") == 1
        return
    assert evidence["status"] == "verified" and evidence["video_creative_id"] == 311
    assert "moderate ads" not in calls
    with pytest.raises(direct.CampaignBlocked, match="Поиск Директа не показывает"):
        gateway.preview_moderation_candidate(actor=1, campaign_id=765)
    launch = dict(action="campaign_launch", campaign_id=765, actor=1, ad_id=27, weekly_budget_minor=50000,
                  previous_weekly_minor=50000)
    with pytest.raises(direct.CampaignBlocked, match="Поиск Директа не показывает"):
        gateway.create_campaign_change(**launch)
    assert all(r["action_type"] != "campaign_launch" for r in gateway.apply_gateway_snapshot()["latest"])

    # Simulate a launch approval saved by the old UI. The execution owner
    # must enforce the same restriction without trusting the old approval.
    with monkeypatch.context() as legacy:
        legacy.setattr(direct, "require_direct_moderation_placement", lambda _: None)
        submission = _approve(gateway.create_campaign_change(**launch))
    if kind == "changed_before_moderation":
        copy["VideoExtensions"] = {"Items": [{"CreativeId": 999}]}
    outcome = gateway.execute_campaign_change(request_id=submission["id"], actor=1)
    assert outcome["status"] == "blocked" and "moderate ads" not in calls and "resume" not in calls
    assert ad["Status"] == "DRAFT" and campaign["State"] == "OFF"
    if kind == "changed_before_moderation":
        assert "не совпадает" in outcome["reason"]
    else:
        assert "Поиск Директа не показывает" in outcome["reason"]
        # Historical moderation remains observable; a receipt is not a view.
        import json
        campaign["Status"] = ad["Status"] = "MODERATION"
        readback = direct.YandexCampaigns.from_env().reconcile_moderation(765, json.loads(submission["payload_json"]))
        assert readback["moderation"] == "MODERATION" and readback["observed_only"] is True
        assert "moderate ads" not in calls


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["requested", "unready", "bad_args", "no_visual_right", "group"])
async def test_video_request_is_private_and_never_mutates_from_command(test_provider, monkeypatch, kind):
    from handlers import admin_visual_creatives

    _, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", "true")
    monkeypatch.setattr(admin_visual_creatives, "_can_use_visual_creatives", lambda uid: uid == 1 and kind != "no_visual_right")

    def get_only(url, *, json, **_):
        assert url.endswith("/advideos") and json["method"] == "get"
        calls.append("get")
        data = {"AdVideos": [{"Id": "ready-video", "Status": "NEW" if kind == "unready" else "READY"}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": data})

    monkeypatch.setattr(direct.requests, "post", get_only)
    message = SimpleNamespace(
        text="/creative_attach_video 765 27 ready-video" if kind != "bad_args" else "/creative_attach_video 765",
        message_id=39, from_user=SimpleNamespace(id=1), answer=AsyncMock(),
        chat=SimpleNamespace(type="supergroup" if kind == "group" else "private"),
    )
    await admin_visual_creatives.creative_attach_video(message)
    latest = gateway.apply_gateway_snapshot()["latest"]
    if kind == "requested":
        assert "Объявление не менялось" in message.answer.await_args.args[0]
        assert "Поиск Директа не показывает" in message.answer.await_args.args[0]
        assert len(latest) == 1 and latest[0]["status"] == "pending_review"
    elif kind == "group":
        message.answer.assert_not_awaited()
    else:
        assert len(latest) == 0 and message.answer.await_count == 1
    assert calls == (["get"] if kind in {"requested", "unready"} else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approved", "budget_drift", "another_group", "invalid_bid", "no_region",
                                  "revoked", "private_only", "cancel", "different_account",
                                  "ai", "ai_unavailable", "ai_cancelled", "ai_edit", "repriced_copy", "price_picker", "precise_profile", "remove_profile"])
async def test_prepare_buttons_select_region_and_create_review_only(test_provider, monkeypatch, kind):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_prepare as form, admin_inline

    campaign, calls = test_provider
    campaign.update(State="OFF", Status="DRAFT", Name="Метротерапия · декабрь")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    original = direct.requests.post
    groups = []

    def fixture(url, *, json, **kwargs):
        assert json["method"] == "get", "preparation request and review must never write to Direct"
        if url.endswith("/campaigns"):
            if json["params"]["FieldNames"] == ["Id", "Name"]:
                calls.append("list")
                assert json["params"]["SelectionCriteria"]["Ids"] == [765]
                return SimpleNamespace(status_code=200, json=lambda: {"result": {
                    "Campaigns": [{"Id": 765, "Name": campaign["Name"]}],
                }})
            return original(url, json=json, **kwargs)
        if url.endswith("/adgroups"):
            calls.append("groups")
            assert json["params"]["SelectionCriteria"]["CampaignIds"] == [765]
            result = {"AdGroups": groups}
        else:
            assert url.endswith("/dictionaries")
            assert json["params"] == {"DictionaryNames": ["GeoRegions"]}
            assert kwargs["headers"]["Accept-Language"] == "ru"
            calls.append("regions")
            result = {"GeoRegions": [
                {"GeoRegionId": 11, "GeoRegionName": "Нижегородская область", "ParentId": None},
                {"GeoRegionId": 47, "GeoRegionName": "Нижний Новгород", "ParentId": 11},
                {"GeoRegionId": 999, "GeoRegionName": "Великий Новгород", "ParentId": None},
            ]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", fixture)
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(form, "safe_edit", edit)
    monkeypatch.setattr(form, "safe_answer_callback", answer)
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission("ad_draft_prepare")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx if uid == ctx.uid else None)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    chat = SimpleNamespace(type="supergroup" if kind == "private_only" else "private")
    sent = AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in range(100, 130)])
    cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=1),
                         message=SimpleNamespace(chat=chat, answer=sent))
    await admin_inline.admin_gate(cb, state)
    cb.data = next(b.callback_data for row in edit.await_args.kwargs["reply_markup"].inline_keyboard
                   for b in row if b.text == "Подготовить объявление")
    await admin_inline.admin_gate(cb, state)
    if kind == "private_only":
        assert "личном чате" in answer.await_args.args[1] and calls == []
        return
    cb.data = edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await admin_inline.admin_gate(cb, state)
    assert "названием региона" in sent.await_args.args[0]

    async def reply(text, message_id):
        await admin_inline.admin_campaign_prepare_input(
            SimpleNamespace(chat=chat, text=text, from_user=SimpleNamespace(id=1), answer=sent,
                            reply_to_message=SimpleNamespace(message_id=message_id)), state,
        )

    await reply("Нижний Новгород", 99)
    assert "regions" not in calls
    await reply("Неизвестный город" if kind == "no_region" else "Нижний Новгород", 100)
    if kind == "no_region":
        assert "Совпадений нет" in sent.await_args.args[0]
        return
    choices = sent.await_args.kwargs["reply_markup"].inline_keyboard
    picked = next(b for row in choices for b in row if "Нижегородская область" in b.text)
    cb.data = picked.callback_data
    assert len(cb.data.encode()) <= 64
    await admin_inline.admin_gate(cb, state)
    if kind == "revoked":
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
        await reply("25", 102)
        assert "Нет права" in sent.await_args.args[0] and await state.get_state() is None
        return
    if kind == "invalid_bid":
        await reply("500,01", 102)
        assert "Ставка должна" in sent.await_args_list[-2].args[0]
        await reply("25,50", 104)
        counter = 105
    else:
        await reply("25,50", 102)
        counter = 103
    expected = "Спокойный вечер"
    if kind.startswith("ai"):
        import threading
        started = threading.Event()
        cancelled = threading.Event()

        def suggest():
            if kind == "ai_cancelled":
                started.set()
                assert cancelled.wait(5)
            return [] if kind == "ai_unavailable" else _ad_ideas()

        monkeypatch.setattr(form, "suggest_direct_ads", suggest)
        cb.data = _find_button(sent, "ИИ: варианты объявления")
        if kind == "ai_cancelled":
            import asyncio
            async def cancel_after_generation_starts():
                try:
                    assert await asyncio.to_thread(started.wait, 5)
                    cancel = SimpleNamespace(
                        data=_find_button(sent, "Отмена"), from_user=cb.from_user, message=cb.message,
                    )
                    await admin_inline.admin_gate(cancel, state)
                finally:
                    cancelled.set()

            await asyncio.gather(admin_inline.admin_gate(cb, state), cancel_after_generation_starts())
            assert "закрыта" in edit.await_args.args[1] and await state.get_state() is None
            assert not gateway.apply_gateway_snapshot()["latest"]
            return
        await admin_inline.admin_gate(cb, state)
        if kind == "ai_unavailable":
            assert "не вернул" in edit.await_args.args[1]
        else:
            assert "короткую паузу" in edit.await_args.args[1]
            cb.data = _find_button(edit, "Взять вариант 2")
            await admin_inline.admin_gate(cb, state)
            assert "Пауза по дороге" in sent.await_args.args[0]
            assert not gateway.apply_gateway_snapshot()["latest"]
            expected = _ad_ideas()[1]["text"]
    if kind not in {"ai", "ai_edit"}:
        cb.data = _find_button(edit if kind == "ai_unavailable" else sent, "Ввести вручную")
        await admin_inline.admin_gate(cb, state)
        body = "Доступ: [[price:practice_start_7:rub]]" if kind == "repriced_copy" else "Спокойный вечер"
        for i, text in enumerate(("аудио для отдыха", "Метротерапия", body)):
            await reply(text, counter + i + 1)
    if kind == "ai_edit":
        stale = _find_button(sent, "Подать заявку")
        cb.data = _find_button(sent, "Переписать вручную")
        await admin_inline.admin_gate(cb, state)
        for i, text in enumerate(("аудио для отдыха", "Метротерапия", "Новый текст")):
            await reply(text, counter + i + 2)
        assert "Новый текст" in sent.await_args.args[0]
        cb.data = stale
        await admin_inline.admin_gate(cb, state)
        assert not gateway.apply_gateway_snapshot()["latest"]
        expected = "Новый текст"
    if kind == "price_picker":
        from services.practice_package_prices import current_price
        from services.practice_token_contract import public_practice_packages

        stale_submit = _find_button(sent, "Подать заявку")
        cb.data = _find_button(sent, "Добавить цену пакета")
        await admin_inline.admin_gate(cb, state)
        def label(package):
            return f"{package.title} · {current_price(package.package_id).rub} ₽"
        for package in public_practice_packages():
            assert _find_button(edit, label(package))
        selection = _find_button(edit, label(public_practice_packages()[0]))
        assert len(selection.encode("utf-8")) <= 64
        cb.data = selection
        await admin_inline.admin_gate(cb, state)
        expected += f" · {current_price(public_practice_packages()[0].package_id).rub} ₽"
        assert expected in sent.await_args.args[0] and "[[price:" not in sent.await_args.args[0]
        cb.data = stale_submit
        await admin_inline.admin_gate(cb, state)
        assert not gateway.apply_gateway_snapshot()["latest"]
    if kind in {"precise_profile", "remove_profile"}:
        stale_submit = _find_button(sent, "Подать заявку")
        cb.data = _find_button(sent, "Настроить точный Поиск")
        assert len(cb.data.encode()) <= 64
        await admin_inline.admin_gate(cb, state)
        assert "только целевые и узкие" in sent.await_args.args[0]
        cb.data = stale_submit
        await admin_inline.admin_gate(cb, state)
        assert not gateway.apply_gateway_snapshot()["latest"]
        if kind == "remove_profile":
            cb.data = _find_button(sent, "Оставить настройки Директа")
            await admin_inline.admin_gate(cb, state)
            assert "без изменения" in sent.await_args.args[0]
    assert "25.50 ₽" in sent.await_args.args[0] and "Нижний Новгород" in sent.await_args.args[0]
    assert gateway.apply_gateway_snapshot()["latest"] == []
    cb.data = next(b.callback_data for row in sent.await_args.kwargs["reply_markup"].inline_keyboard
                   for b in row if b.text == ("Отмена" if kind == "cancel" else "Подать заявку"))
    if kind == "repriced_copy":
        from services.practice_package_prices import change_price, current_price

        monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
        before = current_price("practice_start_7")
        assert f"Доступ: {before.rub} ₽" in sent.await_args.args[0]
        assert change_price("practice_start_7", expected=before, rub=before.rub + 1, xtr=before.xtr, changed_by=2)
        await admin_inline.admin_gate(cb, state)
        assert not gateway.apply_gateway_snapshot()["latest"]
        assert f"Доступ: {before.rub + 1} ₽" in sent.await_args.args[0]
        cb.data = _find_button(sent, "Подать заявку")
        expected = f"Доступ: {before.rub + 1} ₽"
    if kind == "budget_drift":
        campaign["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] = 550_000_000
    elif kind == "another_group":
        groups.append({"Id": 50})
    elif kind == "different_account":
        monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "not-original")
        # Expected different credentials but never a provider write.
        def mock_changed(url, *, json, **kwargs):
            kwargs["headers"]["Client-Login"] = "test-agency"
            return fixture(url, json=json, **kwargs)
        monkeypatch.setattr(direct.requests, "post", mock_changed)
    await admin_inline.admin_gate(cb, state)
    latest = gateway.apply_gateway_snapshot()["latest"]
    if kind == "cancel":
        assert not latest and "закрыта" in edit.await_args.args[1]
    elif kind in {"budget_drift", "another_group", "different_account"}:
        assert not latest and answer.await_count == 1
    else:
        assert "Директ не изменялся" in edit.await_args.args[1]
        assert len(latest) == 1 and latest[0]["action_type"] == "ad_draft_prepare" and latest[0]["status"] == "pending_review"
        with gateway.db() as conn:
            stored = conn.execute("SELECT payload_json FROM growth_apply_requests WHERE id=?", (latest[0]["id"],)).fetchone()
        import json
        payload = json.loads(stored["payload_json"])
        assert (payload["region_id"], payload["bid_minor"], payload["weekly_budget_minor"]) == (47, 2550, 50000)
        assert payload["ad_text"] == expected
        assert payload.get("targeting_profile") == (direct.PRECISE_SEARCH_PROFILE if kind == "precise_profile" else None)
        await admin_inline.admin_gate(cb, state)
        assert "устарела" in answer.await_args.args[1]


@pytest.mark.parametrize("kind", ["within", "near", "incomplete", "empty", "unavailable", "invalid",
                                  "changed_during_read", "midnight", "pause", "reduce", "increase", "single_week_only", "tax_shortfall"])
def test_monthly_spend_guard_blocks_only_more_exposure(test_provider, monkeypatch, kind):
    from datetime import date, datetime, timezone

    campaign, calls = test_provider
    action = {"pause": "campaign_pause", "reduce": "budget_change", "increase": "budget_change"}.get(kind, "campaign_resume")
    campaign["State"] = "ON" if kind == "pause" else "SUSPENDED"
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", {
        "increase": "402600", "single_week_only": "100000",
        "tax_shortfall": "200000",
    }.get(kind, "366000"))
    now = datetime(2026, 12, 19, 21, tzinfo=timezone.utc)
    clock = [now]
    monkeypatch.setattr(gateway, "_utc_now", lambda: clock[0])
    monkeypatch.setattr(review, "_utc_now", lambda: clock[0])
    observations = []

    def spend(self, campaign_id, since, until):
        assert campaign_id == 765
        observations.append((since, until))
        assert self.allowed_ids == frozenset({765})
        if kind == "unavailable":
            raise direct.CampaignUnconfirmed("mock report unavailable")
        if kind == "changed_during_read":
            monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "365999")
        if kind == "midnight":
            clock[0] = datetime(2026, 12, 20, 21, tzinfo=timezone.utc)
        if kind in {"empty", "incomplete"}:
            return {}, frozenset({765}), ()
        return {765: 183001 if kind == "near" else 201300 if kind == "increase" else 183000}, frozenset({765}), ()

    monkeypatch.setattr(direct.YandexCampaigns, "monthly_spend_admission", spend)
    budget = {"reduce": 45000, "increase": 55000}.get(kind, 50000)
    row = _approve(gateway.create_campaign_change(
        action=action, campaign_id=765, actor=1, previous_weekly_minor=50000, weekly_budget_minor=budget,
    ))
    assert observations == [] and calls == []
    if kind == "invalid":
        monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "invalid")
    result = gateway.execute_campaign_change(request_id=row["id"], actor=1)
    if kind in {"pause", "reduce", "invalid"}:
        assert observations == []
    else:
        assert observations == [(date(2026, 12, 1), date(2026, 12, 20))]
    if kind in {"pause", "reduce", "within", "increase"}:
        assert result["status"] == "verified"
        assert calls == ["get", {"pause": "suspend", "reduce": "update", "increase": "update"}.get(kind, "resume"), "get"]
    else:
        assert result["status"] == "blocked" and calls == ["get"]
        assert gateway.apply_gateway_snapshot()["latest"][0]["execution_status"] == "blocked"


def test_monthly_guard_precedes_provider_moderation_write(test_provider, monkeypatch):
    state, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "true")
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "60000")
    fake_snapshot = {"ad_title": "Метротерапия", "ad_text": "Спокойный вечер"}

    def snapshot(*args, **kwargs):
        return fake_snapshot.copy()

    monkeypatch.setattr(direct.YandexCampaigns, "moderation_snapshot", snapshot)
    monkeypatch.setattr(direct.YandexCampaigns, "monthly_spend_admission", lambda *_, **_options: ({765: 10001}, frozenset({765}), ()))
    state.update(State="OFF", Status="DRAFT")
    row = _approve(gateway.create_campaign_change(
        action="campaign_launch", campaign_id=765, actor=1, ad_id=27, previous_weekly_minor=50000, weekly_budget_minor=50000,
    ))
    result = gateway.execute_campaign_change(request_id=row["id"], actor=1)
    assert result["status"] == "blocked" and "порога не хватает" in result["reason"]
    assert calls == ["get"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["submit", "rename", "stopped", "revoked", "policy_off", "stale", "cancel", "group"])
async def test_pause_button_uses_the_same_approval_and_never_stops_before_confirmation(test_provider, monkeypatch, kind):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_controls as pause, admin_inline

    campaign, calls = test_provider
    campaign["Name"] = "Декабрь <выдача>"
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(pause, "safe_edit", edit)
    monkeypatch.setattr(pause, "safe_answer_callback", answer)
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission("campaign_pause")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=1),
                         message=SimpleNamespace(chat=SimpleNamespace(type="supergroup" if kind == "group" else "private")))

    def button(label):
        return next(b.callback_data for row in edit.await_args.kwargs["reply_markup"].inline_keyboard
                    for b in row if b.text.startswith(label))

    await admin_inline.admin_gate(cb, state)
    cb.data = button("Заявка на остановку")
    await admin_inline.admin_gate(cb, state)
    if kind == "group":
        assert await state.get_data() == {} and calls == [] and answer.await_count == 1
        return
    cb.data = button("Декабрь")
    await admin_inline.admin_gate(cb, state)
    assert "Декабрь &lt;выдача&gt;" in edit.await_args.args[1] and "не остановится" in edit.await_args.args[1]
    assert gateway.apply_gateway_snapshot()["latest"] == [] and calls == ["get", "get"]
    cb.data = button("Отмена" if kind == "cancel" else "Подать заявку")
    assert len(cb.data.encode()) <= 64
    if kind == "rename":
        campaign["Name"] = "Другая кампания"
    elif kind == "stopped":
        campaign["State"] = "SUSPENDED"
    elif kind == "revoked":
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
    elif kind == "policy_off":
        monkeypatch.setenv("GROWTH_APPLY_ALLOW_PAUSE_RESUME", "false")
    elif kind == "stale":
        monkeypatch.setattr(pause, "time", lambda: 10**12)
    await admin_inline.admin_gate(cb, state)
    latest = gateway.apply_gateway_snapshot()["latest"]
    if kind != "submit":
        assert not latest and "suspend" not in calls
        assert answer.await_count == (0 if kind == "cancel" else 1)
        return
    row, = latest
    assert row["action_type"] == "campaign_pause" and row["status"] == "pending_review"
    assert calls == ["get", "get", "get"] and campaign["State"] == "ON"
    await admin_inline.admin_gate(cb, state)
    assert answer.await_count == 1
    assert _approve(row)["status"] == "approved"
    assert campaign["State"] == "ON" and "suspend" not in calls
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["state"] == "SUSPENDED"
    assert calls[-3:] == ["get", "suspend", "get"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["resume", "budget", "drift", "resume_disallowed", "bad_reply",
                                  "wrong_prompt", "oversize", "budget_policy_off", "resume_monthly_forbidden",
                                  "revoked_input", "form_conflict", "above_cap_reduce"])
async def test_stopped_campaign_controls_pin_budget_and_use_canonical_gateway(test_provider, monkeypatch, kind):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_controls as controls, admin_inline
    from handlers.admin_inline_states import AdminManageState

    campaign, calls = test_provider
    campaign.update(Name="Декабрь", State="SUSPENDED")
    if kind == "above_cap_reduce":
        monkeypatch.setenv("GROWTH_YANDEX_MAX_WEEKLY_MINOR", "45000")
    mode = "resume" if kind.startswith("resume") else "budget"
    capability = "campaign_resume" if mode == "resume" else "budget_change"
    edit, sent, alert = AsyncMock(), AsyncMock(return_value=SimpleNamespace(message_id=7)), AsyncMock()
    monkeypatch.setattr(controls, "safe_edit", edit)
    monkeypatch.setattr(controls, "safe_answer_callback", alert)
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission(capability)})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=1),
                         message=SimpleNamespace(chat=SimpleNamespace(type="private"), answer=sent))

    def button(mock, label):
        return next(b.callback_data for row in mock.await_args.kwargs["reply_markup"].inline_keyboard
                    for b in row if b.text.startswith(label))

    await admin_inline.admin_gate(cb, state)
    cb.data = button(edit, "Заявка на возобновление" if mode == "resume" else "Изменить недельный бюджет")
    if kind == "budget_policy_off":
        monkeypatch.setenv("GROWTH_APPLY_MAX_BUDGET_DELTA_MINOR", "0")
    await admin_inline.admin_gate(cb, state)
    if kind == "budget_policy_off":
        assert alert.await_count == 1 and not calls
        return
    cb.data = button(edit, "Декабрь")
    if kind == "resume_disallowed":
        campaign["StatusPayment"] = "DRAFT"
    elif kind == "form_conflict":
        await state.set_state(AdminManageState.waiting_campaign_prepare)
    await admin_inline.admin_gate(cb, state)
    if kind in {"resume_disallowed", "form_conflict"}:
        assert alert.await_count == 1 and calls == ["get", "get"] and not sent.await_count
        return
    if mode == "budget":
        assert "500.00 ₽" in edit.await_args.args[1] and "Например" not in edit.await_args.args[1]
        assert isinstance(sent.await_args.kwargs["reply_markup"], controls.ForceReply)
        msg = SimpleNamespace(chat=cb.message.chat, from_user=cb.from_user, answer=sent,
                              reply_to_message=SimpleNamespace(message_id=44 if kind == "wrong_prompt" else 7),
                              text={"bad_reply": "сто рублей", "oversize": "800", "above_cap_reduce": "450"}.get(kind, "550,50"))
        if kind == "revoked_input":
            monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
        await admin_inline.admin_campaign_budget_input(msg, state)
        if kind in {"bad_reply", "wrong_prompt", "revoked_input"}:
            assert gateway.apply_gateway_snapshot()["latest"] == [] and calls == ["get", "get"]
            if kind == "bad_reply":
                assert "сумму в рублях" in sent.await_args.args[0]
            elif kind == "wrong_prompt":
                assert sent.await_count == 1
            else:
                assert "Нет права" in sent.await_args.args[0] and await state.get_state() is None
            return
        assert {"oversize": "800.00 ₽", "above_cap_reduce": "450.00 ₽"}.get(kind, "550.50 ₽") in sent.await_args.args[0]
    else:
        assert "500.00 ₽" in edit.await_args.args[1] and "платные показы" in edit.await_args.args[1]
    cb.data = button(sent if mode == "budget" else edit, "Подать заявку")
    if kind == "drift":
        campaign["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] = 510_000_000
    elif kind == "resume_monthly_forbidden":
        monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "100000")
        monkeypatch.setattr(direct.YandexCampaigns, "monthly_spend_admission", lambda *_, **_options: ({765: 99999}, frozenset({765}), ()))
    await admin_inline.admin_gate(cb, state)
    rows = gateway.apply_gateway_snapshot()["latest"]
    assert calls == ["get", "get", "get"] and campaign["State"] == "SUSPENDED"
    if kind in {"oversize", "drift"}:
        assert not rows and alert.await_count == 1
        return
    row, = rows
    assert row["action_type"] == capability and row["status"] == "pending_review"
    _approve(row)
    result = gateway.execute_campaign_change(request_id=row["id"], actor=1)
    if kind == "resume_monthly_forbidden":
        assert result["status"] == "blocked" and "resume" not in calls
    elif mode == "resume":
        assert result["status"] == "verified" and calls[-3:] == ["get", "resume", "get"]
        assert result["state"] == "ON" and result["weekly_budget_minor"] == 50000
    else:
        assert result["status"] == "verified" and calls[-3:] == ["get", "update", "get"]
        assert result["state"] == "SUSPENDED" and result["weekly_budget_minor"] == (45000 if kind == "above_cap_reduce" else 55050)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["observed", "state", "cap", "not_accepted", "not_paid", "foreign", "role_revoked"])
async def test_unknown_resume_only_unlocks_on_matching_read_and_never_resends(test_provider, monkeypatch, kind):
    campaign, calls = test_provider
    campaign["State"] = "SUSPENDED"
    original = direct.requests.post

    def fake(url, **kwargs):
        reply = original(url, **kwargs)
        if kwargs["json"].get("method") == "resume":
            raise requests.Timeout("fixture: acknowledgement lost")
        return reply

    monkeypatch.setattr(direct.requests, "post", fake)
    row = _approve(gateway.create_campaign_change(
        action="campaign_resume", campaign_id=765, actor=1, previous_weekly_minor=50000, weekly_budget_minor=50000,
    ))
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "unknown"
    pending = _approve(gateway.create_campaign_change(action="campaign_pause", campaign_id=765, actor=1))
    with pytest.raises(direct.CampaignBlocked, match="ждёт сверки"):
        gateway.execute_campaign_change(request_id=pending["id"], actor=1)
    if kind == "state":
        campaign["State"] = "SUSPENDED"
    if kind == "cap":
        campaign["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] = 510_000_000
    if kind == "not_accepted":
        campaign["Status"] = "MODERATION"
    if kind == "not_paid":
        campaign["StatusPayment"] = "DISALLOWED"
    if kind == "foreign":
        monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "not-approved-account")
    if kind == "role_revoked":
        def revoke_on_read(*args, **kwargs):
            res = fake(*args, **kwargs)
            monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
            return res
        monkeypatch.setattr(direct.requests, "post", revoke_on_read)
    if kind == "observed":
        edit = AsyncMock()
        monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
        ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                       allowed_perms={gateway.campaign_action_permission("campaign_resume")})
        cb = SimpleNamespace(data="admin:growth:autopilot:campaigns",
                             message=SimpleNamespace(chat=SimpleNamespace(type="private")))
        await growth_autopilot.run(cb, None, ctx, None)
        cb.data = next(b.callback_data for buttons in edit.await_args.kwargs["reply_markup"].inline_keyboard
                       for b in buttons if b.text == f"Сверить в Директе #{row['id']}")
        await growth_autopilot.run(cb, None, ctx, None)
        assert "сейчас включена" in edit.await_args.args[1] and "показы этой сверкой не подтверждены" in edit.await_args.args[1]
        assert "500.00 ₽" in edit.await_args.args[1] and "Повторное действие не отправлялось" in edit.await_args.args[1]
        with pytest.raises(direct.CampaignBlocked, match="не ожидает сверки"):
            gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
    else:
        expected = PermissionError if kind == "role_revoked" else direct.CampaignBlocked if kind == "foreign" else direct.CampaignUnconfirmed
        with pytest.raises(expected):
            gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
    assert calls == (["get", "resume"] if kind == "foreign" else ["get", "resume", "get"])
    with gateway.db() as conn:
        recorded = conn.execute("SELECT status,evidence_json FROM growth_apply_executions WHERE request_id=?",
                                (row["id"],)).fetchone()
        assert recorded["status"] == ("verified" if kind == "observed" else "unknown")
        if kind == "observed":
            import json
            proof = json.loads(recorded["evidence_json"])
            assert proof["state"] == "ON" and proof["weekly_budget_minor"] == 50000 and proof["observed_only"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["catalog", "manual", "workspace", "bad_id", "unready", "revoked", "stale_draft",
                                  "catalog_changed", "duplicate_ids", "multiple_ads", "cancel", "group"])
async def test_video_form_pins_one_draft_and_never_mutates_on_submission(test_provider, monkeypatch, kind):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_video as form, admin_inline, admin_visual_creatives

    campaign, calls = test_provider
    campaign.update(State="OFF", Status="DRAFT", Name="Метро <видео>")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", "true")
    named = '[{"id":"ready-video","name":"Обложка <номер один>"}]'
    monkeypatch.setenv("GROWTH_YANDEX_VIDEO_CATALOG_JSON",
                      named if kind != "duplicate_ids" else '[{"id":"x","name":"1"},{"id":"x","name":"2"}]')
    original = direct.requests.post
    ads = [{"Id": 27, "CampaignId": 765, "Type": "RESPONSIVE_AD", "State": "OFF", "Status": "DRAFT",
            "ResponsiveAd": {"VideoExtensions": None}}]
    if kind == "multiple_ads":
        ads.append({**ads[0], "Id": 99})

    def fixture(url, *, json, **kwargs):
        assert json["method"] == "get", "an unapproved UI request must never mutate Direct"
        if url.endswith("/campaigns"):
            return original(url, json=json, **kwargs)
        calls.append(url.rsplit("/", 1)[-1])
        if url.endswith("/ads"):
            data = {"Ads": ads}
        else:
            assert url.endswith("/advideos") and json["params"]["SelectionCriteria"]["Ids"] == ["ready-video"]
            data = {"AdVideos": [{"Id": "ready-video", "Status": "NEW" if kind == "unready" else "READY"}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": data})

    monkeypatch.setattr(direct.requests, "post", fixture)
    edit, sent, alert = AsyncMock(), AsyncMock(return_value=SimpleNamespace(message_id=7)), AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setattr(form, "safe_edit", edit)
    monkeypatch.setattr(form, "safe_answer_callback", alert)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission("creative_attach")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
    if kind == "workspace":
        ctx.allowed_perms.add("admin:visual:creative")
        for key in ("VISUAL_CREATIVE_ENABLED", "VISUAL_CREATIVE_STUDIO_ENABLED", "VISUAL_GATEWAY_URL", "VISUAL_GATEWAY_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(admin_visual_creatives, "safe_edit_admin", edit)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=1),
                         message=SimpleNamespace(chat=SimpleNamespace(type="supergroup" if kind == "group" else "private"),
                                                 answer=sent))

    def control(mock, label):
        return next(b.callback_data for row in mock.await_args.kwargs["reply_markup"].inline_keyboard
                    for b in row if b.text.startswith(label))

    if kind == "workspace":
        cb.data = "admin:visual:creative"
        await admin_inline.admin_gate(cb, state)
        assert "Генерация отключена" in edit.await_args.args[2]
        assert not calls
        cb.data = control(edit, "🎞 Готовое видео Директа")
    else:
        await admin_inline.admin_gate(cb, state)
        cb.data = control(edit, "Прикрепить готовое видео")
    await admin_inline.admin_gate(cb, state)
    if kind == "group":
        assert not calls and alert.await_count == 1
        return
    cb.data = control(edit, "Метро")
    await admin_inline.admin_gate(cb, state)
    if kind in {"duplicate_ids", "multiple_ads"}:
        assert alert.await_count == 1 and not gateway.apply_gateway_snapshot()["latest"]
        return
    if kind in {"manual", "bad_id"}:
        cb.data = control(edit, "Ввести ID")
        await admin_inline.admin_gate(cb, state)
        msg = SimpleNamespace(chat=cb.message.chat, from_user=cb.from_user, answer=sent, text="ready-video",
                              reply_to_message=SimpleNamespace(message_id=9))
        await admin_inline.admin_campaign_video_input(msg, state)
        assert sent.await_count == 1, "an unrelated message cannot become a video ID"
        msg.reply_to_message.message_id = 7
        if kind == "bad_id":
            msg.text = "https://invalid.example/video"
        await admin_inline.admin_campaign_video_input(msg, state)
        if kind == "bad_id":
            assert "Некорректный ID" in sent.await_args.args[0]
            assert not gateway.apply_gateway_snapshot()["latest"]
            return
        assert "черновик объявления #27" in sent.await_args.args[0].lower()
        assert "Поиск Директа не показывает" in sent.await_args.args[0]
        cb.data = control(sent, "Подать заявку")
    else:
        cb.data = control(edit, "Обложка")
        await admin_inline.admin_gate(cb, state)
        assert "Метро &lt;видео&gt;" in edit.await_args.args[1] and "Обложка &lt;номер один&gt;" in edit.await_args.args[1]
        cb.data = control(edit, "Отмена" if kind == "cancel" else "Подать заявку")
    assert len(cb.data.encode()) <= 64
    if kind == "stale_draft":
        ads[0]["Id"] = 28
    elif kind == "revoked":
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
    elif kind == "catalog_changed":
        monkeypatch.setenv("GROWTH_YANDEX_VIDEO_CATALOG_JSON", "[]")
    await admin_inline.admin_gate(cb, state)
    latest = gateway.apply_gateway_snapshot()["latest"]
    if kind in {"manual", "catalog", "workspace"}:
        row, = latest
        assert row["action_type"] == "creative_attach" and row["status"] == "pending_review"
        assert "Объявление не менялось" in edit.await_args.args[1]
        await admin_inline.admin_gate(cb, state)
        assert alert.await_count == 1
        assert calls == ["get", "get", "ads", "advideos", "get", "ads"]
    else:
        assert not latest
        assert alert.await_count == (0 if kind == "cancel" else 1)


@pytest.mark.parametrize("kind", [
    "within", "extra_campaign_exceeds_threshold", "conversion_missing_cost", "partial_inventory",
    "active_other", "active_other_fits", "moderating_other", "stopped_other", "unsupported_budget",
    "wrong_timezone", "foreign_time_zone", "unknown_time_zone", "unknown_claim",
    "claim_during_report", "foreign_claim",
])
def test_monthly_guard_counts_full_account_before_any_write(test_provider, monkeypatch, kind):
    campaign, calls = test_provider
    campaign["State"] = "SUSPENDED"
    monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "765,766")
    from datetime import UTC, datetime

    monkeypatch.setattr(gateway, "_utc_now", lambda: datetime(2026, 12, 19, 21, tzinfo=UTC))
    monkeypatch.setattr(review, "_utc_now", lambda: datetime(2026, 12, 19, 21, tzinfo=UTC))
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "732000" if kind == "active_other_fits" else "366000")
    existing = direct.requests.post
    inspected = {"inventory": 0, "reports": 0}
    another = None
    if kind in {"unknown_claim", "claim_during_report", "foreign_claim"}:
        another = _approve(gateway.create_campaign_change(
            action="campaign_resume", campaign_id=766, actor=1, previous_weekly_minor=50000, weekly_budget_minor=50000,
        ))

    def insert_other_claim(status):
        account = "other-agency" if kind == "foreign_claim" else "test-agency"
        with gateway.db() as conn:
            conn.execute(
                """INSERT INTO growth_apply_executions(request_id, executor_id, target_key, status, claimed_at)
                   VALUES (?, 1, ?, ?, ?)""",
                (another["id"], f"yandex_direct:{account}:766", status, gateway._utc_now().isoformat()),
            )

    if kind in {"unknown_claim", "foreign_claim"}:
        insert_other_claim("unknown")

    def simulate(url, *, json, **kwargs):
        params = json["params"]
        if url.endswith("/campaigns") and "States" in params.get("SelectionCriteria", {}):
            inspected["inventory"] += 1
            assert set(params["SelectionCriteria"]["States"]) >= {"CONVERTED", "ARCHIVED", "ON"}
            assert set(params["FieldNames"]) >= {"Id", "Currency", "TimeZone"}
            other = {**campaign, "Id": 766, "State": "CONVERTED"}
            if kind in {"active_other", "active_other_fits", "unsupported_budget", "wrong_timezone", "foreign_time_zone", "unknown_time_zone"}:
                other["State"] = "ON"
            elif kind == "moderating_other":
                other.update(State="OFF", Status="MODERATION")
            elif kind == "stopped_other":
                other["State"] = "SUSPENDED"
            if kind == "unsupported_budget":
                other["Type"] = "TEXT_CAMPAIGN"
            if kind == "wrong_timezone":
                other["TimeZone"] = "Asia/Yekaterinburg"
            if kind == "foreign_time_zone":
                other["TimeZone"] = "Asia/Novosibirsk"
            if kind == "unknown_time_zone":
                other.pop("TimeZone", None)
            result = {"Campaigns": [campaign.copy(), other]}
            if kind == "partial_inventory":
                result["LimitedBy"] = 2
            return SimpleNamespace(status_code=200, json=lambda: {"result": result})
        if url.endswith("/reports"):
            inspected["reports"] += 1
            if kind == "claim_during_report":
                insert_other_claim("claimed")
            ids = params["SelectionCriteria"]["Filter"][0]["Values"]
            assert ids in (["765"], ["765", "766"])
            rows = "CampaignId\tImpressions\tClicks\tCost\n765\t1\t1\t350.00\n"
            if "766" in ids and kind != "conversion_missing_cost":
                rows += "766\t1\t1\t" + ("1480.01" if kind == "extra_campaign_exceeds_threshold" else "1480.00") + "\n"
            return SimpleNamespace(status_code=200, content=rows.encode())
        return existing(url, json=json, **kwargs)

    monkeypatch.setattr(direct.requests, "post", simulate)
    request = _approve(gateway.create_campaign_change(
        action="campaign_resume", campaign_id=765, actor=1, previous_weekly_minor=50000, weekly_budget_minor=50000,
    ))
    result = gateway.execute_campaign_change(request_id=request["id"], actor=1)
    permitted = kind in {"within", "active_other_fits", "stopped_other", "foreign_claim"}
    assert result["status"] == ("verified" if permitted else "blocked")
    if kind in {"active_other", "moderating_other"}:
        assert "с учётом других кампаний" in result["reason"]
    assert inspected == {"inventory": 0 if kind == "unknown_claim" else 1,
                         "reports": 0 if kind in {"partial_inventory", "unsupported_budget", "wrong_timezone", "foreign_time_zone", "unknown_time_zone", "unknown_claim"} else 1}
    assert calls == (["get", "resume", "get"] if permitted else ["get"])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["happy", "changed_image", "changed_draft", "has_image", "revoked", "stale", "cancel"])
async def test_photo_button_creates_only_a_request_pending_review(test_provider, monkeypatch, tmp_path, kind):
    from datetime import UTC, datetime

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import Chat, Message
    from handlers import admin_inline, admin_visual_creatives as form

    campaign, calls = test_provider
    campaign.update(State="OFF", Status="DRAFT", Name="Метро <фото>")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", "true")
    original = direct.requests.post
    ads = [{"Id": 27, "CampaignId": 765, "Type": "RESPONSIVE_AD", "State": "OFF", "Status": "DRAFT",
            "ResponsiveAd": {"AdImages": None, "VideoExtensions": {"Items": [43]}}}]

    def fixture(url, *, json, **kwargs):
        assert json["method"] == "get", "the image form must not write to Direct"
        if url.endswith("/campaigns"):
            return original(url, json=json, **kwargs)
        assert url.endswith("/ads")
        calls.append("ads")
        return SimpleNamespace(status_code=200, json=lambda: {"result": {"Ads": ads}})

    monkeypatch.setattr(direct.requests, "post", fixture)
    rendered = b"shown in studio"
    captured = bytearray(rendered)
    path = tmp_path / "creative.png"
    path.write_bytes(rendered)
    job = SimpleNamespace(id="j" * 128, status="succeeded", kind="image", asset_ready=True,
                          provider="fixture", model="image")
    monkeypatch.setattr(form, "_can_use_visual_creatives", lambda uid: uid == 1)
    monkeypatch.setattr(form, "materialize_metrotherapy_visual", lambda _: path)
    monkeypatch.setattr(form, "create_metrotherapy_visual", lambda **_: job)

    def image_data(*, job_id, staff_id):
        assert job_id == job.id and staff_id == 1
        return bytes(captured)

    monkeypatch.setattr("services.metrotherapy_visual_creatives.read_metrotherapy_ad_image", image_data)
    edit, sent, alert = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(form, "safe_edit", edit)
    monkeypatch.setattr(form, "safe_answer_callback", alert)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={form.VISUAL_CREATIVE_PERMISSION, gateway.campaign_action_permission("creative_attach")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    chat = Chat(id=1, type="private")
    user = SimpleNamespace(id=1)
    photo = SimpleNamespace(chat=chat, from_user=user, answer_photo=AsyncMock(), answer=sent,
                            text="/creative_image Metro", message_id=6)
    cb = SimpleNamespace(from_user=user, message=Message(message_id=7, chat=chat, date=datetime.now(UTC)))

    def control(mock, label):
        button = next(b for row in mock.await_args.kwargs["reply_markup"].inline_keyboard
                      for b in row if b.text.startswith(label))
        assert len(button.callback_data.encode()) <= 64
        assert job.id not in button.callback_data
        return button.callback_data

    await form.creative_image(photo, state)
    assert photo.answer_photo.await_count == 1 and not path.exists()
    cb.data = control(sent, "Выбрать черновик")
    first = cb.data
    await admin_inline.admin_gate(cb, state)
    cb.data = control(edit, "Метро")
    await admin_inline.admin_gate(cb, state)
    assert "Метро &lt;фото&gt;" in edit.await_args.args[1] and "#27" in edit.await_args.args[1]
    assert not gateway.apply_gateway_snapshot()["latest"]
    cb.data = control(edit, "Отмена" if kind == "cancel" else "Подать заявку")
    if kind == "changed_image":
        captured.extend(b"changed")
    elif kind == "changed_draft":
        ads[0]["Id"] = 28
    elif kind == "has_image":
        ads[0]["ResponsiveAd"]["AdImages"] = {"Items": [{"ImageHash": "other"}]}
    elif kind == "revoked":
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
    elif kind == "stale":
        cb.data = first
    await admin_inline.admin_gate(cb, state)
    rows = gateway.apply_gateway_snapshot()["latest"]
    if kind == "happy":
        row, = rows
        assert row["action_type"] == "creative_attach" and row["status"] == "pending_review"
        assert "Изображение не отправлено" in edit.await_args.args[1]
        await admin_inline.admin_gate(cb, state)
        assert len(gateway.apply_gateway_snapshot()["latest"]) == 1
        assert alert.await_args.kwargs["show_alert"] is True
    else:
        assert not rows
        if kind != "cancel":
            assert alert.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "match", "no_id", "lookup_match", "lookup_duplicate", "lookup_partial", "lookup_none", "lookup_wrong_name",
    "lookup_revoked", "lookup_active", "wrong_id", "wrong_date", "wrong_budget", "wrong_account", "active", "revoked",
])
async def test_created_draft_recovery_never_repeats_add(test_provider, monkeypatch, kind):
    from datetime import date, timedelta
    from types import SimpleNamespace
    from handlers import admin_inline

    state, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE", "true")
    lookup = kind.startswith("lookup_")
    missing_id = kind == "no_id" or lookup
    owner_allowed = True
    monkeypatch.setattr("services.admin.is_superadmin", lambda uid: uid == 3 and owner_allowed)
    selected = _ad_ideas()[0]
    row = _approve(gateway.create_campaign_change(
        action="campaign_create", campaign_id=0, actor=1, weekly_budget_minor=50000,
        draft_name=selected["name"], draft_idea=selected, start_date=(date.today() + timedelta(days=2)).isoformat(),
    ))

    def fixture(url, *, json, **_kwargs):
        nonlocal owner_allowed
        assert url.endswith("/campaigns")
        method = json["method"]
        calls.append(method)
        if method == "add":
            assert calls.count("add") == 1, "readback must never repeat an uncertain add"
            item, = json["params"]["Campaigns"]
            state.update(Id=999, Name=item["Name"], Type="UNIFIED_CAMPAIGN", State="OFF",
                         Status="DRAFT", StartDate=item["StartDate"], TimeZone=item["TimeZone"],
                         UnifiedCampaign={**item["UnifiedCampaign"], "WeeklyBudgetRollover": None})
            if missing_id:
                raise requests.Timeout("add response lost")
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"AddResults": [{"Id": 999}]}})
        assert method == "get"
        criteria = json["params"]["SelectionCriteria"]
        if "Ids" not in criteria:
            assert lookup
            assert criteria == {"Types": ["UNIFIED_CAMPAIGN"], "Statuses": ["DRAFT"], "States": ["OFF"]}
            assert json["params"]["FieldNames"] == ["Id", "Name"]
            partial = {"LimitedBy": 100} if kind == "lookup_partial" else {}
            matches = [{"Id": 999, "Name": state["Name"]}]
            if kind == "lookup_duplicate":
                matches.append({"Id": 1000, "Name": state["Name"]})
            elif kind == "lookup_none":
                matches = [{"Id": 998, "Name": state["Name"] + " copied"}]
            if kind == "lookup_revoked":
                owner_allowed = False
                monkeypatch.setattr("services.admin.staff_roles", lambda uid: {"marketing"})
                monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: True)
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": matches, **partial}})
        assert criteria["Ids"] == [999]
        assert {"StartDate", "TimeZone"} <= set(json["params"]["FieldNames"])
        if not missing_id and calls.count("get") == 1:
            raise requests.Timeout("first read after add lost")
        return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": [state]}})

    monkeypatch.setattr(direct.requests, "post", fixture)
    result = gateway.execute_campaign_change(request_id=row["id"], actor=1)
    assert result["status"] == "unknown"
    assert gateway._verified_draft_idea("test-agency", 999) is None
    assert 999 not in direct.YandexCampaigns.from_env().allowed_ids
    if missing_id:
        assert "created_campaign_id" not in result
    else:
        assert result["created_campaign_id"] == 999
    with pytest.raises(ValueError):
        gateway.execute_campaign_change(request_id=row["id"], actor=1)

    uid = 3 if lookup else 1
    ctx = AdminCtx(uid=uid, roles={"admin"} if lookup else {"marketing"}, staff_kb=None, is_superadmin=lookup,
                   allowed_perms={"admin:growth:autopilot", gateway.campaign_action_permission("campaign_create")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    cb = SimpleNamespace(data="admin:growth:autopilot:campaigns", from_user=SimpleNamespace(id=uid),
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    await admin_inline.admin_gate(cb, AsyncMock())
    buttons = [b.callback_data for buttons in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in buttons]
    recheck = f"admin:growth:autopilot:apply:recheck:{row['id']}"
    assert (recheck in buttons) == (kind != "no_id")

    if kind == "wrong_id":
        state["Id"] = 998
    elif kind == "wrong_date":
        state["StartDate"] = "2024-01-01"
    elif kind == "wrong_budget":
        state["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] += 10000
    elif kind == "wrong_account":
        monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "some-other-account")
    elif kind in {"active", "lookup_active"}:
        state["State"] = "ON"
    elif kind == "lookup_wrong_name":
        original = state["Name"]
        # The list can race a rename before the detailed, ID-bound read.
        original_fixture = fixture

        def renamed(url, *, json, **kwargs):
            if "Ids" in json["params"]["SelectionCriteria"]:
                state["Name"] = original + " renamed"
            return original_fixture(url, json=json, **kwargs)

        monkeypatch.setattr(direct.requests, "post", renamed)
    elif kind == "revoked":
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
    cb.data = recheck
    await admin_inline.admin_gate(cb, AsyncMock())
    latest = gateway.apply_gateway_snapshot()["latest"][0]
    if kind in {"match", "lookup_match"}:
        assert latest["execution_status"] == "verified"
        assert gateway._verified_draft_idea("test-agency", 999) == selected
        assert "выключенный черновик кампании #999 найден" in edit.await_args.args[1]
        assert "Повторное действие не отправлялось" in edit.await_args.args[1]
        assert gateway.verified_managed_campaign_ids("test-agency") == frozenset({999})
        assert 999 in direct.YandexCampaigns.from_env().allowed_ids
        with pytest.raises(ValueError):
            gateway.create_campaign_change(action="campaign_pause", campaign_id=998, actor=1)
        assert calls == ["add", "get", "get"]
    else:
        assert latest["execution_status"] == "unknown"
        assert answer.await_count == 1
        assert calls.count("add") == 1
        expected_gets = {kind: 1 for kind in ("lookup_duplicate", "lookup_partial", "lookup_none", "lookup_revoked", "wrong_account", "revoked")}
        expected_gets["no_id"] = 0
        assert calls.count("get") == expected_gets.get(kind, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("form_name", ["draft", "prepare"])
@pytest.mark.parametrize("missing", [True, False])
async def test_ad_ideas_ignore_inaccessible_callback_origin(monkeypatch, form_name, missing):
    from aiogram.types import InaccessibleMessage
    from handlers import admin_campaign_draft, admin_campaign_prepare

    form = admin_campaign_draft if form_name == "draft" else admin_campaign_prepare
    ack = AsyncMock()
    ai = Mock(side_effect=AssertionError("inaccessible callback cannot contact AI"))
    monkeypatch.setattr(form, "safe_answer_callback", ack)
    monkeypatch.setattr(form, "suggest_direct_ads", ai)
    origin = None if missing else InaccessibleMessage.model_validate(
        {"date": 0, "chat": {"id": 1, "type": "private"}, "message_id": 1}
    )
    cb = SimpleNamespace(data=f"{form.PREFIX}:ideas:s", message=origin)
    assert await form.run(cb, None, None)
    ack.assert_awaited_once()
    ai.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("price_change", [
    "none", "approval", "moderation", "moderation_replaced", "moderation_removed",
    "resume_current", "resume_changed", "resume_replaced", "moderation_aged", "resume_aged", "moderation_reused", "resume_reused",
    "resume_current_aged", "resume_current_reused",
])
async def test_exact_studio_preview_reaches_direct_and_cannot_reuse_old_tariff(
    test_provider, monkeypatch, tmp_path, price_change,
):
    import base64
    import io
    from datetime import UTC, datetime
    from hashlib import sha256

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import Chat, Message

    from handlers import admin_inline, admin_visual_creatives as form
    from services import visual_creative_gateway as visual
    from services.practice_package_prices import change_price, current_price
    from services.visual_creative_render_gateway import VisualRenderAsset, VisualRenderPack

    campaign, _ = test_provider
    campaign.update(State="OFF", Status="DRAFT", Name="Сказанное на изображении")
    for flag in ("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", "GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH"):
        monkeypatch.setenv(flag, "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_PRICE_PRACTICE_START_7", "1500")
    monkeypatch.setenv("VISUAL_GATEWAY_URL", "https://visual.example.test")
    monkeypatch.setenv("VISUAL_CREATIVE_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(visual, "_headers", lambda **_: {})
    monkeypatch.setattr(form, "_can_use_visual_creatives", lambda uid: uid == 1)
    monkeypatch.setattr(form, "_can_use_creative_studio", lambda uid: uid == 1)

    preview = (Path(__file__).parent / "fixtures/native_chart/ad-1080x1350.png").read_bytes()
    asset = VisualRenderAsset("feed", "image", 1080, 1350, "image/png", sha256(preview).hexdigest(), True, {})
    pack = VisualRenderPack("price-pack", "staff:1", "source-job", "succeeded", "", (asset,))

    class ImageResponse(io.BytesIO):
        headers = {"Content-Type": "image/png"}

    def fetch_preview(request, **_):
        assert request.full_url.endswith("/v1/creative/render-packs/price-pack/content/feed?scope_id=staff%3A1")
        return ImageResponse(preview)

    monkeypatch.setattr(visual, "_open_gateway_response", fetch_preview)
    package = "practice_start_7"
    pricing = current_price(package)

    def render(variant, *, staff_user_id, **_):
        assert variant.composition["body"] == f"Абонемент {pricing.rub} ₽" and staff_user_id == 1
        return SimpleNamespace(status="succeeded"), pack

    monkeypatch.setattr(form, "submit_metrotherapy_studio_variant", render)
    writes = []
    original = direct.requests.post
    responsive = {"Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}],
                  "Href": "https://metrotherapy.ru/listen", "AdImages": None, "VideoExtensions": None}

    def provider(url, *, json, **kwargs):
        if url.endswith("/reports"):
            return original(url, json=json, **kwargs)
        op = json["method"]
        if op != "get":
            writes.append(op)
        if url.endswith("/campaigns"):
            if json["params"].get("FieldNames") == ["Id", "Name"]:
                data = {"Campaigns": [campaign]}
            else:
                return original(url, json=json, **kwargs)
        elif url.endswith("/adimages"):
            assert op == "add"
            assert base64.b64decode(json["params"]["AdImages"][0]["ImageData"]) == preview
            data = {"AddResults": [{"AdImageHash": "preview-copy"}]}
        elif url.endswith("/adgroups"):
            data = {"AdGroups": [{"Id": 25, "CampaignId": 765, "Type": "UNIFIED_AD_GROUP",
                                  "RegionIds": [47], "UnifiedAdGroup": {"OfferRetargeting": "NO"}}]}
        elif url.endswith("/keywords"):
            data = {"Keywords": _search_keyword_rows({"Id": 56, "AdGroupId": 25, "CampaignId": 765, "Status": "DRAFT",
                                  "Keyword": "аудио для отдыха", "Bid": 25_000_000})}
        elif url.endswith("/audiencetargets"):
            assert op == "get"
            data = {"AudienceTargets": []}
        elif op == "update":
            assert json["params"]["Ads"][0]["ResponsiveAd"]["AdImageHashes"] == {"Items": ["preview-copy"]}
            responsive["AdImages"] = {"Items": [{"ImageHash": "preview-copy"}]}
            data = {"UpdateResults": [{"Id": 27}]}
        else:
            assert op == "get" and url.endswith("/ads")
            data = {"Ads": [{"Id": 27, "CampaignId": 765, "AdGroupId": 25, "Status": campaign["Status"],
                              "Type": "RESPONSIVE_AD", "State": "OFF", "ResponsiveAd": responsive}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": data})

    monkeypatch.setattr(direct.requests, "post", provider)
    edit, sent, alert = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(form, "safe_edit", edit)
    monkeypatch.setattr(form, "safe_answer_callback", alert)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={form.VISUAL_CREATIVE_PERMISSION, gateway.campaign_action_permission("creative_attach")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    chat = Chat(id=1, type="private")
    user = SimpleNamespace(id=1)
    photo = SimpleNamespace(chat=chat, from_user=user, answer_photo=AsyncMock(), answer=sent,
                            text=f"/creative_pack image 1 Абонемент [[price:{package}:rub]]", message_id=6)
    cb = SimpleNamespace(from_user=user, message=Message(message_id=7, chat=chat, date=datetime.now(UTC)))

    async def click(mock, label):
        cb.data = next(b.callback_data for row in mock.await_args.kwargs["reply_markup"].inline_keyboard
                       for b in row if b.text.startswith(label))
        await admin_inline.admin_gate(cb, state)

    await form.creative_pack(photo, state)
    assert photo.answer_photo.await_count == 1
    await click(sent, "Выбрать черновик")
    await click(edit, "Сказанное")
    await click(edit, "Подать заявку")
    row, = gateway.apply_gateway_snapshot()["latest"]
    request = _approve(row)
    assert writes == []

    def edit_tariff():
        assert change_price(package, expected=pricing, rub=pricing.rub + 100, xtr=1500, changed_by=1)

    if price_change == "approval":
        edit_tariff()
        with pytest.raises(direct.CampaignBlocked, match="Тариф изменился"):
            gateway.execute_campaign_change(request_id=request["id"], actor=1)
        assert not writes
        return

    result = gateway.execute_campaign_change(request_id=request["id"], actor=1)
    assert result["status"] == "verified" and writes == ["add", "update"]
    assert gateway.campaign_tariff_review(actor=1, offset=0) == (
        [{"campaign_id": 765, "recorded": 1, "stale_copy": 0, "stale_image": 0}], False,
    )
    if price_change.endswith(("_aged", "_reused")):
        # The approved journal can outlive deleted drafts. Neither 100 newer
        # attachments nor reattaching identical image bytes without a price
        # reference may erase an existing binding for the advertised image.
        import json

        with gateway.db() as conn:
            stamp = gateway._utc_now().isoformat()
            reused = price_change.endswith("_reused")
            for i in range(1 if reused else 100):
                request_key = f"fixture-existing-creative-{i}"
                row = conn.execute(
                    """INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,
                        payload_json,policy_json,status,requested_by,requested_at)
                        VALUES (?, 'creative_attach', 'yandex_direct', '765', '{}', '{}', 'approved', 1, ?)
                        RETURNING id""", (request_key, stamp),
                ).fetchone()
                conn.execute(
                    """INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,evidence_json,
                        claimed_at,finished_at) VALUES (?,1,'yandex_direct:test-agency:765','verified',?,?,?)""",
                    (row["id"], json.dumps({"campaign_id": 765, "ad_id": 27 if reused else 1000 + i,
                                           "image_hash": "preview-copy" if reused else f"other-{i}"}), stamp, stamp),
                )
    if price_change in ("moderation_aged", "moderation_reused"):
        edit_tariff()
        assert gateway.campaign_tariff_review(actor=1, offset=0) == (
            [{"campaign_id": 765, "recorded": 1, "stale_copy": 0, "stale_image": 1}], False,
        )
        with pytest.raises(direct.CampaignBlocked, match="Тариф изменился"):
            gateway.preview_moderation_candidate(actor=1, campaign_id=765)
        assert writes == ["add", "update"]
    if price_change in ("moderation_replaced", "moderation_removed"):
        # A priced studio asset was verified, then replaced outside the
        # Gateway before a new moderation review. The visible draft cannot
        # silently lose the price proof and become eligible for promotion.
        responsive["AdImages"] = (
            None if price_change == "moderation_removed" else {"Items": [{"ImageHash": "unverified-price-pack"}]}
        )
        with pytest.raises(direct.CampaignBlocked, match="Макет изменён"):
            gateway.preview_moderation_candidate(actor=1, campaign_id=765)
        assert writes == ["add", "update"]

    if price_change == "moderation":
        candidate = gateway.preview_moderation_candidate(actor=1, campaign_id=765)
        assert candidate["snapshot"]["image_hash"] == "preview-copy"
        launch = _approve(gateway.create_campaign_change(
            action="campaign_launch", campaign_id=765, actor=1, ad_id=27,
            previous_weekly_minor=50000, weekly_budget_minor=50000, reviewed_moderation=candidate,
        ))
        edit_tariff()
        with pytest.raises(direct.CampaignBlocked, match="Тариф изменился"):
            gateway.execute_campaign_change(request_id=launch["id"], actor=1)
        assert writes == ["add", "update"]


    if price_change.startswith("resume_"):
        campaign.update(State="SUSPENDED", Status="ACCEPTED", StatusPayment="ALLOWED")
        candidate = gateway.preview_campaign_control(actor=1, action="campaign_resume", campaign_id=765)
        resume = _approve(gateway.create_campaign_change(
            action="campaign_resume", campaign_id=765, actor=1,
            previous_weekly_minor=50000, weekly_budget_minor=50000, reviewed_control=candidate,
        ))
        if price_change in ("resume_changed", "resume_aged", "resume_reused"):
            edit_tariff()
        elif price_change == "resume_replaced":
            responsive["AdImages"] = {"Items": [{"ImageHash": "unverified-price-pack"}]}
        outcome = gateway.execute_campaign_change(request_id=resume["id"], actor=1)
        if price_change in ("resume_current", "resume_current_aged", "resume_current_reused"):
            assert outcome["status"] == "verified" and writes == ["add", "update", "resume"]
        else:
            assert outcome["status"] == "blocked" and writes == ["add", "update"] and campaign["State"] == "SUSPENDED"


@pytest.mark.parametrize("threshold,spend,expected", [
    (60000, 0, "blocked"),       # 500 RUB net ⇒ 610 RUB gross in even one week
    (100000, 0, "blocked"),      # recurring weekly cap exceeds the month
    (366000, 183001, "blocked"), # even a one-kopeck excess must fail
    (366000, 183000, "verified"),
    (365999, 0, "blocked"),      # a later six-week calendar month is unsafe
])
def test_monthly_envelope_covers_vat_all_remaining_weeks_and_rollover(test_provider, monkeypatch, threshold, spend, expected):
    from datetime import UTC, datetime

    state, calls = test_provider
    state["State"] = "SUSPENDED"
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", str(threshold))
    now = datetime(2026, 12, 19, 21, tzinfo=UTC)  # 20 Dec, three calendar weeks left
    monkeypatch.setattr(gateway, "_utc_now", lambda: now)
    monkeypatch.setattr(review, "_utc_now", lambda: now)
    monkeypatch.setattr(direct.YandexCampaigns, "monthly_spend_admission",
                        lambda *_args, **_kw: ({765: spend}, frozenset({765}), ()))
    intent = _approve(gateway.create_campaign_change(
        action="campaign_resume", campaign_id=765, actor=1,
        previous_weekly_minor=50000, weekly_budget_minor=50000,
    ))
    result = gateway.execute_campaign_change(request_id=intent["id"], actor=1)
    assert result["status"] == expected
    assert calls == (["get", "resume", "get"] if expected == "verified" else ["get"])


@pytest.mark.parametrize("today,weeks", [("2026-08-01", 6), ("2026-12-20", 3), ("2026-12-31", 1), ("2027-02-01", 4)])
def test_calendar_and_vat_reserve_is_integer_not_a_one_week_net_limit(today, weeks):
    from datetime import date

    envelope = direct.monthly_spend_envelope(today=date.fromisoformat(today), spent_minor=1000, net_weekly_minor=50001)
    assert envelope.weeks_remaining == weeks
    assert envelope.gross_weekly_minor == 61002  # ceil 50001 × 1.22
    assert envelope.current_month_minor == 1000 + weeks * 61002
    assert envelope.future_month_minor == 6 * 61002


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["fits", "over_next_month", "over_current_month", "unknown_limit", "partial", "revoked", "cabinet_changed", "threshold_changed", "midnight"])
async def test_owner_monthly_report_warns_and_offers_existing_pause_request_before_overspend(test_provider, monkeypatch, kind):
    from datetime import UTC, datetime

    state, _ = test_provider
    clock = [datetime(2026, 12, 19, 21, tzinfo=UTC)]
    monkeypatch.setattr("services.growth_autopilot._utc_now", lambda: clock[0])
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "366000" if kind != "over_next_month" else "365999")
    existing = direct.requests.post
    edit = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    seen = []

    def provider(url, *, json, **kwargs):
        if url.endswith("/campaigns"):
            seen.append("inventory")
            assert "TimeZone" in json["params"]["FieldNames"]
            row = dict(state)
            if kind == "unknown_limit":
                row["TimeZone"] = "Asia/Yekaterinburg"
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": [row]}})
        if url.endswith("/reports"):
            seen.append("report")
            if kind == "revoked":
                monkeypatch.setattr("services.admin.is_superadmin", lambda _uid: False)
            elif kind == "cabinet_changed":
                monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "other-account")
            elif kind == "threshold_changed":
                monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "999999")
            elif kind == "midnight":
                clock[0] = datetime(2026, 12, 20, 21, tzinfo=UTC)
            rows = {"over_current_month": b"765\t1\t1\t1830.01\n", "partial": b""}.get(kind, b"765\t1\t1\t0.00\n")
            return SimpleNamespace(status_code=200, content=b"CampaignId\tImpressions\tClicks\tCost\n" + rows)
        return existing(url, json=json, **kwargs)

    monkeypatch.setattr(direct.requests, "post", provider)
    ctx = AdminCtx(uid=3, roles={"admin"}, staff_kb=None, is_superadmin=True, allowed_perms=None)
    cb = SimpleNamespace(data=growth_autopilot._DIRECT_REPORT + ":month", message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    await growth_autopilot.run(cb, None, ctx, None)
    text = edit.await_args.args[1]
    visible = kind not in {"unknown_limit", "revoked", "cabinet_changed", "threshold_changed", "midnight"}
    assert ("Недельный резерв с НДС (22%): 610.00 ₽" in text) == visible
    assert ("Резерв на будущий месяц" in text) == visible
    if kind in {"revoked", "cabinet_changed", "threshold_changed", "midnight"}:
        assert "Кабинет целиком" not in text and "Расход по отчёту" not in text
    buttons = edit.await_args.kwargs["reply_markup"].inline_keyboard
    assert any("Заявка на остановку" == b.text for row in buttons for b in row) == (kind in {"over_current_month", "over_next_month"})
    assert seen == ["inventory", "report"]
    assert not gateway.apply_gateway_snapshot()["latest"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["deterioration", "stable", "empty", "low_sample", "status_changed", "role_revoked", "cabinet_changed"])
async def test_direct_review_uses_two_closed_periods_and_only_offers_existing_pause_preview(test_provider, monkeypatch, kind):
    from datetime import UTC, datetime
    from handlers import admin_campaign_controls as controls
    from services import growth_autopilot as service

    campaign, calls = test_provider
    source_post = direct.requests.post
    monkeypatch.setattr(service, "_utc_now", lambda: datetime(2026, 12, 19, 21, 15, tzinfo=UTC))
    edit, control_edit, answer = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    monkeypatch.setattr(controls, "safe_edit", control_edit)
    periods = []

    def provider(url, **kwargs):
        if not url.endswith("/reports"):
            return source_post(url, **kwargs)
        criteria = kwargs["json"]["params"]["SelectionCriteria"]
        dates = (criteria["DateFrom"], criteria["DateTo"])
        periods.append(dates)
        calls.append("reports")
        assert criteria["Filter"][0]["Values"] == ["765"]
        current = dates[0] == "2026-12-13"
        header = b"CampaignId\tImpressions\tClicks\tCost\n"
        rows = (b"765\t1000\t50\t200.00\n" if current else b"765\t1000\t100\t100.00\n")
        if kind == "stable":
            rows = b"765\t1000\t100\t100.00\n"
        if kind == "low_sample":
            rows = b"765\t50\t5\t200.00\n" if current else b"765\t50\t10\t100.00\n"
        if current and kind == "empty":
            rows = b""
        if current and kind == "status_changed":
            campaign["State"] = "SUSPENDED"
        if current and kind == "role_revoked":
            monkeypatch.setattr("services.admin.staff_roles", lambda _uid: set())
        if current and kind == "cabinet_changed":
            monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", "766")
        return SimpleNamespace(status_code=200, content=header + rows)

    monkeypatch.setattr(direct.requests, "post", provider)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={growth_autopilot.GROWTH_AD_PAUSE_PERMISSION})
    cb = SimpleNamespace(data=growth_autopilot._DIRECT_REPORT+":compare:7:765",
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    await growth_autopilot.run(cb, None, ctx, None)
    text = edit.await_args.args[1]
    buttons = [b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
    pause = [b for b in buttons if b.text == "Проверить заявку на остановку"]
    assert bool(pause) is (kind == "deterioration")
    if kind in {"role_revoked", "cabinet_changed"}:
        assert "200 ₽" not in text and len(periods) == 1
        assert calls == ["get", "reports"]
    else:
        assert periods == [("2026-12-13", "2026-12-19"), ("2026-12-06", "2026-12-12")]
        assert calls == ["get", "reports", "get", "reports"]
        if kind == "deterioration":
            assert "расход вырос" in text and "не доказательство продаж" in text
            # Open the same existing guarded control owner, not a second direct write path.
            cb.data = pause[0].callback_data
            data = {}
            async def update(values):
                data.update(values)
            state = SimpleNamespace(get_state=AsyncMock(return_value=None), update_data=update,
                                    get_data=AsyncMock(side_effect=lambda: dict(data)))
            await growth_autopilot.run(cb, state, ctx, None)
            assert calls[-1] == "get"
            preview = control_edit.await_args.args[1]
            assert "#765" in preview and "без согласования" in preview
            submit = next(b for row in control_edit.await_args.kwargs["reply_markup"].inline_keyboard
                          for b in row if b.text == "Подать заявку")
            cb.data = submit.callback_data
            await growth_autopilot.run(cb, state, ctx, None)
            assert "передана на согласование" in control_edit.await_args.args[1]
    assert set(calls) <= {"get", "reports"}
    assert bool(gateway.apply_gateway_snapshot()["latest"]) is (kind == "deterioration")


def test_direct_single_report_refuses_disclosure_when_cabinet_changes_mid_read(test_provider, monkeypatch):
    from services.growth_autopilot import build_provider_campaign_report
    source_post = direct.requests.post

    def provider(url, **kwargs):
        if not url.endswith("/reports"):
            return source_post(url, **kwargs)
        monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "different-account")
        return SimpleNamespace(status_code=200, content=b"CampaignId\tImpressions\tClicks\tCost\n765\t100\t10\t42.00\n")
    monkeypatch.setattr(direct.requests, "post", provider)
    with pytest.raises(direct.CampaignBlocked, match="Кабинет изменился"):
        build_provider_campaign_report(staff_id=1, campaign_id=765)



@pytest.mark.parametrize(("threshold", "expected"), [(805218, "blocked"), (805223, "blocked"), (805224, "verified")])
def test_monthly_guard_rounds_each_campaign_before_summing_gross_weeks(test_provider, monkeypatch, threshold, expected):
    from datetime import UTC, datetime

    state, calls = test_provider
    state["State"] = "SUSPENDED"
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", str(threshold))
    now = datetime(2026, 12, 19, 21, tzinfo=UTC)
    monkeypatch.setattr(gateway, "_utc_now", lambda: now)
    monkeypatch.setattr(review, "_utc_now", lambda: now)
    # Each other campaign costs 36602 gross kopecks per week, not
    # 36601.22 rounded together. The old aggregate reserve was 805218.
    monkeypatch.setattr(direct.YandexCampaigns, "monthly_spend_admission",
                        lambda *_args, **_kw: ({765: 0, 766: 0, 767: 0}, frozenset({765, 766, 767}), (30001, 30001)))
    intent = _approve(gateway.create_campaign_change(
        action="campaign_resume", campaign_id=765, actor=1,
        previous_weekly_minor=50000, weekly_budget_minor=50000,
    ))
    result = gateway.execute_campaign_change(request_id=intent["id"], actor=1)
    assert result["status"] == expected
    assert calls == (["get", "resume", "get"] if expected == "verified" else ["get"])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "ready", "pending_then_ready", "error", "lost_id", "lost_status", "stale_claim",
    "new_price_before_upload", "new_price_after_upload", "changed_asset", "revoked",
])
async def test_studio_video_upload_and_attachment_use_one_guarded_gateway(
    test_provider, monkeypatch, tmp_path, kind,
):
    import base64
    import io
    import json
    from datetime import UTC, datetime, timedelta
    from hashlib import sha256

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import Chat, Message

    from handlers import admin_inline, admin_visual_creatives as form
    from services import visual_creative_gateway as visual
    from services.practice_package_prices import change_price, current_price
    from services.visual_creative_render_gateway import VisualRenderAsset, VisualRenderPack

    campaign, _ = test_provider
    campaign.update(State="OFF", Status="DRAFT", Name="Видео студии")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CREATIVE_ROTATE", "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_PRICE_PRACTICE_START_7", "1500")
    monkeypatch.setenv("VISUAL_GATEWAY_URL", "https://visual.example.test")
    monkeypatch.setenv("VISUAL_CREATIVE_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(visual, "_headers", lambda **_: {})
    monkeypatch.setattr(form, "_can_use_visual_creatives", lambda uid: uid == 1)

    preview = (Path(__file__).parent / "fixtures/creative_video/direct-ready-1080x1920.mp4").read_bytes()
    digest = sha256(preview).hexdigest()
    asset = VisualRenderAsset("story", "video", 1080, 1920, "video/mp4", digest, True, {})
    pack = VisualRenderPack("video-pack", "staff:1", "video-source", "succeeded", "", (asset,))
    content = [preview]

    class VideoResponse(io.BytesIO):
        headers = {"Content-Type": "video/mp4"}

    def fetch_preview(request, **_):
        assert request.full_url.endswith("/v1/creative/render-packs/video-pack/content/story?scope_id=staff%3A1")
        return VideoResponse(content[0])

    monkeypatch.setattr(visual, "_open_gateway_response", fetch_preview)
    package = "practice_start_7"
    pricing = current_price(package)
    variant = SimpleNamespace(concept=f"Абонемент [[price:{package}:rub]]", generation_id="generation-1",
                              composition={"body": f"Абонемент {pricing.rub} ₽"})
    status = ["CONVERTING" if kind in {"pending_then_ready", "stale_claim"} else "ERROR" if kind == "error" else "READY"]
    mutations = []
    video_state_reads = []
    original = direct.requests.post
    responsive = {"Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}],
                  "Href": "https://metrotherapy.ru/listen", "AdImages": None, "VideoExtensions": None}

    def provider(url, *, json, **kwargs):
        op = json["method"]
        surface = url.rsplit("/", 1)[-1]
        if op != "get":
            mutations.append(f"{op}:{surface}")
        if surface == "campaigns":
            if json["params"].get("FieldNames") == ["Id", "Name"]:
                data = {"Campaigns": [campaign]}
            else:
                return original(url, json=json, **kwargs)
        elif surface == "advideos" and op == "add":
            item, = json["params"]["AdVideos"]
            assert base64.b64decode(item["VideoData"]) == preview
            assert item["Name"] == f"metro-{digest[:24]}.mp4"
            # Claim must already exist before upload.
            with gateway.db() as conn:
                row = conn.execute("SELECT status FROM growth_apply_executions").fetchone()
                assert row["status"] == "claimed"
            if kind == "lost_id":
                raise requests.Timeout("mock upload accepted, ID response lost")
            data = {"AddResults": [{"Id": "studio-video-1"}]}
        elif surface == "advideos":
            assert op == "get" and json["params"]["SelectionCriteria"]["Ids"] == ["studio-video-1"]
            video_state_reads.append(status[0])
            # The known provider ID is journaled before the first readback.
            with gateway.db() as conn:
                record = conn.execute("SELECT evidence_json FROM growth_apply_executions ORDER BY request_id LIMIT 1").fetchone()
                assert "studio-video-1" in record["evidence_json"]
            if kind == "lost_status" and len(video_state_reads) == 1:
                raise requests.Timeout("mock status unavailable")
            data = {"AdVideos": [{"Id": "studio-video-1", "Status": status[0]}]}
        elif surface == "creatives":
            assert op == "add" and json["params"] == {"Creatives": [{"VideoExtensionCreative": {"VideoId": "studio-video-1"}}]}
            data = {"AddResults": [{"Id": 311}]}
        elif surface == "ads" and op == "update":
            assert json["params"] == {"Ads": [{"Id": 27, "ResponsiveAd": {"VideoExtensionIds": {"Items": [311]}}}]}
            responsive["VideoExtensions"] = {"Items": [{"CreativeId": 311}]}
            data = {"UpdateResults": [{"Id": 27}]}
        else:
            assert op == "get" and surface == "ads"
            data = {"Ads": [{"Id": 27, "CampaignId": 765, "AdGroupId": 25, "Status": "DRAFT",
                              "Type": "RESPONSIVE_AD", "State": "OFF", "ResponsiveAd": responsive}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": data})

    monkeypatch.setattr(direct.requests, "post", provider)
    edit, sent, alert = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(form, "safe_edit", edit)
    monkeypatch.setattr(form, "safe_answer_callback", alert)
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False,
                   allowed_perms={form.VISUAL_CREATIVE_PERMISSION, gateway.campaign_action_permission("creative_attach")})
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=10, chat_id=1, user_id=1))
    chat = Chat(id=1, type="private")
    user = SimpleNamespace(id=1)
    message = SimpleNamespace(chat=chat, from_user=user, answer_video=AsyncMock(), answer=sent, message_id=6)
    cb = SimpleNamespace(from_user=user, message=Message(message_id=7, chat=chat, date=datetime.now(UTC)))

    async def click(mock, label):
        cb.data = next(b.callback_data for row in mock.await_args.kwargs["reply_markup"].inline_keyboard
                       for b in row if b.text.startswith(label))
        await admin_inline.admin_gate(cb, state)

    await form._send_render_pack(message, pack, variant_id="test", state=state, variant=variant)
    assert message.answer_video.await_count == 1
    await click(sent, "Выбрать черновик")
    await click(edit, "Видео студии")
    await click(edit, "Подать заявку")
    row, = gateway.apply_gateway_snapshot()["latest"]
    assert row["action_type"] == "creative_upload_video" and row["status"] == "pending_review"
    assert mutations == []
    request = _approve(row)
    data = json.loads(request["payload_json"])
    assert data["creative_sha256"] == digest and data["rendered_video"]["sha256"] == digest

    def change_tariff():
        assert change_price(package, expected=pricing, rub=pricing.rub + 100, xtr=1500, changed_by=1)

    if kind == "new_price_before_upload":
        change_tariff()
        with pytest.raises(direct.CampaignBlocked, match="Тариф изменился"):
            gateway.execute_campaign_change(request_id=request["id"], actor=1)
        assert not mutations
        return
    if kind == "changed_asset":
        content[0] = preview + b"changed"
    if kind == "revoked":
        monkeypatch.setattr("services.admin_permissions.has_explicit_allowed_perm", lambda *_: False)
        with pytest.raises(PermissionError):
            gateway.execute_campaign_change(request_id=request["id"], actor=1)
        assert not mutations
        return

    result = gateway.execute_campaign_change(request_id=request["id"], actor=1)
    if kind == "changed_asset":
        assert result["status"] == "blocked" and not mutations
        return
    assert mutations == ["add:advideos"] and responsive["VideoExtensions"] is None
    if kind == "lost_id":
        assert result["status"] == "unknown"
        assert not gateway.apply_gateway_snapshot()["latest"][0]["video_upload_reconciliation"]
        with pytest.raises(direct.CampaignBlocked, match="ручная сверка"):
            gateway.reconcile_campaign_change(request_id=request["id"], actor=1)
        with pytest.raises(direct.CampaignBlocked, match="Повтора"):
            gateway.execute_campaign_change(request_id=request["id"], actor=1)
        return
    if kind == "error":
        assert result["status"] == "blocked" and result["video_upload_status"] == "ERROR"
        assert gateway.video_catalog(actor=1, campaign_id=765) == []
        return
    if kind in {"pending_then_ready", "lost_status", "stale_claim"}:
        assert result["status"] == "unknown"
        if kind == "stale_claim":
            # Simulate a process termination after its durable ID write.
            with gateway.db() as conn:
                conn.execute("UPDATE growth_apply_executions SET status='claimed',finished_at=NULL,claimed_at=?",
                             ((datetime.now(UTC) - timedelta(minutes=6)).isoformat(),))
        assert gateway.apply_gateway_snapshot()["latest"][0]["video_upload_reconciliation"]
        status[0] = "READY"
        assert gateway.reconcile_campaign_change(request_id=request["id"], actor=1)["video_uploaded"] is True
    else:
        assert result["status"] == "verified" and result["video_uploaded"] is True
    assert mutations == ["add:advideos"]
    if kind == "new_price_after_upload":
        change_tariff()
        assert gateway.video_catalog(actor=1, campaign_id=765) == []
        with pytest.raises(direct.CampaignBlocked, match="Тариф изменился"):
            gateway.create_campaign_change(action="creative_attach", actor=1, campaign_id=765, ad_id=27, video_id="studio-video-1")
        assert gateway.campaign_tariff_review(actor=1, offset=0)[0][0]["stale_video"] == 1
        assert mutations == ["add:advideos"]
        return
    # The second action independently verifies and attaches the uploaded ID.
    assert gateway.video_catalog(actor=1, campaign_id=765) == [("studio-video-1", f"Видео студии · заявка #{request['id']}")]
    attach = gateway.create_campaign_change(action="creative_attach", actor=1, campaign_id=765, ad_id=27, video_id="studio-video-1")
    assert mutations == ["add:advideos"]
    proof = json.loads(_approve(attach)["payload_json"])
    assert proof["uploaded_video_request_id"] == request["id"] and proof["creative_sha256"] == digest
    attached = gateway.execute_campaign_change(request_id=attach["id"], actor=1)
    assert attached["status"] == "verified" and attached["video_attached"] is True
    assert mutations == ["add:advideos", "add:creatives", "update:ads"]
    assert campaign["State"] == "OFF" and campaign["Status"] == "DRAFT"


def test_video_probe_rejects_missing_or_invalid_media(tmp_path, monkeypatch):
    from services import metrotherapy_visual_creatives as studio

    source = Path(__file__).parent / "fixtures/creative_video/direct-ready-1080x1920.mp4"
    assert studio._validated_ad_video(source) == source.read_bytes()
    corrupt = tmp_path / "fake.mp4"
    corrupt.write_bytes(b"not video")
    with pytest.raises(ValueError, match="MP4"):
        studio._validated_ad_video(corrupt)
    monkeypatch.setattr(studio.shutil, "which", lambda _: None)
    with pytest.raises(ValueError, match="ffprobe"):
        studio._validated_ad_video(source)


@pytest.mark.parametrize("case", ["oversize_probe", "not_tracks", "bad_duration", "wrong_codec", "tiny_frame", "squareish_frame", "slow_frame", "bad_audio", "zero_rate", "empty_file", "missing_file", "changed_after_probe", "removed_after_probe", "valid_audio"])
def test_video_probe_rejects_unusable_provider_tracks(case, tmp_path, monkeypatch):
    import json
    from services import metrotherapy_visual_creatives as studio

    video = {"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920, "avg_frame_rate": "25/1"}
    audio = {"codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2, "bit_rate": "64000"}
    metadata = {"streams": [video], "format": {"duration": "6", "format_name": "mov,mp4,m4a"}}
    path = tmp_path / "preview.mp4"
    path.write_bytes(b"mock media bytes")
    if case == "not_tracks":
        metadata["streams"] = {"bad": video}
    elif case == "bad_duration":
        metadata["format"]["duration"] = "nan"
    elif case == "wrong_codec":
        video["codec_name"] = "vp9"
    elif case == "tiny_frame":
        video["width"] = 100
    elif case == "squareish_frame":
        video["width"] = 1800
    elif case == "slow_frame":
        video["avg_frame_rate"] = "10/1"
    elif case == "zero_rate":
        video["avg_frame_rate"] = "1/0"
    elif case in {"bad_audio", "valid_audio"}:
        metadata["streams"].append(audio)
        if case == "bad_audio":
            audio["channels"] = 1
    elif case == "empty_file":
        path.write_bytes(b"")
    elif case == "missing_file":
        path.unlink()

    def probe(*args, **kwargs):
        assert kwargs["timeout"] == 15 and kwargs["check"] is True
        if case == "changed_after_probe":
            path.write_bytes(b"")
        elif case == "removed_after_probe":
            path.unlink()
        return SimpleNamespace(stdout=b"x" * 65537 if case == "oversize_probe" else json.dumps(metadata).encode())

    monkeypatch.setattr(studio.shutil, "which", lambda _: "/usr/bin/ffprobe")
    monkeypatch.setattr(studio.subprocess, "run", probe)
    if case == "valid_audio":
        assert studio._validated_ad_video(path) == b"mock media bytes"
    else:
        with pytest.raises(ValueError):
            studio._validated_ad_video(path)


@pytest.mark.parametrize("case", ["unready", "unavailable", "image", "success", "wrong_job", "wrong_mime"])
def test_original_video_upload_source_checks_staff_scope_and_cleans_temp_file(case, tmp_path, monkeypatch):
    from services import metrotherapy_visual_creatives as studio
    from services.visual_creative_gateway import VisualCreativeGatewayError

    source = Path(__file__).parent / "fixtures/creative_video/direct-ready-1080x1920.mp4"
    path = tmp_path / "download.mp4"
    path.write_bytes(source.read_bytes())
    def poll(**kwargs):
        assert kwargs == {"job_id": "studio_job", "scope_id": "staff:17"}
        if case == "unavailable":
            raise VisualCreativeGatewayError("not found")
        return SimpleNamespace(kind="image" if case == "image" else "video", status="queued" if case == "unready" else "succeeded", asset_ready=case != "unready")
    monkeypatch.setattr(studio, "poll_metrotherapy_visual", poll)
    monkeypatch.setattr(studio, "materialize_metrotherapy_visual", lambda _: path)
    if case == "success":
        assert studio.read_metrotherapy_ad_video(job_id="studio_job", staff_id=17) == source.read_bytes()
        assert not path.exists()
    else:
        if case == "wrong_mime":
            monkeypatch.setattr(studio, "require_current_image_price", lambda *a, **k: None)
        with pytest.raises(ValueError):
            studio.read_metrotherapy_ad_video(job_id="../wrong" if case == "wrong_job" else "studio_job", staff_id=17,
                                             rendered_video={"mime_type": "image/jpeg"} if case == "wrong_mime" else None)
        assert path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["exact", "bound_exact", "foreign", "changed", "revoked", "unregistered", "incomplete", "low_start", "registry_initial_error", "registry_repeat_error"])
async def test_direct_review_joins_current_registered_link_to_exact_consent_cohorts(test_provider, monkeypatch, kind):
    import json
    from datetime import UTC, datetime, timedelta

    from services import growth_autopilot as service
    from services.admin_ad_links import create_ad_link
    from services.db import db
    from services.growth_click_tracking import issue_measurement_ticket, redeem_measurement_ticket
    from services.growth_conversion_hub import record_payment_conversion_dry_run_safe
    from services.payments.yookassa_quotes import CheckoutQuote, reserve_checkout_quote, bind_checkout_payment
    from services.migrations.growth_measurement_ticket_v1 import apply

    _, calls = test_provider
    source_post = direct.requests.post
    monkeypatch.setattr(service, "_utc_now", lambda: datetime(2026, 12, 19, 21, 15, tzinfo=UTC))
    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    if kind == "bound_exact":
        from services.admin_ad_links import direct_campaign_link
        monkeypatch.setattr("services.admin_ad_links._utc_now", lambda: datetime(2026, 12, 1, tzinfo=UTC))
        link = direct_campaign_link("test-agency", 765, create=True)
        foreign = create_ad_link("yandex_direct", campaign=link["campaign"], creative=link["creative"])
        monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    else:
        link = create_ad_link("yandex_direct", campaign="same", creative="same")
        foreign = create_ad_link("yandex_direct", campaign="same", creative="same")
        monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", link["tracking_url"] if kind != "unregistered" else "https://metrotherapy.ru/pay/r/ad_999999999")
    landing = link["tracking_url"]
    with db() as conn:
        apply(conn)

    def visit(item, channel, uid, timestamp, paid=False):
        monkeypatch.setattr("services.events._now_utc_iso", lambda: timestamp)
        ticket = issue_measurement_ticket(item["payload"], platform=channel)
        assert redeem_measurement_ticket(uid, platform=channel, token=ticket)
        assert redeem_measurement_ticket(uid, platform=channel, token=ticket)
        if paid:
            quote = CheckoutQuote(f"intent-{uid}", uid, "p10", 99000, "RUB", channel, "")
            assert reserve_checkout_quote(quote)
            payment_id = f"synthetic-{uid}"
            assert bind_checkout_payment(quote, {"id": payment_id, "amount":{"value":"990.00","currency":"RUB"},
                "metadata":{"intent_id":quote.intent_id,"user_id":str(uid),"external_user_id":str(uid),
                            "kind":"tokens","source":channel,"package_id":"p10","quote_version":"1"}})
            with db() as conn:
                # The bound invoice follows the consent by one second.
                conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                    ((datetime.fromisoformat(timestamp)+timedelta(seconds=1)).isoformat(), quote.intent_id))
            assert record_payment_conversion_dry_run_safe(source_platform="yookassa",
                source_event="payment.succeeded", external_event_id=payment_id, user_id=uid,
                amount_minor=99000, currency="RUB").inserted

    # 21:00 UTC is midnight in Moscow. A different registered link can
    # deliberately have identical marketing labels; it must not be joined.
    visit(link, "telegram", 551001, "2026-12-12T20:59:59+00:00")
    visit(link, "vk", 551002, "2026-12-12T21:00:00+00:00", paid=True)
    visit(link, "max", 551003, "2026-12-16T00:00:00+00:00")
    visit(foreign, "vk", 551004, "2026-12-14T00:00:00+00:00", paid=True)
    visit(link, "telegram", 551005, "2026-12-19T21:00:00+00:00", paid=True)
    if kind == "low_start":
        monkeypatch.setattr("services.events._now_utc_iso", lambda: "2026-12-15T00:00:00+00:00")
        for _ in range(20):
            assert issue_measurement_ticket(link["payload"], platform="max")
    if kind == "incomplete":
        with db() as conn:
            row = conn.execute("SELECT id,meta FROM events WHERE name='messenger_choice' AND meta LIKE ? ORDER BY id LIMIT 1", (f"%{link['payload']}%",)).fetchone()
            metadata = json.loads(row[1])
            metadata["campaign"] = "forged"
            conn.execute("UPDATE events SET meta=? WHERE id=?", (json.dumps(metadata), row[0]))

    ad_reads = 0

    def provider(url, **kwargs):
        nonlocal ad_reads
        if url.endswith("/reports"):
            calls.append("reports")
            return SimpleNamespace(status_code=200,
                content=b"CampaignId\tImpressions\tClicks\tCost\n765\t1000\t100\t100.00\n")
        if url.endswith("/ads"):
            calls.append("ads_get")
            assert kwargs["json"]["method"] == "get"
            ad_reads += 1
            if kind == "revoked":
                monkeypatch.setattr("services.admin.staff_roles", lambda _uid: set())
            href = foreign["tracking_url"] if kind == "foreign" or (kind == "changed" and ad_reads > 1) else landing
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Ads": [{
                "Id": 7651, "CampaignId": 765, "AdGroupId": 7652, "Type": "RESPONSIVE_AD",
                "State": "ON", "Status": "ACCEPTED", "ResponsiveAd": {"Href": href}}]}})
        return source_post(url, **kwargs)

    if kind in {"registry_initial_error", "registry_repeat_error"}:
        from services import admin_ad_links
        real_resolve = admin_ad_links.resolve_ad_link_payload
        reads = 0

        def fail_registry(payload, *, conn=None):
            nonlocal reads
            # The recursive read inside the canonical resolver is the same
            # transaction, not another operator review boundary.
            if conn is None:
                reads += 1
                if kind == "registry_initial_error" or reads > 1:
                    raise RuntimeError("synthetic unavailable registry")
            return real_resolve(payload, conn=conn)

        monkeypatch.setattr(admin_ad_links, "resolve_ad_link_payload", fail_registry)

    monkeypatch.setattr(direct.requests, "post", provider)
    edit = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", AsyncMock())
    ctx = AdminCtx(uid=1, roles={"marketing"}, staff_kb=None, is_superadmin=False, allowed_perms=None)
    cb = SimpleNamespace(data=growth_autopilot._DIRECT_REPORT+":compare:7:765",
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    await growth_autopilot.run(cb, None, ctx, None)
    text = edit.await_args.args[1]
    if kind in {"exact", "bound_exact"}:
        assert "Ранее: выбор мессенджера 1, вход 1, демо 0, тарифы 0, переходы с оплатой 0" in text
        assert "Сейчас: выбор мессенджера 2, вход 2, демо 0, тарифы 0, переходы с оплатой 1" in text
        assert "CAC и ROMI не рассчитаны" in text and ad_reads == 2
    elif kind == "low_start":
        assert "Сейчас: выбор мессенджера 22, вход 2" in text
        assert "менее 35% зрелых переходов" in text
    else:
        assert "Сейчас: выбор мессенджера" not in text
    assert "551002" not in text and "growth-measurement:" not in text
    assert not gateway.apply_gateway_snapshot()["latest"]
    assert set(calls) <= {"get", "reports", "ads_get"}


@pytest.mark.parametrize("threshold", ["", "-1", "bad"])
@pytest.mark.parametrize("action,after,expected", [
    ("campaign_resume", 50000, "blocked"),
    ("budget_change", 60000, "blocked"),
    ("budget_change", 45000, "verified"),
    ("campaign_pause", 0, "verified"),
])
def test_spend_increase_requires_explicit_monthly_cap_but_pause_and_reduction_remain_available(test_provider, monkeypatch, threshold, action, after, expected):
    campaign, calls = test_provider
    campaign["State"] = "ON" if action == "campaign_pause" else "SUSPENDED"
    admission = Mock(side_effect=AssertionError("missing/invalid cap or safe decrease must not fetch spend"))
    monkeypatch.setattr(direct.YandexCampaigns, "monthly_spend_admission", admission)
    row = _approve(gateway.create_campaign_change(action=action, campaign_id=765, actor=1,
                                                   previous_weekly_minor=50000, weekly_budget_minor=after))
    monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", threshold)
    result = gateway.execute_campaign_change(request_id=row["id"], actor=1)
    assert result["status"] == expected
    admission.assert_not_called()
    if expected == "blocked":
        assert calls == ["get"]
        assert campaign["State"] == "SUSPENDED"
        assert "порог" in str(result).lower()
    elif action == "campaign_pause":
        assert calls == ["get", "suspend", "get"]
    else:
        assert calls == ["get", "update", "get"]
        assert campaign["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] == 450_000_000


@pytest.mark.parametrize("threshold", [None, "invalid"])
@pytest.mark.parametrize("action,after", [("campaign_resume", 50000), ("budget_change", 60000), ("campaign_launch", 50000)])
def test_spend_request_rejects_missing_cap_before_ad_review_or_any_provider_call(test_provider, monkeypatch, action, after, threshold):
    _, calls = test_provider
    if threshold is None:
        monkeypatch.delenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", raising=False)
    else:
        monkeypatch.setenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", threshold)
    with pytest.raises(direct.CampaignBlocked, match="порог"):
        gateway.create_campaign_change(action=action, campaign_id=765, actor=1,
                                       previous_weekly_minor=50000, weekly_budget_minor=after, ad_id=27)
    assert calls == []
    assert not gateway.apply_gateway_snapshot()["latest"]


@pytest.mark.parametrize("outcome", ["success", "price_drift", "drift_after_admission", "target_drift", "segment_drift", "active_auto"])
def test_network_video_draft_to_moderation_and_resume_uses_one_guarded_gateway(test_provider, monkeypatch, outcome):
    import base64
    from datetime import date, timedelta
    from hashlib import sha256

    from services import metrotherapy_visual_creatives as studio
    from services.practice_package_prices import change_price, current_price

    campaign, _ = test_provider
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_PRICE_PRACTICE_START_7", "1500")
    for key in ('GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED', 'GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE',
                'GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH', 'GROWTH_APPLY_ALLOW_CREATIVE_ROTATE'):
        monkeypatch.setenv(key, 'true')
    monkeypatch.setenv('GROWTH_YANDEX_LANDING_URL', 'https://metrotherapy.ru/listen')
    binary = b'synthetic already validated studio video'
    monkeypatch.setattr(studio, 'read_metrotherapy_ad_video', lambda **_: binary)
    pricing = current_price("practice_start_7")
    rendered = {"pack_id":"network-pack", "format_id":"story", "mime_type":"video/mp4", "sha256":sha256(binary).hexdigest(),
                "price":{"concept":"Пакет [[price:practice_start_7:rub]]", "body":f"Пакет {pricing.rub} ₽"}}
    observed = {'groups': [], 'keywords': [], 'ads': [], 'audience': []}
    mutations = []
    drift_on_report = False
    original = direct.requests.post

    def provider(url, *, json, **kwargs):
        surface = url.rsplit('/',1)[-1]
        if surface == 'reports':
            if drift_on_report:
                observed['ads'][0]['ResponsiveAd']['Titles']=[{'Title':'Изменено во время расчёта'}]
            return original(url, json=json, **kwargs)
        method, params = json['method'], json['params']
        if method != 'get':
            mutations.append(f'{method}:{surface}')
        if surface == 'campaigns':
            if method == 'add':
                item, = params['Campaigns']
                strategy = item['UnifiedCampaign']['BiddingStrategy']
                assert strategy == {'Search':{'BiddingStrategyType':'SERVING_OFF'}, 'Network':{
                    'BiddingStrategyType':'WB_MAXIMUM_CLICKS','PlacementTypes':{'Network':'YES','Maps':'NO'},
                    'WbMaximumClicks':{'WeeklySpendLimit':500_000_000,'BidCeiling':25_000_000}}}
                campaign.update(**item, State='OFF', Status='DRAFT', StatusPayment='ALLOWED')
                campaign['UnifiedCampaign'].update(PackageBiddingStrategy=None, WeeklyBudgetRollover=0)
                data = {'AddResults':[{'Id':765}]}
            else:
                return original(url,json=json,**kwargs)
        elif surface == 'adgroups':
            if method == 'add':
                item,=params['AdGroups']; observed['groups']=[{**item,'Id':25,'Type':'UNIFIED_AD_GROUP'}]
                data={'AddResults':[{'Id':25}]}
            else:
                data={'AdGroups':observed['groups']}
        elif surface == 'keywords':
            if method == 'add':
                item,=params['Keywords']; assert 'Bid' not in item and item['AdGroupId']==25
                observed['keywords']=[{**item, 'Id':56,'CampaignId':765,'Status':'DRAFT','State':'ON'},
                    {'Id':901,'AdGroupId':25,'CampaignId':765,'Keyword':'---autotargeting','Status':'DRAFT','State':'ON' if outcome == 'active_auto' else 'SUSPENDED'}]
                data={'AddResults':[{'Id':56}]}
            else:
                data={'Keywords':observed['keywords']}
        elif surface == 'audiencetargets':
            assert method == 'get' and params['SelectionCriteria']=={'AdGroupIds':[25]}
            data={'AudienceTargets':observed['audience']}
        elif surface == 'ads':
            if method == 'add':
                item,=params['Ads']; copy=item['ResponsiveAd']
                observed['ads']=[{'Id':27,'CampaignId':765,'AdGroupId':25,'Status':'DRAFT','State':'OFF','Type':'RESPONSIVE_AD',
                    'ResponsiveAd':{'Titles':[{'Title':v} for v in copy['Titles']], 'Texts':[{'Text':v} for v in copy['Texts']],
                                    'Href':copy['Href'],'AdImages':None,'VideoExtensions':None}}]
                data={'AddResults':[{'Id':27}]}
            elif method == 'update':
                assert params=={'Ads':[{'Id':27,'ResponsiveAd':{'VideoExtensionIds':{'Items':[311]}}}]}
                observed['ads'][0]['ResponsiveAd']['VideoExtensions']={'Items':[{'CreativeId':311,'Status':'DRAFT'}]}
                data={'UpdateResults':[{'Id':27}]}
            elif method == 'moderate':
                assert params['SelectionCriteria']=={'Ids':[27]}
                campaign['Status']='MODERATION'; observed['ads'][0]['Status']='MODERATION'
                data={'ModerateResults':[{'Id':27}]}
            else:
                data={'Ads':observed['ads']}
        elif surface == 'advideos':
            if method == 'add':
                item,=params['AdVideos']; assert base64.b64decode(item['VideoData'])==binary
                data={'AddResults':[{'Id':'studio-video-network'}]}
            else:
                assert params['SelectionCriteria']['Ids']==['studio-video-network']
                data={'AdVideos':[{'Id':'studio-video-network','Status':'READY'}]}
        elif surface == 'creatives':
            assert method=='add' and params=={'Creatives':[{'VideoExtensionCreative':{'VideoId':'studio-video-network'}}]}
            data={'AddResults':[{'Id':311}]}
        else:
            pytest.fail(f'Unexpected surface {surface}')
        return SimpleNamespace(status_code=200,json=lambda: {'result':data})

    monkeypatch.setattr(direct.requests,'post',provider)
    def execute(row):
        last=list(mutations)
        _approve(row)
        view=gateway.preview_campaign_execution(request_id=row['id'],actor=1)
        assert view['placement']=='network' and view['bid_ceiling_minor']==2500
        assert mutations==last
        result=gateway.execute_campaign_change(request_id=row['id'],actor=1)
        assert result['status']=='verified',result
        return result

    draft=gateway.create_campaign_change(action='campaign_create',campaign_id=0,actor=1,draft_name='РСЯ видео',
        start_date=(date.today()+timedelta(days=2)).isoformat(),weekly_budget_minor=50000,placement='network',bid_ceiling_minor=2500)
    assert mutations==[]
    assert execute(draft)['state']=='OFF'
    candidate=gateway.preview_ad_preparation(actor=1,campaign_id=765)
    assert candidate['placement']=='network' and candidate['bid_ceiling_minor']==2500
    details={'region_id':47,'bid_minor':2500,'keyword':'аудио для отдыха','title':'Метротерапия','text':'Спокойный вечер'}
    with pytest.raises(direct.CampaignBlocked,match='Максимум за клик'):
        gateway.create_campaign_change(action='ad_draft_prepare',campaign_id=765,actor=1,weekly_budget_minor=50000,
            reviewed_preparation=candidate,ad_draft={**details,'bid_minor':2600})
    prepared=gateway.create_campaign_change(action='ad_draft_prepare',campaign_id=765,actor=1,weekly_budget_minor=50000,
        reviewed_preparation=candidate,ad_draft=details,reviewed_copy=gateway.preview_ad_draft_copy(**details))
    assert execute(prepared)['ad_id']==27
    candidate=gateway.preview_video_attachment(actor=1,campaign_id=765)
    upload=gateway.create_campaign_change(action='creative_upload_video',campaign_id=765,actor=1,ad_id=27,
        creative_job_id='studio-job',rendered_video=rendered,reviewed_video={**candidate,'creative_sha256':sha256(binary).hexdigest()})
    assert execute(upload)['video_uploaded'] is True
    candidate=gateway.preview_video_attachment(actor=1,campaign_id=765)
    attachment=gateway.create_campaign_change(action='creative_attach',campaign_id=765,actor=1,ad_id=27,
        video_id='studio-video-network',reviewed_video=candidate)
    assert execute(attachment)['video_attached'] is True
    candidate=gateway.preview_moderation_candidate(actor=1,campaign_id=765)
    assert candidate['snapshot']['video_creative_id']==311 and candidate['snapshot']['placement']=='network'
    assert candidate['snapshot']['targeting']['autotargeting'] == {'id':901, 'state':'ON' if outcome == 'active_auto' else 'SUSPENDED'}
    from handlers.admin_campaign_launch import _format_candidate
    assert ('может расширять охват' if outcome == 'active_auto' else 'Автотаргетинг: остановлен') in _format_candidate(candidate)
    launch=gateway.create_campaign_change(action='campaign_launch',campaign_id=765,actor=1,ad_id=27,
        previous_weekly_minor=50000,weekly_budget_minor=50000,reviewed_moderation=candidate)
    if outcome in ("target_drift", "segment_drift"):
        _approve(launch)
        if outcome == "target_drift":
            observed["keywords"][1]["State"] = "ON"
        else:
            observed["audience"] = [{"Id": 8, "AdGroupId":25, "CampaignId":765, "RetargetingListId": 19, "State":"ON"}]
        result = gateway.execute_campaign_change(request_id=launch["id"], actor=1)
        assert result["status"] == "blocked" and mutations[-1] == "update:ads"
        assert campaign["Status"] == "DRAFT"
        return
    if outcome == "drift_after_admission":
        drift_on_report = True
        _approve(launch)
        result = gateway.execute_campaign_change(request_id=launch['id'],actor=1)
        assert result['status']=='blocked' and mutations[-1]=='update:ads'
        assert campaign['State']=='OFF' and campaign['Status']=='DRAFT'
        return
    assert execute(launch)['moderation']=='MODERATION'
    assert mutations==['add:campaigns','add:adgroups','add:keywords','add:ads','add:advideos','add:creatives','update:ads','moderate:ads']
    assert campaign['State']=='OFF'
    campaign.update(State='SUSPENDED',Status='ACCEPTED')
    ad=observed['ads'][0]; ad['Status']='ACCEPTED'; observed['keywords'][0]['Status']='ACCEPTED'; observed['keywords'][1]['Status']='ACCEPTED'
    video=ad['ResponsiveAd']['VideoExtensions']['Items'][0]
    video['Status']='REJECTED'
    observed_status = gateway.observe_reviewed_moderation(staff_id=3, request_id=launch['id'])
    assert observed_status['moderation'] == 'ACCEPTED' and observed_status['video_moderation_confirmed'] is False
    assert mutations[-1] == 'moderate:ads'
    with pytest.raises(direct.CampaignBlocked,match='Видеодополнение'):
        gateway.preview_campaign_control(actor=1,action='campaign_resume',campaign_id=765)
    video['Status']='ACCEPTED'
    assert gateway.observe_reviewed_moderation(staff_id=3, request_id=launch['id'])['video_moderation_confirmed'] is True
    assert mutations[-1] == 'moderate:ads'
    if outcome == "price_drift":
        assert change_price("practice_start_7", expected=pricing, rub=pricing.rub+100,xtr=1500,changed_by=1)
        with pytest.raises(direct.CampaignBlocked,match="Тариф изменился"):
            gateway.preview_campaign_control(actor=1,action='campaign_resume',campaign_id=765)
        assert campaign['State']=='SUSPENDED' and mutations[-1]=='moderate:ads'
        return
    old_auto_state = observed['keywords'][1]['State']
    observed['keywords'][1]['State'] = 'SUSPENDED' if old_auto_state == 'ON' else 'ON'
    with pytest.raises(direct.CampaignBlocked, match='таргетинг изменились'):
        gateway.preview_campaign_control(actor=1,action='campaign_resume',campaign_id=765)
    observed['keywords'][1]['State'] = old_auto_state
    preview=gateway.preview_campaign_control(actor=1,action='campaign_resume',campaign_id=765)
    assert preview['placement']=='network'
    resume=_approve(gateway.create_campaign_change(action='campaign_resume',campaign_id=765,actor=1,
        previous_weekly_minor=50000,weekly_budget_minor=50000,reviewed_control=preview))
    # An external edit to a placement or CPC cannot reuse the approval, even with the same weekly cap.
    strategy=campaign['UnifiedCampaign']['BiddingStrategy']['Network']['WbMaximumClicks']
    strategy['BidCeiling']=30_000_000
    assert gateway.execute_campaign_change(request_id=resume['id'],actor=1)['status']=='blocked'
    assert 'resume' not in [method.split(':')[0] for method in mutations]
    strategy['BidCeiling']=25_000_000
    preview=gateway.preview_campaign_control(actor=1,action='campaign_resume',campaign_id=765)
    resume=gateway.create_campaign_change(action='campaign_resume',campaign_id=765,actor=1,
        previous_weekly_minor=50000,weekly_budget_minor=50000,reviewed_control=preview)
    assert execute(resume)['state']=='ON'
    # Pause succeeds regardless of new placement creation feature being disabled.
    monkeypatch.delenv('GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED')
    pause=_approve(gateway.create_campaign_change(action='campaign_pause',campaign_id=765,actor=1))
    assert gateway.execute_campaign_change(request_id=pause['id'],actor=1)['state']=='SUSPENDED'
    with pytest.raises(direct.CampaignBlocked,match='отключено'):
        gateway.preview_campaign_control(actor=1,action='campaign_resume',campaign_id=765)


@pytest.mark.parametrize('bad_mode', ['maps', 'rollover', 'period', 'missing_ceiling', 'search_on', 'unknown_strategy_option'])
def test_network_budget_inventory_requires_exact_placement_and_cap(test_provider, monkeypatch, bad_mode):
    campaign, _ = test_provider
    strategy = direct.YandexCampaigns._bidding_strategy(50000, placement='network', bid_ceiling_minor=2500)
    campaign['UnifiedCampaign'] = {**strategy, 'WeeklyBudgetRollover':0,'PackageBiddingStrategy':None}
    network = campaign['UnifiedCampaign']['BiddingStrategy']['Network']
    limits = network['WbMaximumClicks']
    if bad_mode == 'maps': network['PlacementTypes']['Maps']='YES'
    elif bad_mode == 'rollover': campaign['UnifiedCampaign']['WeeklyBudgetRollover']=100
    elif bad_mode == 'period': limits['CustomPeriodBudget']={'AutoContinue':'YES'}
    elif bad_mode == 'missing_ceiling': del limits['BidCeiling']
    elif bad_mode == 'search_on': campaign['UnifiedCampaign']['BiddingStrategy']['Search']['BiddingStrategyType']='HIGHEST_POSITION'
    elif bad_mode == 'unknown_strategy_option': limits['BudgetIncreasePercent']=50
    assert direct.YandexCampaigns._budget_minor(campaign)==0
    with pytest.raises(direct.CampaignBlocked):
        direct.YandexCampaigns._placement_binding(campaign)


@pytest.mark.asyncio
async def test_network_draft_ui_explicitly_binds_scope_weekly_budget_and_click_ceiling(test_provider, monkeypatch):
    import json
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_draft as form, admin_inline

    _, calls = test_provider
    monkeypatch.setenv('GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED','true')
    monkeypatch.setenv('GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE','true')
    edit, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(form,'safe_edit',edit)
    monkeypatch.setattr(form,'safe_answer_callback',answer)
    monkeypatch.setattr(growth_autopilot,'safe_edit',edit)
    ctx = AdminCtx(uid=1,roles={'marketing'},staff_kb=None,is_superadmin=False,
        allowed_perms={'admin:growth:autopilot',gateway.campaign_action_permission('campaign_create')})
    monkeypatch.setattr(admin_inline,'_load_admin_ctx',lambda uid:ctx)
    state=FSMContext(MemoryStorage(),StorageKey(bot_id=10,chat_id=1,user_id=1))
    chat=SimpleNamespace(type='private')
    sent=AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in range(100,110)])
    cb=SimpleNamespace(data='admin:growth:autopilot:campaigns',from_user=SimpleNamespace(id=1),message=SimpleNamespace(chat=chat,answer=sent))
    await admin_inline.admin_gate(cb,state)
    cb.data=_find_button(edit,'Новый черновик Директа'); await admin_inline.admin_gate(cb,state)
    assert 'Где размещать' in edit.await_args.args[1] and sent.await_count==0
    cb.data=_find_button(edit,'РСЯ · видео и изображения'); await admin_inline.admin_gate(cb,state)
    async def reply(text, message_id):
        await admin_inline.admin_campaign_draft_input(SimpleNamespace(chat=chat,text=text,from_user=SimpleNamespace(id=1),
            answer=sent,reply_to_message=SimpleNamespace(message_id=message_id)),state)
    await reply('Вечерние практики РСЯ',100)
    await reply('500',101)
    assert 'максимальной ценой' in sent.await_args.args[0]
    await reply('600',102)
    assert 'не выше' in sent.await_args.args[0]
    await reply('25,50',103)
    cb.data=_find_button(sent,'Завтра'); await admin_inline.admin_gate(cb,state)
    assert 'РСЯ, только сети' in edit.await_args.args[1] and '25.50 ₽' in edit.await_args.args[1]
    assert '500.00 ₽' in edit.await_args.args[1] and calls==[]
    cb.data=_find_button(edit,'Подать заявку'); await admin_inline.admin_gate(cb,state)
    row,=gateway.apply_gateway_snapshot()['latest']
    with gateway.db() as conn:
        payload=json.loads(conn.execute('SELECT payload_json FROM growth_apply_requests WHERE id=?',(row['id'],)).fetchone()['payload_json'])
    assert row['status']=='pending_review' and payload['placement']=='network' and payload['bid_ceiling_minor']==2550
    assert payload['weekly_budget_minor']==50000 and calls==[]


def test_legacy_search_approval_cannot_resume_network_with_same_weekly_budget(test_provider, monkeypatch):
    campaign, calls = test_provider
    monkeypatch.setenv('GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED','true')
    campaign['State']='SUSPENDED'
    row=_approve(gateway.create_campaign_change(action='campaign_resume',campaign_id=765,actor=1,
        previous_weekly_minor=50000,weekly_budget_minor=50000))
    campaign['UnifiedCampaign']={**direct.YandexCampaigns._bidding_strategy(50000,placement='network',bid_ceiling_minor=2500),
                                 'WeeklyBudgetRollover':0,'PackageBiddingStrategy':None}
    result=gateway.execute_campaign_change(request_id=row['id'],actor=1)
    assert result['status']=='blocked' and campaign['State']=='SUSPENDED' and calls==['get']


def test_network_creation_default_off_and_no_legacy_origin(test_provider, monkeypatch):
    from datetime import date, timedelta
    campaign, calls = test_provider
    monkeypatch.setenv('GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE','true')
    monkeypatch.delenv('GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED',raising=False)
    with pytest.raises(direct.CampaignBlocked,match='отключены'):
        gateway.create_campaign_change(action='campaign_create',campaign_id=0,actor=1,draft_name='РСЯ',
            start_date=(date.today()+timedelta(days=2)).isoformat(),weekly_budget_minor=50000,placement='network',bid_ceiling_minor=2500)
    assert calls==[]
    monkeypatch.setenv('GROWTH_YANDEX_NETWORK_DRAFTS_ENABLED','true')
    campaign['State']='SUSPENDED'
    campaign['UnifiedCampaign']={**direct.YandexCampaigns._bidding_strategy(50000,placement='network',bid_ceiling_minor=2500),
                                 'WeeklyBudgetRollover':0,'PackageBiddingStrategy':None}
    with pytest.raises(direct.CampaignBlocked,match='созданный через этот бот'):
        gateway.preview_campaign_control(actor=1,action='campaign_resume',campaign_id=765)
    assert calls==['get']


@pytest.mark.asyncio
async def test_network_preparation_ui_uses_campaign_ceiling_not_manual_keyword_bid(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from handlers import admin_campaign_prepare as form

    candidate={'account':'test-agency','campaign_id':765,'campaign_name':'РСЯ видео','weekly_budget_minor':50000,
               'placement':'network','bid_ceiling_minor':2500,'landing_url':'https://metrotherapy.ru/listen'}
    monkeypatch.setattr(form,'require_campaign_operator',lambda *_:None)
    monkeypatch.setattr(form,'preview_ad_preparation',lambda **_:dict(candidate))
    monkeypatch.setattr(form,'search_preparation_regions',lambda **_:[(47,'Нижний Новгород')])
    monkeypatch.setattr(form,'safe_edit',AsyncMock())
    monkeypatch.setattr(form,'safe_answer_callback',AsyncMock())
    state=FSMContext(MemoryStorage(),StorageKey(bot_id=10,chat_id=1,user_id=1))
    sent=AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in range(100,120)])
    chat=SimpleNamespace(type='private')
    cb=SimpleNamespace(data=form.PREFIX+':pick:765',from_user=SimpleNamespace(id=1),message=SimpleNamespace(chat=chat,answer=sent))
    ctx=AdminCtx(uid=1,roles={'marketing'},staff_kb=None,is_superadmin=False,allowed_perms=None)
    await form.run(cb,state,ctx)
    await form.handle_text(SimpleNamespace(chat=chat,text='Нижний Новгород',from_user=SimpleNamespace(id=1),answer=sent,
        reply_to_message=SimpleNamespace(message_id=100)),state)
    cb.data=_find_button(sent,'Нижний Новгород'); await form.run(cb,state,ctx)
    assert 'максимум за клик 25.00 ₽' in sent.await_args.args[0]
    flow=await form._flow(state)
    assert flow['step']=='copy' and flow['bid_minor']==2500 and flow['reply_to'] is None
    assert 'Ответьте ставкой' not in ''.join(str(call.args[0]) for call in sent.await_args_list)


def test_targeting_receipt_round_trip_and_rejects_unknown_fields():
    from services.growth_apply_gateway_core import normalize_payload, stable_json
    import json

    auto = _search_keyword_rows({"Id": 56, "CampaignId": 765, "AdGroupId": 25, "Status": "DRAFT"})[1]
    targeting = {"manual_state": "ON", "audience_targets": "none_observed", "autotargeting": {
        "id": auto["Id"], "state": "ON", "settings": auto["AutotargetingSettings"],
        "search_bid_auto": "NO", "search_bid_minor": 2500,
    }}
    payload = {"targeting": targeting, "moderation_review": "bound_v1"}
    assert json.loads(stable_json(normalize_payload(payload))) == payload
    for altered in (
        {**targeting, "unexpected": "private text"},
        {**targeting, "manual_state": "UNKNOWN"},
        {**targeting, "autotargeting": {**targeting["autotargeting"], "id": True}},
        {**targeting, "autotargeting": {"state": "not_returned", "opaque": "not consented"}},
    ):
        with pytest.raises(ValueError, match="invalid_direct_targeting"):
            normalize_payload({"targeting": altered})


@pytest.mark.parametrize("case", ["changed", "already_exact", "category_drift", "foreign_id", "bid_lost", "bid_drift", "later_drift", "network"])
def test_selected_precise_search_profile_is_applied_and_read_back_before_moderation(test_provider, monkeypatch, case):
    from copy import deepcopy

    state, calls = test_provider
    state.update(State="OFF", Status="DRAFT")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_CREATE", "true")
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    stages = {"AdGroups": [], "Keywords": [], "Ads": []}
    old_http = direct.requests.post
    desired = direct.precise_search_settings()
    observed = deepcopy(desired)
    auto_bid = "NO" if case == "already_exact" else "YES"
    bid = 25_000_000 if case == "already_exact" else 10_000_000
    if case != "already_exact":
        observed["Categories"]["Broader"] = "YES"

    def provider(url, *, json, **args):
        nonlocal observed, auto_bid, bid
        method, params = json["method"], json["params"]
        if url.endswith("/campaigns"):
            assert method == "get"
            return old_http(url, json=json, **args)
        resource = url.rsplit("/", 1)[-1]
        calls.append((resource, method))
        if resource == "audiencetargets":
            assert method == "get"
            result = {"AudienceTargets": []}
        elif resource == "keywordbids":
            assert method == "set"
            assert params == {"KeywordBids": [{"KeywordId": 901, "SearchBid": 25_000_000, "AutotargetingSearchBidIsAuto": "NO"}]}
            auto_bid, bid = "NO", 25_000_000
            if case == "bid_lost":
                raise requests.Timeout("write receipt lost")
            if case == "bid_drift":
                auto_bid = "YES"
            result = {"SetResults": [{"KeywordId": 901}]}
        elif resource == "keywords" and method == "update":
            assert params == {"Keywords": [{"Id": 901, "AutotargetingSettings": desired}]}
            if case != "category_drift":
                observed = deepcopy(desired)
            result = {"UpdateResults": [{"Id": 902 if case == "foreign_id" else 901}]}
        else:
            name = {"adgroups": "AdGroups", "keywords": "Keywords", "ads": "Ads"}[resource]
            if method == "get":
                rows = deepcopy(stages[name])
                if name == "Keywords" and rows:
                    rows = _search_keyword_rows(rows[0])
                    rows[1].update(AutotargetingSettings=deepcopy(observed), Bid=bid, AutotargetingSearchBidIsAuto=auto_bid)
                result = {name: rows}
            else:
                assert method == "add"
                item, = params[name]
                if name == "AdGroups":
                    row = {**item, "Id": 18, "Type": "UNIFIED_AD_GROUP"}
                elif name == "Keywords":
                    assert item == {"AdGroupId": 18, "Keyword": "аудио для отдыха", "Bid": 25_000_000}
                    row = {**item, "Id": 19, "Status": "DRAFT", "CampaignId": 765}
                else:
                    # No ad can be created before the exact selected proof.
                    assert observed == desired and auto_bid == "NO" and bid == 25_000_000
                    row = {"Id": 20, "CampaignId": 765, "AdGroupId": 18, "Type": "RESPONSIVE_AD", "State": "OFF",
                           "Status": "DRAFT", "ResponsiveAd": {"Href": item["ResponsiveAd"]["Href"], "AdImages": None,
                           "VideoExtensions": None, "Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}]}}
                stages[name].append(row)
                result = {"AddResults": [{"Id": row["Id"]}]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", provider)
    draft = dict(region_id=47, bid_minor=2500, keyword="аудио для отдыха", title="Метротерапия", text="Спокойный вечер",
                 targeting_profile=direct.PRECISE_SEARCH_PROFILE)
    if case == "network":
        candidate = {"placement": "network", "bid_ceiling_minor": 2500, "weekly_budget_minor": 50000}
        monkeypatch.setattr(direct.YandexCampaigns, "preparation_candidate", lambda *_: candidate)
        monkeypatch.setattr(gateway, "_require_network_origin", lambda *_: None)
        with pytest.raises(direct.CampaignBlocked, match="только к Поиску"):
            gateway.create_campaign_change(action="ad_draft_prepare", campaign_id=765, actor=1,
                                           weekly_budget_minor=50000, ad_draft=draft, reviewed_preparation=candidate)
        assert not calls
        return
    row = _approve(gateway.create_campaign_change(action="ad_draft_prepare", campaign_id=765, actor=1,
                   weekly_budget_minor=50000, ad_draft=draft))
    assert not calls
    assert gateway.preview_campaign_execution(request_id=row["id"], actor=1)["ad_draft"]["targeting_profile"] == direct.PRECISE_SEARCH_PROFILE
    outcome = gateway.execute_campaign_change(request_id=row["id"], actor=1)
    if case in {"category_drift", "foreign_id", "bid_lost", "bid_drift"}:
        assert outcome["status"] == "unknown"
        assert not stages["Ads"]
        assert calls.count(("keywords", "update")) == 1
        assert calls.count(("keywordbids", "set")) == (1 if case.startswith("bid_") else 0)
        return
    assert outcome["status"] == "verified" and outcome["targeting"]["autotargeting"]["settings"] == desired
    expected_writes = [("adgroups", "add"), ("keywords", "add")]
    if case != "already_exact":
        expected_writes += [("keywords", "update"), ("keywordbids", "set")]
    expected_writes += [("ads", "add")]
    assert [c for c in calls if isinstance(c, tuple) and c[1] != "get"] == expected_writes
    if case == "later_drift":
        observed["Categories"]["Broader"] = "YES"
        with pytest.raises(direct.CampaignBlocked, match="профиль"):
            gateway.preview_moderation_candidate(actor=1, campaign_id=765)
    else:
        candidate = gateway.preview_moderation_candidate(actor=1, campaign_id=765)
        assert candidate["snapshot"]["targeting"]["autotargeting"]["search_bid_minor"] == 2500
    assert state["State"] == "OFF"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["matched", "drift", "unreviewed", "new_audience", "foreign_ad", "changed_during_read",
                                 "revoked_during_read", "account_changed", "group", "foreign_actor", "outside_scope",
                                 "pending_moderation", "missing_strategy", "network_observation", "video_changed", "corrupt_receipt", "receipt_changed_during_read"])
async def test_private_current_configuration_review_reads_actual_provider_and_canonical_approval(test_provider, monkeypatch, case):
    from copy import deepcopy
    from handlers import admin_inline
    from services.growth_autopilot import build_provider_configuration_review

    campaign, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    campaign.update(State="OFF", Status="DRAFT", Name="Метротерапия · декабрь")
    copy = {"Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}],
            "Href": "https://metrotherapy.ru/listen", "AdImages": None, "VideoExtensions": None}
    ad = {"Id": 27, "CampaignId": 765, "AdGroupId": 25, "Status": "DRAFT",
          "Type": "RESPONSIVE_AD", "State": "OFF", "ResponsiveAd": copy}
    group = {"Id": 25, "CampaignId": 765, "Type": "UNIFIED_AD_GROUP", "RegionIds": [47],
             "UnifiedAdGroup": {"OfferRetargeting": "NO"}}
    phrase = {"Id": 56, "AdGroupId": 25, "CampaignId": 765, "Status": "DRAFT",
              "Keyword": "аудио для отдыха", "Bid": 25_000_000}
    categories = direct.precise_search_settings()
    audience = []
    old_http = direct.requests.post
    audit = False
    reads = 0

    def provider(url, *, json, **kwargs):
        nonlocal reads
        if url.endswith("/reports"):
            assert not audit
            return old_http(url, json=json, **kwargs)
        method = json["method"]
        if audit:
            assert method == "get", "observation must never mutate the provider"
        if url.endswith("/campaigns"):
            return old_http(url, json=json, **kwargs)
        calls.append((url.rsplit("/", 1)[-1], method))
        if url.endswith("/adgroups"):
            assert method == "get"
            result = {"AdGroups": [deepcopy(group)]}
        elif url.endswith("/keywords"):
            assert method == "get"
            rows = _search_keyword_rows(phrase)
            rows[1]["AutotargetingSettings"] = deepcopy(categories)
            result = {"Keywords": rows}
        elif url.endswith("/audiencetargets"):
            assert method == "get"
            result = {"AudienceTargets": deepcopy(audience)}
        elif method == "moderate":
            assert json["params"]["SelectionCriteria"]["Ids"] == [27]
            ad["Status"] = "MODERATION"
            result = {"ModerateResults": [{"Id": 27}]}
        else:
            assert url.endswith("/ads") and method == "get"
            if audit:
                reads += 1
                if case == "changed_during_read" and reads == 2:
                    copy["Texts"] = [{"Text": "Другой текст во время чтения"}]
                if case == "revoked_during_read":
                    monkeypatch.setattr("services.admin.is_superadmin", lambda _: False)
                if case == "account_changed":
                    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "other-account")
                if case == "receipt_changed_during_read":
                    with gateway.db() as conn:
                        conn.execute("UPDATE growth_apply_executions SET evidence_json='{}' WHERE request_id=?", (row["id"],))
            result = {"Ads": [deepcopy(ad)]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", provider)
    if case not in {"unreviewed", "network_observation"}:
        row = _approve(gateway.create_campaign_change(action="campaign_launch", campaign_id=765, actor=1,
                   ad_id=27, weekly_budget_minor=50000, previous_weekly_minor=50000))
        assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "verified"
        assert calls.count(("ads", "moderate")) == 1
    audit = True
    campaign.update(State="ON", Status="ACCEPTED")
    ad.update(State="ON", Status="ACCEPTED")
    phrase["Status"] = "ACCEPTED"
    if case == "drift":
        categories["Categories"]["Broader"] = "YES"
        copy["Texts"] = [{"Text": "Вечер дома"}]
        group["RegionIds"] = [48]
        campaign["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] = 600_000_000
    elif case == "new_audience":
        audience.append({"Id": 8, "AdGroupId": 25, "CampaignId": 765, "RetargetingListId": 19, "State": "ON"})
    elif case == "foreign_ad":
        ad["CampaignId"] = 999
    elif case == "pending_moderation":
        campaign["Status"] = ad["Status"] = "MODERATION"
    elif case == "missing_strategy":
        campaign["UnifiedCampaign"]["PackageBiddingStrategy"] = {"Id": 42}
    elif case == "network_observation":
        campaign["UnifiedCampaign"].update(direct.YandexCampaigns._bidding_strategy(50000, placement="network", bid_ceiling_minor=2500))
        copy["VideoExtensions"] = {"Items": [{"CreativeId": 543, "Status": "ACCEPTED"}]}
    elif case == "video_changed":
        copy["VideoExtensions"] = {"Items": [{"CreativeId": 543, "Status": "NEW"}]}
    if case == "corrupt_receipt":
        import json
        with gateway.db() as conn:
            saved = json.loads(row["payload_json"])
            saved["account"] = "foreign-account"
            conn.execute("UPDATE growth_apply_requests SET payload_json=? WHERE id=?", (json.dumps(saved), row["id"]))
    before = gateway.apply_gateway_snapshot()
    calls.clear()
    edit, report, answer = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit", edit)
    monkeypatch.setattr(growth_autopilot, "safe_edit_report", report)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    ctx = AdminCtx(uid=3, roles=set(), staff_kb=None, is_superadmin=True, allowed_perms=None)
    monkeypatch.setattr(admin_inline, "_load_admin_ctx", lambda uid: ctx)
    button = next(b for row in growth_autopilot._kb("week").inline_keyboard for b in row if "list:config" in b.callback_data)
    cb = SimpleNamespace(data=button.callback_data, from_user=SimpleNamespace(id=3),
                         message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    if case == "group":
        cb.message.chat.type = "group"
    elif case == "foreign_actor":
        cb.from_user.id = 4
    elif case == "outside_scope":
        cb.data = "admin:growth:autopilot:direct:config:999"
    await growth_autopilot.run(cb, None, ctx, None)
    if case in {"group", "foreign_actor"}:
        assert not calls and answer.await_count == 1 and not report.await_count
        return
    if case != "outside_scope":
        buttons = edit.await_args.kwargs["reply_markup"].inline_keyboard
        assert all(len(b.callback_data.encode()) <= 64 for row in buttons for b in row)
        cb.data = next(b.callback_data for row in buttons for b in row if "#765" in b.text)
        await growth_autopilot.run(cb, None, ctx, None)
    rendered = report.await_args.args[1]
    if case in {"matched", "drift", "unreviewed", "network_observation", "video_changed", "corrupt_receipt"}:
        assert "текущая конфигурация #765" in rendered and "Ничего не изменено" in rendered
        assert "аудио для отдыха" in rendered and "Дополнительные сегменты: не обнаружены" in rendered
        assert "unused-fixture" not in rendered and "test-agency" not in rendered
        assert reads == 2
        if case == "matched":
            assert "совпали с сохранённой заявкой" in rendered
        elif case == "drift":
            assert "регион, автотаргетинг/сегменты, текст, недельный лимит" in rendered
            assert "широкие" in rendered and "Вечер дома" in rendered
        elif case == "video_changed":
            assert "Отличается от сохранённой заявки: видео" in rendered
            assert "приём не подтверждён" in rendered
        else:
            assert "Совпадение не доказано" in rendered
            if case == "network_observation":
                assert "РСЯ (без Поиска и Карт)" in rendered and "Видео: принято" in rendered
    else:
        assert "Сверка не подтверждена" in rendered and "Заголовок:" not in rendered
        if case == "outside_scope":
            assert not calls
    assert all(call == "get" or call[1] == "get" for call in calls)
    if case != "receipt_changed_during_read":
        assert gateway.apply_gateway_snapshot() == before
    if case == "matched":
        # The same adapter still refuses direct writes to the running campaign.
        with pytest.raises(direct.CampaignBlocked):
            direct.YandexCampaigns.from_env().moderation_snapshot(765, 27, 50000)
        assert "совпали" in build_provider_configuration_review(staff_id=3, campaign_id=765)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["io", "sqlite", "runtime", "malformed"])
async def test_current_configuration_review_ui_hides_internal_read_errors(monkeypatch, kind):
    import sqlite3
    from services import growth_autopilot as service

    errors = {"io": OSError("private diagnostics"), "sqlite": sqlite3.Error("private diagnostics"),
              "runtime": RuntimeError("private diagnostics")}

    def fail(**_):
        raise errors[kind]

    monkeypatch.setattr(service, "build_provider_configuration_review", fail)
    editor = AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit_report", editor)
    data = "admin:growth:autopilot:direct:config:765" if kind != "malformed" else "admin:growth:autopilot:direct:list:config:-1"
    cb = SimpleNamespace(data=data, from_user=SimpleNamespace(id=3), message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    assert await growth_autopilot.run(cb, None, SimpleNamespace(uid=3), None)
    text = editor.await_args.args[1]
    assert "Никаких изменений" in text and "private diagnostics" not in text and "Заголовок:" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["journey", "material_drift", "status_race", "revoked", "receipt_race", "foreign_cabinet",
                                  "unexecuted", "pagination", "group", "foreign_actor", "read_error", "draft_replaced", "corrupt_receipt"])
async def test_moderation_history_followup_is_exact_private_and_never_resubmits(test_provider, monkeypatch, case):
    from copy import deepcopy
    import json as jsonlib

    campaign, calls = test_provider
    monkeypatch.setenv("GROWTH_APPLY_ALLOW_CAMPAIGN_LAUNCH", "true")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL", "https://metrotherapy.ru/listen")
    campaign.update(State="OFF", Status="DRAFT", Name="Метротерапия · декабрь")
    responsive = {"Titles": [{"Title": "Метротерапия"}], "Texts": [{"Text": "Спокойный вечер"}],
                  "Href": "https://metrotherapy.ru/listen", "AdImages": None, "VideoExtensions": None}
    ad = {"Id": 27, "CampaignId": 765, "AdGroupId": 25, "Status": "DRAFT",
          "Type": "RESPONSIVE_AD", "State": "OFF", "ResponsiveAd": responsive}
    group = {"Id": 25, "CampaignId": 765, "Type": "UNIFIED_AD_GROUP", "RegionIds": [47],
             "UnifiedAdGroup": {"OfferRetargeting": "NO"}}
    phrase = {"Id": 56, "AdGroupId": 25, "CampaignId": 765, "Status": "DRAFT",
              "Keyword": "аудио для отдыха", "Bid": 25_000_000}
    old_http = direct.requests.post
    observing = False
    reads = 0

    def provider(url, *, json, **kwargs):
        nonlocal reads
        if url.endswith("/reports"):
            assert not observing
            return old_http(url, json=json, **kwargs)
        method = json["method"]
        if observing:
            assert method == "get"
            if case == "read_error":
                raise requests.Timeout("private provider diagnostic")
        if url.endswith("/campaigns"):
            if observing:
                reads += 1
                if case == "status_race" and reads == 2:
                    campaign["Status"] = ad["Status"] = "REJECTED"
                if case == "revoked":
                    monkeypatch.setattr("services.admin.is_superadmin", lambda _: False)
                if case == "receipt_race":
                    with gateway.db() as conn:
                        conn.execute("UPDATE growth_apply_executions SET evidence_json='{}' WHERE request_id=?", (request_id,))
            return old_http(url, json=json, **kwargs)
        resource = url.rsplit("/", 1)[-1]
        calls.append((resource, method))
        if resource == "adgroups":
            assert method == "get"
            result = {"AdGroups": [deepcopy(group)]}
        elif resource == "keywords":
            assert method == "get"
            result = {"Keywords": _search_keyword_rows(phrase)}
        elif resource == "audiencetargets":
            assert method == "get"
            result = {"AudienceTargets": []}
        elif method == "moderate":
            assert json["params"]["SelectionCriteria"]["Ids"] == [27]
            ad["Status"] = "MODERATION"
            result = {"ModerateResults": [{"Id": 27}]}
        else:
            assert resource == "ads" and method == "get"
            result = {"Ads": [deepcopy(ad)]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    monkeypatch.setattr(direct.requests, "post", provider)
    row = _approve(gateway.create_campaign_change(action="campaign_launch", campaign_id=765, actor=1,
                   ad_id=27, weekly_budget_minor=50000, previous_weekly_minor=50000))
    request_id = row["id"]
    if case != "unexecuted":
        assert gateway.execute_campaign_change(request_id=request_id, actor=1)["status"] == "verified"
        assert calls.count(("ads", "moderate")) == 1
    observing = True
    campaign["Status"] = "MODERATION"
    calls.clear()
    if case == "material_drift":
        responsive["Texts"] = [{"Text": "Другой текст"}]
    elif case == "draft_replaced":
        campaign["Status"] = ad["Status"] = "DRAFT"
    elif case == "corrupt_receipt":
        with gateway.db() as conn:
            conn.execute("UPDATE growth_apply_executions SET evidence_json='{}' WHERE request_id=?", (request_id,))

    def receipt():
        with gateway.db() as conn:
            exists = conn.execute("SELECT evidence_json,status FROM growth_apply_executions WHERE request_id=?", (request_id,)).fetchone()
            return dict(exists) if exists else None

    def observations():
        with gateway.db() as conn:
            return [jsonlib.loads(r["details_json"]) for r in conn.execute(
                "SELECT details_json FROM growth_apply_audit WHERE request_id=? AND event_type='moderation_observed' ORDER BY id", (request_id,)).fetchall()]

    original_receipt = receipt()
    if case == "pagination":
        # Synthetic prior approvals with the same exact receipt, plus an
        # unrelated cabinet entry; no more provider writes during listing.
        with gateway.db() as conn:
            for i in range(10):
                conn.execute("""INSERT INTO growth_apply_requests (request_key,action_type,target_platform,target_ref,payload_json,policy_json,status,requested_by,requested_at)
                                SELECT ?,action_type,target_platform,target_ref,payload_json,policy_json,status,requested_by,requested_at
                                FROM growth_apply_requests WHERE id=?""", (f"synthetic-history-{i}", request_id))
                historical = conn.execute("SELECT id FROM growth_apply_requests WHERE request_key=?", (f"synthetic-history-{i}",)).fetchone()["id"]
                conn.execute("""INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,evidence_json,claimed_at,finished_at)
                                SELECT ?,executor_id,?,status,evidence_json,claimed_at,finished_at FROM growth_apply_executions WHERE request_id=?""",
                             (historical, "yandex_direct:foreign-account:765" if i == 9 else "yandex_direct:test-agency:765", request_id))
    report, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit_report", report)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    ctx = AdminCtx(uid=3, roles=set(), staff_kb=None, is_superadmin=True, allowed_perms=None)
    cb = SimpleNamespace(data="", from_user=SimpleNamespace(id=3), message=SimpleNamespace(chat=SimpleNamespace(type="private")))

    def button(label):
        return next(b.callback_data for buttons in report.await_args.kwargs["reply_markup"].inline_keyboard
                    for b in buttons if b.text.startswith(label))

    async def click(data):
        cb.data = data
        acknowledgements = answer.await_count
        assert await growth_autopilot.run(cb, None, ctx, None)
        assert answer.await_count == acknowledgements + 1
        if report.await_count:
            assert all(len(b.callback_data.encode()) <= 64 for buttons in report.await_args.kwargs["reply_markup"].inline_keyboard for b in buttons)

    menu = next(b.callback_data for buttons in growth_autopilot._kb("week").inline_keyboard for b in buttons if "История модерации" in b.text)
    if case == "group":
        cb.message.chat.type = "group"
    elif case == "foreign_actor":
        cb.from_user.id = 4
    await click(menu)
    if case in {"group", "foreign_actor"}:
        assert answer.await_count == 1 and not report.await_count and not calls and not observations()
        return
    await click(button("Кампания #765"))
    assert not calls and "Сохранённые ответы, не текущие статусы" in report.await_args.args[1]
    if case == "pagination":
        first = [b.callback_data for buttons in report.await_args.kwargs["reply_markup"].inline_keyboard for b in buttons if ":mr:" in b.callback_data]
        assert len(first) == 8 and f"admin:growth:autopilot:mr:{request_id}" not in first
        await click(button("Далее"))
        second = [b.callback_data for buttons in report.await_args.kwargs["reply_markup"].inline_keyboard for b in buttons if ":mr:" in b.callback_data]
        assert len(second) == 2 and f"admin:growth:autopilot:mr:{request_id}" in second and not set(first) & set(second)
        assert not calls and not observations()
        return
    if case == "corrupt_receipt":
        assert "доказательство неполное" in report.await_args.args[1]
        assert not any(":mr:" in b.callback_data for buttons in report.await_args.kwargs["reply_markup"].inline_keyboard for b in buttons)
        await click(f"admin:growth:autopilot:mr:{request_id}")
    elif case == "unexecuted":
        assert "Подтверждённых заявок на этой странице нет" in report.await_args.args[1]
        await click(f"admin:growth:autopilot:mr:{request_id}")
    else:
        assert "первоначально На модерации" in report.await_args.args[1]
        verify_button = button("Проверить в Директе")
        if case == "foreign_cabinet":
            monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN", "other-account")
        await click(verify_button)
    text = report.await_args.args[1]
    if case != "journey":
        assert "Исходная заявка и квитанция не изменены" not in text and not observations()
        assert "private provider diagnostic" not in text and ("Повторной отправки" in text or "повторно" in text)
        if case in {"foreign_cabinet", "unexecuted", "corrupt_receipt"}:
            assert not calls
        if case != "receipt_race":
            assert receipt() == original_receipt
        return
    assert "Сейчас: На модерации" in text and "Дождитесь решения" in text
    assert observations()[0]["moderation"] == "MODERATION"
    await click(button("К истории кампании"))
    assert "Последняя запись: На модерации" in report.await_args.args[1]
    campaign["Status"] = ad["Status"] = "REJECTED"
    await click(button("Проверить в Директе"))
    assert "Сейчас: Отклонено" in report.await_args.args[1] and "Проверьте причины отклонения" in report.await_args.args[1]
    campaign.update(State="ON", Status="ACCEPTED")
    ad.update(State="ON", Status="ACCEPTED")
    phrase["Status"] = "ACCEPTED"
    campaign["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] = 600_000_000
    await click(button("Обновить проверку"))
    assert "Сейчас: Принято" in report.await_args.args[1] and "Лимит отличается" in report.await_args.args[1]
    assert "не доказывает фактические показы" in report.await_args.args[1]
    assert [sample["moderation"] for sample in observations()] == ["MODERATION", "REJECTED", "ACCEPTED"]
    assert all(sample["ad_id"] == 27 and sample["campaign_id"] == 765 for sample in observations())
    assert receipt() == original_receipt and len(calls) == 30
    await click(button("К истории кампании"))
    assert "первоначально На модерации" in report.await_args.args[1] and "Последняя запись: Принято" in report.await_args.args[1]
    assert len(calls) == 30


def test_moderation_history_selection_and_keyset_callback_bounds(test_provider, monkeypatch):
    from services.db import db

    _, calls = test_provider
    monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS", ",".join(str(i) for i in range(1, 11)))
    assert gateway.moderation_history_campaigns(staff_id=3) == (list(range(1, 9)), True)
    assert gateway.moderation_history_campaigns(staff_id=3, offset=8) == ([9, 10], False)
    assert not calls
    with pytest.raises(direct.CampaignBlocked):
        gateway.moderation_history_campaigns(staff_id=3, offset=3)
    with pytest.raises(direct.CampaignBlocked):
        gateway.moderation_history_page(staff_id=3, campaign_id=1, before_id=-1)
    assert len(growth_autopilot._moderation_page_button("Далее", "999999999999999999:999999999999999999").callback_data.encode()) == 64
    with db() as conn:
        names = {row["name"] for row in conn.execute("PRAGMA index_list('growth_apply_executions')").fetchall()}
        assert "idx_growth_apply_verified_target" in names
        names = {row["name"] for row in conn.execute("PRAGMA index_list('growth_apply_audit')").fetchall()}
        assert "idx_growth_apply_audit_request_event" in names


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["io", "sqlite", "runtime", "malformed"])
async def test_moderation_history_ui_reports_read_failure_without_internal_details(monkeypatch, kind):
    import sqlite3

    errors = {"io": OSError("private diagnostics"), "sqlite": sqlite3.Error("private diagnostics"),
              "runtime": RuntimeError("private diagnostics")}

    def fail(**_):
        raise errors[kind]

    monkeypatch.setattr(gateway, "moderation_history_page", fail)
    editor, answer = AsyncMock(), AsyncMock()
    monkeypatch.setattr(growth_autopilot, "safe_edit_report", editor)
    monkeypatch.setattr(growth_autopilot, "safe_answer_callback", answer)
    data = "admin:growth:autopilot:mod:765:0" if kind != "malformed" else "admin:growth:autopilot:mod:765:-1"
    cb = SimpleNamespace(data=data, from_user=SimpleNamespace(id=3), message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    assert await growth_autopilot.run(cb, None, SimpleNamespace(uid=3), None)
    assert answer.await_count == 1
    text = editor.await_args.args[1]
    assert ("Повторной отправки не было" in text or "повторно" in text) and "private diagnostics" not in text


def test_budget_reserved_before_dispatch_unknown_retained_and_reconciled(test_provider, monkeypatch):
    state, calls = test_provider
    state["State"] = "SUSPENDED"
    monkeypatch.setenv("GROWTH_MONTHLY_BUDGET_MINOR", "10000000")
    monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "1000000")
    row = _approve(gateway.create_campaign_change(
        action="budget_change", campaign_id=765, actor=1,
        previous_weekly_minor=50000, weekly_budget_minor=60000))
    original = direct.requests.post

    def lose_ack_after_update(*args, **kwargs):
        if kwargs["json"].get("method") == "update":
            with gateway.db() as conn:
                reserve = conn.execute(
                    "SELECT b.scope,b.day_required_minor,b.month_required_minor,e.status "
                    "FROM growth_budget_reservations b JOIN growth_apply_executions e ON b.request_id=e.request_id "
                    "WHERE b.request_id=?", (row["id"],)).fetchone()
                assert reserve is not None and reserve["scope"] == "global"
                assert reserve["day_required_minor"] == 73200 and reserve["month_required_minor"] >= 73200
                assert reserve["status"] == "claimed"
            original(*args, **kwargs)
            raise requests.Timeout
        return original(*args, **kwargs)

    monkeypatch.setattr(direct.requests, "post", lose_ack_after_update)
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "unknown"
    with gateway.db() as conn:
        receipt = conn.execute("SELECT b.request_id,e.status FROM growth_budget_reservations b JOIN growth_apply_executions e "
                               "ON e.request_id=b.request_id WHERE b.request_id=?", (row["id"],)).fetchone()
        assert tuple(receipt) == (row["id"], "unknown")
    assert calls.count("update") == 1
    result = gateway.reconcile_campaign_change(request_id=row["id"], actor=1)
    assert result["weekly_budget_minor"] == 60000 and result["observed_only"] is True
    assert calls.count("update") == 1
    with gateway.db() as conn:
        assert conn.execute("SELECT status FROM growth_apply_executions WHERE request_id=?", (row["id"],)).fetchone()[0] == "verified"
        assert conn.execute("SELECT COUNT(*) FROM growth_budget_reservations WHERE request_id=?", (row["id"],)).fetchone()[0] == 1


@pytest.mark.parametrize("failure", ["reserve_denied", "limits_changed_after_reserve"])
def test_budget_reservation_failure_before_write_never_dispatches(test_provider, monkeypatch, failure):
    from services.growth_budget_reservations import BudgetAdmissionBlocked

    state, calls = test_provider
    state["State"] = "SUSPENDED"
    monkeypatch.setenv("GROWTH_MONTHLY_BUDGET_MINOR", "10000000")
    monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "1000000")
    row = _approve(gateway.create_campaign_change(
        action="budget_change", campaign_id=765, actor=1,
        previous_weekly_minor=50000, weekly_budget_minor=60000))
    original = gateway.reserve_execution
    def reserve(**kwargs):
        if failure == "reserve_denied":
            raise BudgetAdmissionBlocked("synthetic blocked")
        original(**kwargs)
        monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "1")
    monkeypatch.setattr(gateway, "reserve_execution", reserve)
    result = gateway.execute_campaign_change(request_id=row["id"], actor=1)
    assert result["status"] == "blocked" and "update" not in calls
    assert state["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] == 500_000_000
    with gateway.db() as conn:
        recorded = conn.execute("SELECT COUNT(*) FROM growth_budget_reservations WHERE request_id=?", (row["id"],)).fetchone()[0]
        assert recorded == int(failure == "limits_changed_after_reserve")


def test_budget_accepted_but_malformed_readback_retains_money_reserve(test_provider, monkeypatch):
    state, calls = test_provider
    state["State"] = "SUSPENDED"
    monkeypatch.setenv("GROWTH_MONTHLY_BUDGET_MINOR", "10000000")
    monkeypatch.setenv("GROWTH_DAILY_BUDGET_MINOR", "1000000")
    row = _approve(gateway.create_campaign_change(
        action="budget_change", campaign_id=765, actor=1,
        previous_weekly_minor=50000, weekly_budget_minor=60000))
    original = direct.requests.post
    original_binding = direct.YandexCampaigns._placement_binding
    def malformed_readback(cls, current):
        if "update" in calls:
            raise direct.CampaignBlocked("synthetic strategy incomplete")
        return original_binding(current)
    monkeypatch.setattr(direct.YandexCampaigns, "_placement_binding", classmethod(malformed_readback))
    # Provider acknowledged the update, but strategy reconciliation cannot
    # prove it. Do not mistake the readback parse rejection for a rejected write.
    assert gateway.execute_campaign_change(request_id=row["id"], actor=1)["status"] == "unknown"
    assert calls.count("update") == 1
    with gateway.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_budget_reservations WHERE request_id=?", (row["id"],)).fetchone()[0] == 1
    monkeypatch.setattr(direct.YandexCampaigns, "_placement_binding", classmethod(original_binding.__func__))
    monkeypatch.setattr(direct.requests, "post", original)
    assert gateway.reconcile_campaign_change(request_id=row["id"], actor=1)["observed_only"] is True
    assert calls.count("update") == 1


def test_dynamic_weekly_budget_applies_before_direct_write(test_provider, monkeypatch):
    from services import growth_budget_reservations as budget
    from services.migrations.growth_budget_weekly_v2 import apply as migrate_weekly
    from services.migrations.growth_budget_limits_v3 import apply as migrate_limits
    from services.migrations.growth_budget_observation_identity_v1 import apply as migrate_identity

    state, calls = test_provider
    state['State'] = 'SUSPENDED'
    with gateway.db() as conn:
        migrate_weekly(conn)
        migrate_identity(conn)
        migrate_limits(conn)
    monkeypatch.setattr(budget, 'db', gateway.db)
    monkeypatch.delenv('GROWTH_MONTHLY_BUDGET_MINOR', raising=False)
    monkeypatch.delenv('GROWTH_DAILY_BUDGET_MINOR', raising=False)
    monkeypatch.delenv('GROWTH_YANDEX_MONTHLY_MONITOR_MINOR', raising=False)
    assert gateway._required_monthly_threshold('budget_change', {'previous_weekly_minor': 50000, 'weekly_budget_minor': 60000}, '') == 3000000
    row = _approve(gateway.create_campaign_change(action='budget_change', campaign_id=765, actor=1,
                                                    previous_weekly_minor=50000, weekly_budget_minor=60000))
    budget.change_budget_policy(expected_version=1, actor_id=3, weekly_limit_minor=50000)
    assert gateway.execute_campaign_change(request_id=row['id'], actor=1)['status'] == 'blocked'
    assert 'update' not in calls
    with pytest.raises(direct.CampaignBlocked, match='превышает разрешённый лимит'):
        gateway.create_campaign_change(action='budget_change', campaign_id=765, actor=1,
                                       previous_weekly_minor=50000, weekly_budget_minor=60000)
    assert 'update' not in calls
    budget.change_budget_policy(expected_version=2, actor_id=3, weekly_limit_minor=500000)
    row = _approve(gateway.create_campaign_change(action='budget_change', campaign_id=765, actor=1,
                                                    previous_weekly_minor=50000, weekly_budget_minor=60000))
    assert gateway.execute_campaign_change(request_id=row['id'], actor=1)['status'] == 'verified'
    assert calls.count('update') == 1
    with gateway.db() as conn:
        receipt = conn.execute('SELECT policy_version,week_spent_minor,week_commitments_minor,week_required_minor FROM growth_budget_reservations WHERE request_id=?', (row['id'],)).fetchone()
        assert tuple(receipt) == (3,0,73200,73200)


@pytest.mark.parametrize("kind", ["ok", "missing", "duplicate", "foreign", "unknown", "limited"])
def test_emergency_pause_inventory_requires_every_allowlisted_state(monkeypatch, kind):
    adapter = direct.YandexCampaigns("fixture", "account", frozenset({101, 102}), 100000)
    rows = [{"Id":101, "Name":"A", "State":"ON"}, {"Id":102, "Name":"B", "State":"SUSPENDED"}]
    if kind == "missing":
        rows.pop()
    elif kind == "duplicate":
        rows[1] = dict(rows[0])
    elif kind == "foreign":
        rows[1]["Id"] = 999
    elif kind == "unknown":
        rows[1]["State"] = "UNKNOWN"
    calls = []
    def read(_self, method, params, **kwargs):
        calls.append((method, params))
        return {"Campaigns": rows, **({"LimitedBy": 2} if kind == "limited" else {})}
    monkeypatch.setattr(direct.YandexCampaigns, "_call", read)
    if kind == "ok":
        assert adapter.active_pause_candidates() == [{"account":"fixture", "campaign_id":101, "name":"A"}]
    else:
        with pytest.raises(direct.CampaignUnconfirmed):
            adapter.active_pause_candidates()
    assert calls == [("get", {"SelectionCriteria":{"Ids":[101,102]}, "FieldNames":["Id","Name","State"]})]


def test_emergency_pause_plan_creates_actual_guarded_request_without_provider_write(test_provider, monkeypatch):
    from config.settings import settings
    from services import admin_growth_budget_ui as budget, growth_budget_reservations as owner
    campaign, calls = test_provider
    campaign["Name"] = "Разрешённая кампания"
    from services.migrations.growth_budget_weekly_v2 import apply as migrate_weekly
    from services.migrations.growth_budget_limits_v3 import apply as migrate_limits
    from services.migrations.growth_budget_observation_identity_v1 import apply as migrate_identity
    with gateway.db() as conn:
        migrate_weekly(conn)
        migrate_identity(conn)
        migrate_limits(conn)
    monkeypatch.setattr(owner, "db", gateway.db)
    monkeypatch.setattr(settings, "BOT_TOKEN", "synthetic-budget-pause-confirmation")
    # The fixture makes 3 the platform superadmin, 2 the independent reviewer.
    _, stop = budget.make_preview(3, "telegram", action="stop")
    budget.confirm(3, "telegram", stop)
    _, token = budget.make_preview(3, "telegram", action="pauseall")
    assert gateway.apply_gateway_snapshot()["latest"] == []
    result = budget.confirm(3, "telegram", token)
    [row] = gateway.apply_gateway_snapshot()["latest"]
    assert row["status"] == "pending_review" and row["action_type"] == "campaign_pause"
    assert result["pause_requests"] == [(765, row["id"], "pending_review")]
    assert campaign["State"] == "ON" and all(method == "get" for method in calls)
    assert budget.confirm(3, "telegram", token) == result
    assert len(gateway.apply_gateway_snapshot()["latest"]) == 1
    assert "suspend" not in calls


@pytest.mark.parametrize("kind", ["day","provider","campaign","product"])
def test_scoped_budget_owner_prevents_real_gateway_provider_write(test_provider, monkeypatch, kind):
    from services import growth_budget_reservations as budget
    from services.migrations.growth_budget_weekly_v2 import apply as migrate_weekly
    from services.migrations.growth_budget_limits_v3 import apply as migrate_limits
    from services.migrations.growth_budget_observation_identity_v1 import apply as migrate_identity

    state, calls = test_provider
    state["State"]="SUSPENDED"
    with gateway.db() as conn:
        migrate_weekly(conn)
        migrate_identity(conn)
        migrate_limits(conn)
    monkeypatch.setattr(budget,"db",gateway.db)
    monkeypatch.delenv("GROWTH_MONTHLY_BUDGET_MINOR", raising=False)
    monkeypatch.delenv("GROWTH_DAILY_BUDGET_MINOR", raising=False)
    monkeypatch.delenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", raising=False)
    account=direct.YandexCampaigns.from_env().account
    key={"day":"day","provider":"provider:yandex_direct",
         "campaign":"campaign:yandex_direct:"+budget.account_digest(account)+":765",
         "product":"product:audio"}[kind]
    row=_approve(gateway.create_campaign_change(action="budget_change",campaign_id=765,actor=1,
                                                previous_weekly_minor=50000,weekly_budget_minor=60000))
    budget.change_budget_limit(expected_version=1,actor_id=3,selector=key,limit_minor=73199)
    assert gateway.execute_campaign_change(request_id=row["id"],actor=1)["status"]=="blocked"
    assert "update" not in calls
    budget.change_budget_limit(expected_version=2,actor_id=3,selector=key,limit_minor=None if kind=="product" else 73200)
    row=_approve(gateway.create_campaign_change(action="budget_change",campaign_id=765,actor=1,
                                                previous_weekly_minor=50000,weekly_budget_minor=60000))
    assert gateway.execute_campaign_change(request_id=row["id"],actor=1)["status"]=="verified"
    assert calls.count("update")==1
    assert budget.current_budget_policy().weekly_limit_minor==500000
