from pathlib import Path


def test_share_menu_does_not_expose_internal_environment_configuration():
    source = (Path(__file__).resolve().parents[1] / "handlers" / "share.py").read_text()
    share_menu = source.split("async def share_menu(", 1)[1].split("async def share_pick(", 1)[0]
    assert "Выберите мессенджер" in share_menu
    for internal_name in ("TELEGRAM_BOT_USERNAME", "MAX_BOT_LINK_BASE", "MAX_BOT_NAME", "VK_GROUP_ID"):
        assert internal_name not in share_menu
