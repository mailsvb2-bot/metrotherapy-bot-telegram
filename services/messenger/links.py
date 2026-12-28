from __future__ import annotations

import urllib.parse

from config.settings import settings

from services.messenger.platforms import MessengerPlatform


def _strip(v: str | None) -> str:
    return (v or '').strip()


def build_referral_payload(referrer_user_id: int, *, version: int = 1) -> str:
    if version not in (1, 2):
        raise ValueError("invalid referral link version")
    prefix = "ref_v2_" if version == 2 else "ref_"
    return f'{prefix}{int(referrer_user_id)}'


def build_site_payload(source: str = 'site') -> str:
    clean = ''.join(ch for ch in (source or 'site').strip().lower() if ch.isalnum() or ch in {'_', '-'})
    return clean or 'site'


def build_bridge_payload(token: str) -> str:
    token_clean = (token or "").strip()
    return f"bridge_{token_clean}"


def build_gift_payload(code: str) -> str:
    code_clean = (code or '').strip()
    return f'gift_{code_clean}'


def _telegram_link(payload: str) -> str:
    username = _strip(settings.TELEGRAM_BOT_USERNAME)
    return f'https://t.me/{username}?start={urllib.parse.quote(payload)}' if username else ''


def _max_link(payload: str) -> str:
    bot_name = _strip(settings.MAX_BOT_NAME)
    base = _strip(settings.MAX_BOT_LINK_BASE)
    if not base:
        return ''
    if '{payload}' in base:
        return base.format(payload=urllib.parse.quote(payload), bot=urllib.parse.quote(bot_name))
    sep = '&' if '?' in base else '?'
    return f'{base}{sep}start={urllib.parse.quote(payload)}'


def _vk_link(payload: str) -> str:
    group_id = _strip(settings.VK_GROUP_ID)
    if not group_id:
        return ''
    if payload.startswith(("acq_", "ref_")) and group_id.isdecimal():
        # VK callback messages expose ref/ref_source, not Telegram's start.
        return f'https://vk.me/club{group_id}?' + urllib.parse.urlencode({
            'ref': payload, 'ref_source': 'metrotherapy',
        })
    return f'https://vk.com/im?sel=-{group_id}&start={urllib.parse.quote(payload)}'


def _entry_targets(payload: str) -> list[dict[str, str]]:
    raw = [
        {
            'platform': MessengerPlatform.TELEGRAM.value,
            'title': 'Telegram',
            'url': _telegram_link(payload),
        },
        {
            'platform': MessengerPlatform.MAX.value,
            'title': 'MAX',
            'url': _max_link(payload),
        },
        {
            'platform': MessengerPlatform.VK.value,
            'title': 'ВКонтакте',
            'url': _vk_link(payload),
        },
    ]
    return [item for item in raw if item['url']]


def build_entry_targets(payload: str = 'site') -> list[dict[str, str]]:
    return _entry_targets(payload)


def format_uncredited_invitation_targets() -> str:
    """Ordinary bot entry remains available without referral or ad measurement."""
    targets = build_entry_targets("acq_none")
    if not targets:
        return "Обычная ссылка проекта: https://metrotherapy.ru (без бонуса за приглашение)."
    return "Обычные ссылки без бонуса за приглашение:\n" + "\n".join(
        f"• {item['title']}: {item['url']}" for item in targets
    )


def build_site_entry_targets(source: str = 'site') -> list[dict[str, str]]:
    return _entry_targets(build_site_payload(source))


def build_messenger_targets(referrer_user_id: int, *, version: int = 1) -> list[dict[str, str]]:
    return _entry_targets(build_referral_payload(referrer_user_id, version=version))


def build_switch_targets(bridge_token: str) -> list[dict[str, str]]:
    return _entry_targets(build_bridge_payload(bridge_token))


def _telegram_share_url(target_url: str, text: str) -> str:
    return 'https://t.me/share/url?' + urllib.parse.urlencode({'url': target_url, 'text': text})


def _vk_share_url(target_url: str, text: str, *, title: str = 'Метротерапия') -> str:
    return 'https://vk.com/share.php?' + urllib.parse.urlencode({
        'url': target_url,
        'title': title,
        'comment': text,
    })


def _share_url_for_platform(platform: str, target_url: str, text: str, *, title: str = 'Метротерапия') -> str:
    if platform == MessengerPlatform.TELEGRAM.value:
        return _telegram_share_url(target_url, text)
    if platform == MessengerPlatform.VK.value:
        return _vk_share_url(target_url, text, title=title)
    # MAX currently uses the configured bot deep link as the canonical safe target.
    # If MAX adds or changes a public share-intent URL, only this function should change.
    return target_url


def build_share_targets(
    referrer_user_id: int,
    *,
    text: str,
    title: str = 'Метротерапия',
    version: int = 1,
) -> list[dict[str, str]]:
    targets = build_messenger_targets(referrer_user_id, version=version)
    return [
        {
            **item,
            'entry_url': item['url'],
            'url': _share_url_for_platform(item['platform'], item['url'], text, title=title),
        }
        for item in targets
    ]


def build_gift_targets(code: str) -> list[dict[str, str]]:
    return _entry_targets(build_gift_payload(code))


def build_gift_share_targets(
    code: str,
    *,
    text: str,
    title: str = 'Подарок Метротерапии',
) -> list[dict[str, str]]:
    targets = build_gift_targets(code)
    return [
        {
            **item,
            'entry_url': item['url'],
            'url': _share_url_for_platform(item['platform'], item['url'], text, title=title),
        }
        for item in targets
    ]
