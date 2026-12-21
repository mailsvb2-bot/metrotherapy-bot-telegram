from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from runtime import health_server


async def direct_to_thread(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return func(*args, **kwargs)


def response_factory(
    payload: dict[str, Any], status: int, headers: dict[str, str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(payload=payload, status=status, headers=headers)


def request(headers: dict[str, str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(headers=headers or {})


@pytest.mark.asyncio
async def test_public_health_probe_omits_internal_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", raising=False)
    monkeypatch.setattr(health_server.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(health_server.web, "json_response", response_factory)
    monkeypatch.setattr(
        health_server,
        "build_health_payload",
        lambda: (
            {
                "ok": True,
                "service": "metrotherapy",
                "probe": "health",
                "db_target": "postgresql://secret-host/metrotherapy",
                "legacy_sqlite_path": "/srv/private/data.sqlite",
                "scheduler_loop_last_error": "RuntimeError: secret detail",
                "max_preflight_missing": ["MAX_TOKEN"],
                "ai_policy": "internal",
            },
            200,
        ),
    )

    response = await health_server._health(request())

    assert response.status == 200
    assert response.payload == {
        "ok": True,
        "service": "metrotherapy",
        "probe": "health",
    }


@pytest.mark.asyncio
async def test_public_readiness_preserves_failure_status_without_error_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", "operator-secret")
    monkeypatch.setattr(health_server.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(health_server.web, "json_response", response_factory)
    monkeypatch.setattr(
        health_server,
        "build_readiness_payload",
        lambda: (
            {
                "ok": False,
                "service": "metrotherapy",
                "probe": "readiness",
                "error": "db:password leaked;ingress:max:missing:MAX_TOKEN",
                "db_target": "postgresql://private-host/metrotherapy",
                "required_tables": ("users", "payments"),
            },
            500,
        ),
    )

    response = await health_server._ready(request({"X-Metrotherapy-Diagnostics-Token": "wrong"}))

    assert response.status == 500
    assert response.payload == {
        "ok": False,
        "service": "metrotherapy",
        "probe": "readiness",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"X-Metrotherapy-Diagnostics-Token": "operator-secret"},
        {"Authorization": "Bearer operator-secret"},
        {"Authorization": "bearer operator-secret"},
    ],
)
async def test_authorized_operator_receives_full_health_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
) -> None:
    detailed = {
        "ok": True,
        "service": "metrotherapy",
        "probe": "health",
        "db_engine": "postgres",
        "db_target": "redacted",
        "scheduler_loop_task_running": True,
    }
    monkeypatch.setenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", "operator-secret")
    monkeypatch.setattr(health_server.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(health_server.web, "json_response", response_factory)
    monkeypatch.setattr(health_server, "build_health_payload", lambda: (detailed, 200))

    response = await health_server._health(request(headers))

    assert response.status == 200
    assert response.payload == detailed


def test_diagnostics_authorization_fails_closed_without_server_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", raising=False)

    assert health_server._diagnostics_authorized(
        request({"X-Metrotherapy-Diagnostics-Token": "anything"})
    ) is False
    assert health_server._diagnostics_authorized(
        request({"Authorization": "Bearer anything"})
    ) is False
    assert health_server._provided_diagnostics_token(request({"Authorization": "Basic abc"})) == ""


def test_runtime_release_identity_is_from_its_own_sealed_directory(tmp_path: Path) -> None:
    sha = "a" * 40
    root = tmp_path / sha
    root.mkdir()
    marker = root / ".release.json"
    assert health_server._read_release_identity(root) is None
    marker.write_text(json.dumps({"sha": "b" * 40}), encoding="utf-8")
    assert health_server._read_release_identity(root) is None
    marker.write_bytes(b" " * 4097)
    assert health_server._read_release_identity(root) is None
    marker.write_text(json.dumps({"sha": sha, "ignore": "private build information"}), encoding="utf-8")
    current = tmp_path / "current"
    current.symlink_to(root)
    assert health_server._read_release_identity(current.resolve()) == sha
    marker.unlink()
    marker.symlink_to(tmp_path / "untrusted.json")
    (tmp_path / "untrusted.json").write_text(json.dumps({"sha": sha}), encoding="utf-8")
    assert health_server._read_release_identity(root) is None


@pytest.mark.asyncio
async def test_probe_keeps_old_process_identity_after_symlink_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    old, candidate = "a" * 40, "b" * 40
    for sha in (old, candidate):
        release = tmp_path / sha
        release.mkdir()
        (release / ".release.json").write_text(json.dumps({"sha": sha}), encoding="utf-8")
    current = tmp_path / "current"
    current.symlink_to(tmp_path / old)
    booted = health_server._read_release_identity(current.resolve())
    monkeypatch.setattr(health_server, "_BOOTED_RELEASE_SHA", booted)
    monkeypatch.setenv("HEALTHCHECK_DIAGNOSTICS_TOKEN", "operator-private")
    for builder, probe in (("build_health_payload", "health"), ("build_readiness_payload", "readiness")):
        monkeypatch.setattr(health_server, builder, lambda probe=probe: (
            {"ok": True, "service": "metrotherapy", "probe": probe}, 200,
        ))

    app = health_server.web.Application()
    app.router.add_get("/healthz", health_server._health)
    app.router.add_get("/readyz", health_server._ready)
    async with TestClient(TestServer(app)) as client:
        current.unlink()
        current.symlink_to(tmp_path / candidate)
        for path in ("/healthz", "/readyz"):
            for headers in ({}, {"X-Metrotherapy-Diagnostics-Token": "incorrect"}):
                async with client.get(path, headers=headers) as response:
                    assert response.status == 200
                    assert "release_sha" not in await response.json()
            async with client.get(path, headers={
                "X-Metrotherapy-Diagnostics-Token": "operator-private",
            }) as response:
                assert response.status == 200
                assert (await response.json())["release_sha"] == old
                assert response.headers["Cache-Control"] == "no-store"
