from __future__ import annotations

from pathlib import Path

from services.mood_text_flow_core import _after_audio_controls_text


ROOT = Path(__file__).resolve().parents[1]


def test_post_audio_guidance_is_identical_and_non_technical_for_all_channels() -> None:
    text = _after_audio_controls_text(-2)
    assert text == (
        "✅ Оценку -2 сохранил. Первое аудио уже отправил.\n\n"
        "После прослушивания нажмите кнопку «Прослушал» — и я покажу шкалу ПОСЛЕ."
    )
    assert "done" not in text.casefold()
    assert "morning" not in text.casefold()
    assert "_morning" not in text.casefold()


def test_user_facing_audio_copy_does_not_advertise_legacy_done_aliases() -> None:
    for relative in (
        "services/mood_text_flow_core.py",
        "services/messenger/audio_delivery.py",
        "services/messenger/text_ui_router.py",
        "services/messenger/text_ui.py",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "done / готово / прослушал" not in source


def test_legacy_done_aliases_remain_supported_for_backward_compatibility() -> None:
    source = (ROOT / "services/messenger/menu_contract.py").read_text(encoding="utf-8")
    assert 'aliases=("прослушал", "готово", "дослушал", "done")' in source


def test_audio_audit_bootstraps_repository_root_before_project_imports() -> None:
    source = (ROOT / "scripts/audit_messenger_audio_delivery.py").read_text(encoding="utf-8")
    bootstrap = source.index("sys.path.insert(0, str(ROOT))")
    runtime_import = source.index("from runtime.messenger_max_sender import MaxBotSender")
    assert bootstrap < runtime_import


def test_vk_confirmation_sync_replaces_value_without_leaking_old_assignment() -> None:
    from scripts.sync_vk_confirmation_token import _replace_env_assignment

    updated, replaced = _replace_env_assignment(
        "A=1\nVK_CONFIRMATION_TOKEN=old-secret\nB=2\n",
        "VK_CONFIRMATION_TOKEN",
        "new-secret",
    )
    assert replaced is True
    assert "VK_CONFIRMATION_TOKEN=new-secret" in updated
    assert "old-secret" not in updated


def test_vk_confirmation_sync_appends_missing_value() -> None:
    from scripts.sync_vk_confirmation_token import _replace_env_assignment

    updated, replaced = _replace_env_assignment(
        "A=1\nB=2\n",
        "VK_CONFIRMATION_TOKEN",
        "new-secret",
    )
    assert replaced is False
    assert updated.endswith("VK_CONFIRMATION_TOKEN=new-secret\n")


def test_vk_confirmation_sync_updates_env_atomically(monkeypatch, tmp_path) -> None:
    from scripts import sync_vk_confirmation_token as sync

    env_file = tmp_path / "metrotherapy.env"
    env_file.write_text(
        "VK_GROUP_TOKEN=token\nVK_GROUP_ID=123\nVK_API_VERSION=5.199\nVK_CONFIRMATION_TOKEN=old\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sync,
        "_api_call",
        lambda token, version, method, params: ({"response": {"code": "fresh"}}, 200),
    )

    changed, backup = sync.sync_confirmation_token(env_file)

    assert changed is True
    assert backup.is_file()
    assert "VK_CONFIRMATION_TOKEN=fresh" in env_file.read_text(encoding="utf-8")
    assert "VK_CONFIRMATION_TOKEN=old" in backup.read_text(encoding="utf-8")


def test_vk_confirmation_sync_is_idempotent_when_value_matches(monkeypatch, tmp_path) -> None:
    from scripts import sync_vk_confirmation_token as sync

    env_file = tmp_path / "metrotherapy.env"
    env_file.write_text(
        "VK_GROUP_TOKEN=token\nVK_GROUP_ID=123\nVK_CONFIRMATION_TOKEN=fresh\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sync,
        "_api_call",
        lambda token, version, method, params: ({"response": {"code": "fresh"}}, 200),
    )

    changed, marker = sync.sync_confirmation_token(env_file)

    assert changed is False
    assert marker == env_file


def test_vk_confirmation_sync_rejects_missing_config(tmp_path) -> None:
    import pytest
    from scripts import sync_vk_confirmation_token as sync

    env_file = tmp_path / "metrotherapy.env"
    env_file.write_text("VK_GROUP_ID=123\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="vk_config_missing"):
        sync.sync_confirmation_token(env_file)


def test_command_parser_falls_through_malformed_mood_callback() -> None:
    from services.messenger.text_ui import _parse_command

    command, argument = _parse_command("mood:pre")
    assert command == "unknown"
    assert argument == "mood:pre"


def test_command_parser_falls_through_unknown_mood_stage() -> None:
    from services.messenger.text_ui import _parse_command

    command, argument = _parse_command("mood:unexpected:value:7")
    assert command == "unknown"
    assert argument == "mood:unexpected:value:7"


def test_command_parser_falls_through_malformed_state_rating_callback() -> None:
    from services.messenger.text_ui import _parse_command

    command, argument = _parse_command("state:rate:7:extra")
    assert command == "unknown"
    assert argument == "state:rate:7:extra"
