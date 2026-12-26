"""Actual guarded SQLite approval/claim; only synthetic provider requests."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

from services import admin, growth_apply_gateway as gateway, growth_apply_review as review
from services.growth_goal_mapping import desired_site_goals, SITE_GOALS
from services.migrations.growth_apply_execution_v1 import apply
from services.growth_yandex_metrika import MetrikaBlocked
from test_growth_apply_review import _fake_db, _prepare, _patch_db


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    path = tmp_path / "guarded.db"
    _prepare(path)
    with _fake_db(path) as conn:
        apply(conn)
    _patch_db(monkeypatch, path)
    roles = {1, 2}
    monkeypatch.setattr(admin, "is_superadmin", lambda uid: uid in roles)
    monkeypatch.setattr(review, "is_superadmin", lambda uid: uid in roles)
    for k, v in {"GROWTH_METRIKA_ENABLED": "1", "GROWTH_METRIKA_COUNTER_ID": "123",
                 "GROWTH_METRIKA_GOAL_WRITES_ENABLED": "1", "GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED": "0", "GROWTH_APPLY_KILL_SWITCH": "0",
                 "GROWTH_GLOBAL_KILL_SWITCH": "0", "GROWTH_EXECUTION_MODE": "approval_required",
                 "GROWTH_APPLY_REQUIRE_DISTINCT_APPROVER": "0"}.items():
        monkeypatch.setenv(k, v)
    token = tmp_path / "oauth.json"
    token.write_text(json.dumps({"access_token": "fixture", "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
                                 "scope": "metrika:read metrika:write", "token_type": "bearer"}))
    token.chmod(0o600)
    monkeypatch.setenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE", str(token))
    env = SimpleNamespace(goals=[], posts=[], reads=[], permission="own", mode="ok", roles=roles, token=token)
    def reply(body):
        return SimpleNamespace(status_code=200, json=lambda: body)
    def get(url, **kwargs):
        env.reads.append(url)
        assert not kwargs["allow_redirects"]
        if url.endswith("/goals"):
            assert kwargs["params"]["useDeleted"] == "true"
            return reply({"goals": list(env.goals)})
        return reply({"counter": {"id": 123, "status": "Active", "permission": env.permission}})
    def post(url, **kwargs):
        assert url.endswith("/123/goals") and not kwargs["allow_redirects"]
        body = kwargs["json"]
        assert set(body) == {"goal"} and body["goal"] in desired_site_goals()
        env.posts.append(body)
        goal = {"id": len(env.posts), "status": "Active", **body["goal"]}
        if env.mode != "lost_no_effect":
            env.goals.append(goal)
        if env.mode.startswith("lost"):
            raise requests.Timeout("private fixture")
        if env.mode == "revoked":
            env.roles.remove(2)
        return reply({"goal": goal})
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    return env


def approved(code):
    req = gateway.create_metrika_goal_request(actor=1, counter_id=123, code=code)
    with pytest.raises(ValueError):
        review.prepare_review_confirmation(request_id=req["id"], decision="approve", admin_id=1)
    confirmation = review.prepare_review_confirmation(request_id=req["id"], decision="approve", admin_id=2)
    review.consume_review_confirmation(token=confirmation["token"], admin_id=2)
    return req["id"]


def test_all_six_exact_and_replay(scenario):
    assert set(gateway.preview_metrika_goal_setup(actor=1)["goals"]) == set(SITE_GOALS)
    for code in SITE_GOALS:
        id_ = approved(code)
        assert review.review_request_preview(request_id=id_, admin_id=2)["can_execute_metrika"]
        assert gateway.execute_metrika_goal(request_id=id_, actor=2)["independent_readback"]
        with pytest.raises(MetrikaBlocked):
            gateway.execute_metrika_goal(request_id=id_, actor=2)
    assert len(scenario.posts) == 6
    assert all(x["status"] == "verified" for x in gateway.preview_metrika_goal_setup(actor=1)["goals"].values())


@pytest.mark.parametrize("mode", ["lost_response", "lost_no_effect", "revoked"])
def test_unknown_no_retry_and_read_only_recovery(scenario, mode):
    id_ = approved(SITE_GOALS[0])
    scenario.mode = mode
    result = gateway.execute_metrika_goal(request_id=id_, actor=2)
    assert result["status"] == "unknown" and result["dispatch_recorded"]
    if mode == "revoked":
        with pytest.raises(PermissionError):
            gateway.reconcile_metrika_goal_execution(request_id=id_, actor=2)
        scenario.roles.add(2)
    with pytest.raises(MetrikaBlocked):
        gateway.execute_metrika_goal(request_id=id_, actor=2)
    scenario.roles.remove(1)
    assert not review.review_request_preview(request_id=id_, admin_id=2)["can_reconcile_metrika"]
    scenario.roles.add(1)
    assert review.review_request_preview(request_id=id_, admin_id=2)["can_reconcile_metrika"]
    assert gateway.reconcile_metrika_goal_execution(request_id=id_, actor=2)["status"] == ("unknown" if mode == "lost_no_effect" else "verified")
    assert len(scenario.posts) == 1


@pytest.mark.parametrize("cause", ["counter", "revoked", "permission", "expiry", "scope", "conflict"])
def test_block_before_post(scenario, monkeypatch, cause):
    id_ = approved(SITE_GOALS[0])
    if cause == "counter":
        monkeypatch.setenv("GROWTH_METRIKA_COUNTER_ID", "124")
    elif cause == "revoked":
        scenario.roles.remove(1)
    elif cause == "permission":
        scenario.permission = "edit"
    elif cause in ("expiry", "scope"):
        value = json.loads(scenario.token.read_text())
        if cause == "expiry":
            value.pop("expires_at")
        else:
            value["scope"] = "metrika:read"
        scenario.token.write_text(json.dumps(value))
    elif cause == "conflict":
        scenario.goals.append({"id": 50, "status": "Deleted", **desired_site_goals()[0]})
    try:
        assert gateway.execute_metrika_goal(request_id=id_, actor=2)["status"] == "blocked"
    except (MetrikaBlocked, PermissionError):
        pass
    assert not scenario.posts


@pytest.mark.asyncio
async def test_real_private_admin_path_and_nonce(scenario, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from aiogram.types import Message
    from handlers import admin_metrika_goals as ui
    from handlers.admin_reports import growth_autopilot
    from handlers.admin_inline_common import AdminCtx

    edit = AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    memory = {}

    async def update(data):
        memory.update(data)

    state = SimpleNamespace(update_data=update, get_data=AsyncMock(side_effect=lambda: dict(memory)))
    msg = MagicMock(spec=Message)
    msg.chat = SimpleNamespace(type="private")
    msg.message_id = 11

    def ctx(uid):
        return AdminCtx(uid=uid, roles={"admin"}, staff_kb=None, is_superadmin=True, allowed_perms=set())

    async def call(data, uid=1):
        await growth_autopilot.run(SimpleNamespace(data=data, message=msg, from_user=SimpleNamespace(id=uid)),
                                   state, ctx(uid), None)
        markup = edit.await_args.kwargs["reply_markup"]
        result = [b.callback_data for row in markup.inline_keyboard for b in row]
        assert all(len(value.encode("utf-8")) <= 64 for value in result)
        return result

    buttons = await call(ui.PREFIX + ":setup")
    req_button = next(b for b in buttons if ":req:" in b)
    buttons = await call(req_button)
    id_ = int(next(b for b in buttons if ":apply:req:" in b).split(":")[-2])
    confirmation = review.prepare_review_confirmation(request_id=id_, decision="approve", admin_id=2)
    review.consume_review_confirmation(token=confirmation["token"], admin_id=2)
    preview = review.review_request_preview(request_id=id_, admin_id=2)
    keyboard = growth_autopilot._request_kb("today", preview, can_review=True)
    run_button = next(b.callback_data for row in keyboard.inline_keyboard for b in row if ":mg:run:" in b.callback_data)
    buttons = await call(run_button, 2)
    go_button = next(b for b in buttons if ":go:" in b)
    await call(go_button + "wrong", 2)
    assert not scenario.posts
    await call(go_button, 2)
    assert len(scenario.posts) == 1
    await call(go_button, 2)
    assert len(scenario.posts) == 1


@pytest.mark.parametrize("fault", ["http", "json", "response", "goal", "identity", "missing_id"])
def test_goal_post_malformed_acknowledgement_is_never_retried(scenario, monkeypatch, fault):
    code = SITE_GOALS[0]
    request_id = approved(code)
    posts = []
    def post(url, **kwargs):
        posts.append(url)
        goal = {"id": 1, "status": "Active", **kwargs["json"]["goal"]}
        if fault == "http":
            return SimpleNamespace(status_code=502, json=lambda: {})
        if fault == "json":
            def invalid():
                raise ValueError("unconfirmed")
            return SimpleNamespace(status_code=200, json=invalid)
        if fault == "response":
            return SimpleNamespace(status_code=200, json=lambda: {"errors": ["unconfirmed"]})
        if fault == "goal":
            return SimpleNamespace(status_code=200, json=lambda: {"goal": None})
        if fault == "identity":
            goal["name"] = "foreign"
        if fault == "missing_id":
            goal.pop("id")
        return SimpleNamespace(status_code=200, json=lambda: {"goal": goal})
    monkeypatch.setattr(requests, "post", post)
    assert gateway.execute_metrika_goal(request_id=request_id, actor=2)["status"] == "unknown"
    with pytest.raises(MetrikaBlocked):
        gateway.execute_metrika_goal(request_id=request_id, actor=2)
    assert gateway.reconcile_metrika_goal_execution(request_id=request_id, actor=2)["status"] == "unknown"
    assert len(posts) == 1


def test_disabled_goal_writes_or_legacy_token_never_dispatch(scenario, monkeypatch):
    from services.growth_yandex_metrika import YandexMetrika
    monkeypatch.setenv("GROWTH_METRIKA_GOAL_WRITES_ENABLED", "0")
    with pytest.raises(MetrikaBlocked, match="writes_disabled"):
        YandexMetrika.from_env_for_goal_write()
    monkeypatch.setenv("GROWTH_METRIKA_GOAL_WRITES_ENABLED", "1")
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE")
    monkeypatch.setenv("GROWTH_METRIKA_OAUTH_TOKEN", "fixture-static")
    with pytest.raises(MetrikaBlocked, match="writes_disabled"):
        YandexMetrika.from_env_for_goal_write()
    assert scenario.posts == []


def test_explicit_single_owner_metrika_only_requires_durable_private_confirmation(scenario, monkeypatch):
    monkeypatch.setenv("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", "1")
    monkeypatch.setenv("GROWTH_APPLY_REQUIRE_DISTINCT_APPROVER", "1")
    scenario.roles.remove(2)
    code = SITE_GOALS[0]
    req = gateway.create_metrika_goal_request(actor=1, counter_id=123, code=code)
    request_id = req["id"]
    assert review.review_request_preview(request_id=request_id, admin_id=1)["evaluation"]["metrika_owner_approval"] is True
    with pytest.raises(PermissionError, match="private_confirmation"):
        review.prepare_review_confirmation(request_id=request_id, decision="approve", admin_id=1)
    with pytest.raises(ValueError, match="confirmation_required"):
        gateway.decide_apply_request(request_id=request_id, decision="approve", decided_by=1, reason="telegram_two_step_approve")
    confirmation = review.prepare_review_confirmation(request_id=request_id, decision="approve", admin_id=1, owner_private=True)
    with pytest.raises(ValueError, match="confirmation_required"):
        gateway.decide_apply_request(request_id=request_id, decision="approve", decided_by=1,
                                     reason="telegram_two_step_approve", confirmation_token_hash=review._token_hash(confirmation["token"]))
    with pytest.raises(PermissionError, match="private_confirmation"):
        review.consume_review_confirmation(token=confirmation["token"], admin_id=1)
    with pytest.raises(PermissionError):
        review.consume_review_confirmation(token=confirmation["token"], admin_id=2, owner_private=True)
    result = review.consume_review_confirmation(token=confirmation["token"], admin_id=1, owner_private=True)["request"]
    assert result["decision_reason"] == "telegram_metrika_owner_two_step_approve"
    assert json.loads(result["policy_json"])["evaluation"]["metrika_owner_approval"] is True
    assert not result["dispatch_allowed"] and not scenario.posts
    with gateway.db() as conn:
        audit = conn.execute("SELECT details_json FROM growth_apply_audit WHERE request_id=? AND event_type='request_approved'", (request_id,)).fetchone()
        assert json.loads(audit["details_json"])["metrika_owner_approval"] is True
    with pytest.raises(ValueError):
        review.consume_review_confirmation(token=confirmation["token"], admin_id=1, owner_private=True)
    monkeypatch.setenv("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", "0")
    with pytest.raises(MetrikaBlocked):
        gateway.execute_metrika_goal(request_id=request_id, actor=1)
    monkeypatch.setenv("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", "1")
    scenario.roles.add(2)
    with pytest.raises(MetrikaBlocked):
        gateway.execute_metrika_goal(request_id=request_id, actor=2)
    assert not scenario.posts
    assert gateway.execute_metrika_goal(request_id=request_id, actor=1)["status"] == "verified"
    with pytest.raises(MetrikaBlocked):
        gateway.execute_metrika_goal(request_id=request_id, actor=1)
    assert len(scenario.posts) == 1


def test_single_owner_flag_does_not_authorize_staff_or_other_operations(scenario, monkeypatch):
    from services.growth_apply_gateway_core import ApplyPolicy, evaluate_apply_policy
    policy = ApplyPolicy(allow_metrika_goal_create=True, allow_metrika_owner_approval=True,
                         require_distinct_approver=True, kill_switch_enabled=False,
                         allow_campaign_launch=True, allow_pause_resume=True, allow_campaign_create=True,
                         max_abs_budget_delta_minor=1000, max_budget_delta_pct=20)
    for action, payload in (("campaign_launch", {"risk": "low"}), ("campaign_create", {"risk": "low"}),
                            ("campaign_pause", {"risk": "low"}), ("budget_change", {"risk": "low", "delta_minor": 10, "delta_pct": 10})):
        verdict = evaluate_apply_policy(action_type=action, payload=payload, requester_id=1, approver_id=1,
                                       policy=policy, metrika_owner_verified=True)
        assert not verdict["policy_passed"] and "requester_cannot_self_approve" in verdict["violations"]
    base = {"intent": "metrika_site_goal_v1", "counter_id": 123, "goal_code": SITE_GOALS[0], "risk": "high"}
    for payload, platform in (({**base, "goal_code": "first_purchase"}, "yandex_metrika"),
                              ({**base, "unexpected": True}, "yandex_metrika"), (base, "yandex_direct"), (base, None)):
        verdict = evaluate_apply_policy(action_type="metrika_goal_create", payload=payload, requester_id=1,
                                       approver_id=1, policy=policy, metrika_owner_verified=True, target_platform=platform)
        assert not verdict["policy_passed"] and not verdict.get("metrika_owner_approval")
    with pytest.raises(ValueError):
        evaluate_apply_policy(action_type="offline_conversion_upload", payload=base, requester_id=1,
                             approver_id=1, policy=policy, metrika_owner_verified=True)
    from services import growth_goal_mapping
    assert growth_goal_mapping.OWNER_CONFIRMABLE_SITE_GOALS == frozenset(SITE_GOALS)
    with monkeypatch.context() as expanded:
        expanded.setattr(growth_goal_mapping, "SITE_GOALS", (*SITE_GOALS, "future_site_goal"))
        verdict = evaluate_apply_policy(action_type="metrika_goal_create", payload={**base, "goal_code": "future_site_goal"},
                                        requester_id=1, approver_id=1, policy=policy, metrika_owner_verified=True,
                                        target_platform="yandex_metrika")
        assert not verdict["policy_passed"] and not verdict.get("metrika_owner_approval")
    monkeypatch.setenv("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", "1")
    req = gateway.create_metrika_goal_request(actor=1, counter_id=123, code=SITE_GOALS[0])
    scenario.roles.remove(1)
    monkeypatch.setattr(review, "is_staff", lambda uid: uid == 1)
    monkeypatch.setattr(review, "has_explicit_allowed_perm", lambda *_: True)
    assert not review.review_request_preview(request_id=req["id"], admin_id=1)["can_approve"]
    assert not scenario.posts


@pytest.mark.asyncio
async def test_real_private_owner_ui_approval_and_separate_execution(scenario, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from aiogram.types import Message
    from handlers import admin_metrika_goals as ui
    from handlers.admin_reports import growth_autopilot as panel
    from handlers.admin_inline_common import AdminCtx

    monkeypatch.setenv("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", "1")
    monkeypatch.setenv("GROWTH_APPLY_REQUIRE_DISTINCT_APPROVER", "1")
    scenario.roles.remove(2)
    edit = AsyncMock()
    monkeypatch.setattr(ui, "safe_edit_report", edit)
    monkeypatch.setattr(panel, "safe_edit", edit)
    monkeypatch.setattr(panel, "safe_answer_callback", AsyncMock())
    memory = {}
    async def update(data):
        memory.update(data)
    state = SimpleNamespace(update_data=update, get_data=AsyncMock(side_effect=lambda: dict(memory)))
    msg = MagicMock(spec=Message)
    msg.chat = SimpleNamespace(type="private")
    msg.message_id = 12
    ctx = AdminCtx(uid=1, roles={"admin"}, staff_kb=None, is_superadmin=True, allowed_perms=set())
    async def call(data):
        await panel.run(SimpleNamespace(data=data, message=msg, from_user=SimpleNamespace(id=1)), state, ctx, None)
        markup = edit.await_args.kwargs["reply_markup"]
        buttons = [b.callback_data for row in markup.inline_keyboard for b in row]
        assert all(len(value.encode()) <= 64 for value in buttons)
        return buttons
    buttons = await call(ui.PREFIX + ":setup")
    buttons = await call(next(b for b in buttons if ":req:" in b))
    assert "Владелец может" in str(edit.await_args)
    req_button = next(b for b in buttons if ":apply:req:" in b)
    request_id = int(req_button.split(":")[-2])
    buttons = await call(req_button)
    prep = next(b for b in buttons if ":prep:approve:" in b)
    buttons = await call(prep)
    assert "Согласование владельцем" in str(edit.await_args)
    confirm = next(b for b in buttons if ":confirm:" in b)
    assert not scenario.posts
    msg.chat.type = "group"
    await call(confirm)
    assert not scenario.posts and gateway._metrika_goal_request(request_id)["status"] == "pending_review"
    msg.chat.type = "private"
    await call(confirm)
    assert gateway._metrika_goal_request(request_id)["status"] == "approved" and not scenario.posts
    buttons = await call(req_button)
    buttons = await call(next(b for b in buttons if ":mg:run:" in b))
    execute = next(b for b in buttons if ":go:" in b)
    await call(execute + "wrong")
    assert not scenario.posts
    await call(execute)
    assert len(scenario.posts) == 1
    await call(execute)
    assert len(scenario.posts) == 1


def test_single_owner_flag_revocation_and_corrupt_evidence_fail_closed(scenario, monkeypatch):
    monkeypatch.setenv("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", "1")
    req = gateway.create_metrika_goal_request(actor=1, counter_id=123, code=SITE_GOALS[0])
    confirmation = review.prepare_review_confirmation(request_id=req["id"], decision="approve", admin_id=1, owner_private=True)
    monkeypatch.setenv("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", "0")
    with pytest.raises(ValueError, match="policy_blocked"):
        review.consume_review_confirmation(token=confirmation["token"], admin_id=1, owner_private=True)
    assert gateway._metrika_goal_request(req["id"])["status"] == "pending_review"
    monkeypatch.setenv("GROWTH_METRIKA_OWNER_GOAL_APPROVAL_ENABLED", "1")
    confirmation = review.prepare_review_confirmation(request_id=req["id"], decision="approve", admin_id=1, owner_private=True)
    review.consume_review_confirmation(token=confirmation["token"], admin_id=1, owner_private=True)
    with gateway.db() as conn:
        conn.execute("UPDATE growth_apply_requests SET policy_json=? WHERE id=?", ('not-json', req["id"]))
    with pytest.raises(MetrikaBlocked):
        gateway.execute_metrika_goal(request_id=req["id"], actor=1)
    assert not scenario.posts
