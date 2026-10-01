from __future__ import annotations

import json
import sys

from scripts import plan_max_webhook_registration as planner
from scripts.plan_max_webhook_registration import build_plan


def test_max_webhook_registration_plan_accepts_https_url():
    plan = build_plan(public_base_url="https://bot.example.test/", token="secret-token", apply=False)

    assert plan.ok is True
    assert plan.apply is False
    assert plan.webhook_url == "https://bot.example.test/webhooks/max"
    assert plan.token_configured is True
    assert "dry_run_only: pass --apply to delegate to the canonical MAX registrar" in plan.warnings
    assert plan.errors == ()


def test_max_webhook_registration_plan_rejects_unsafe_url_and_missing_token():
    plan = build_plan(public_base_url="http://bot.example.test", token="", apply=False)

    assert plan.ok is False
    assert "public_base_url must use https" in plan.errors
    assert "MAX_BOT_TOKEN is not configured" in plan.errors


def test_max_webhook_registration_plan_does_not_expose_token():
    plan = build_plan(public_base_url="https://bot.example.test", token="super-secret", apply=True)

    assert plan.ok is True
    assert plan.token_configured is True
    assert "super-secret" not in repr(plan)


def test_max_webhook_registration_apply_delegates_to_canonical_registrar(
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("MAX_BOT_TOKEN", "secret-token")
    calls: dict[str, object] = {}

    report = planner.canonical.MaxWebhookReport(
        ok=True,
        mode="apply",
        applied=True,
        network_called=True,
        api_base_url=planner.canonical.MAX_PLATFORM_API_BASE_URL,
        webhook_url="https://bot.example.test/webhooks/max",
        update_types=planner.canonical.MAX_WEBHOOK_UPDATE_TYPES,
        ca_bundle_configured=False,
        active_after=True,
    )

    def fake_run_registration(*, apply: bool, timeout_sec: int, public_base_url: str | None):
        calls.update(
            apply=apply,
            timeout_sec=timeout_sec,
            public_base_url=public_base_url,
        )
        return report

    monkeypatch.setattr(planner.canonical, "run_registration", fake_run_registration)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "plan_max_webhook_registration.py",
            "--apply",
            "--public-base-url",
            "https://bot.example.test/",
            "--timeout-sec",
            "17",
        ],
    )

    assert planner.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["mode"] == "apply"
    assert payload["active_after"] is True
    assert calls == {
        "apply": True,
        "timeout_sec": 17,
        "public_base_url": "https://bot.example.test/",
    }
