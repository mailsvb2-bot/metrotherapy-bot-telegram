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
