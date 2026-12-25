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
                 "GROWTH_METRIKA_GOAL_WRITES_ENABLED": "1", "GROWTH_APPLY_KILL_SWITCH": "0",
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
