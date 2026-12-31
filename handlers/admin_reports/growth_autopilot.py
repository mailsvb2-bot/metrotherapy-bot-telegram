from __future__ import annotations

import asyncio
import sqlite3
from secrets import token_hex
from typing import Any, Callable
from time import time

from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit, safe_edit_report
from services.admin_permissions import GROWTH_AD_PAUSE_PERMISSION, GROWTH_APPLY_REVIEW_PERMISSION, VISUAL_CREATIVE_PERMISSION

_PERIODS = {"today", "week", "month", "all"}


def _normalize_period_light(period: str | None) -> str:
    value = (period or "today").strip().lower()
    return value if value in _PERIODS else "today"


def _period_from_callback(data: str | None) -> str:
    parts = str(data or "").split(":")
    for part in reversed(parts):
        if part in _PERIODS:
            return _normalize_period_light(part)
    return "today"


def _card_id_from_callback(data: str | None) -> str | None:
    raw = str(data or "")
    prefix = "admin:growth:autopilot:action:"
    if not raw.startswith(prefix):
        return None
    tail = raw[len(prefix):]
    for suffix in (":today", ":week", ":month", ":all"):
        if tail.endswith(suffix):
            return tail[: -len(suffix)]
    return tail or None


def _callback_parts(data: str) -> list[str]:
    return [part for part in str(data or "").split(":") if part]


def _request_id_from_callback(data: str) -> int:
    parts = _callback_parts(data)
    for marker in ("req", "prep"):
        if marker not in parts:
            continue
        index = parts.index(marker)
        offset = 2 if marker == "prep" else 1
        try:
            return int(parts[index + offset])
        except (IndexError, TypeError, ValueError) as exc:
            raise ValueError("growth_apply_request_id_missing") from exc
    raise ValueError("growth_apply_request_id_missing")


def _decision_from_callback(data: str) -> str:
    parts = _callback_parts(data)
    if "prep" not in parts:
        raise ValueError("growth_apply_decision_missing")
    index = parts.index("prep") + 1
    if index >= len(parts):
        raise ValueError("growth_apply_decision_missing")
    decision = parts[index]
    if decision not in {"approve", "reject"}:
        raise ValueError("invalid_review_decision")
    return decision


def _token_from_callback(data: str, marker: str) -> str:
    parts = _callback_parts(data)
    if marker not in parts:
        raise ValueError("review_confirmation_token_missing")
    index = parts.index(marker) + 1
    if index >= len(parts) or not parts[index]:
        raise ValueError("review_confirmation_token_missing")
    return parts[index]


def _can_render_review_controls(ctx: AdminCtx) -> bool:
    if ctx.is_superadmin:
        return True
    return (
        ctx.allowed_perms is not None
        and GROWTH_APPLY_REVIEW_PERMISSION in ctx.allowed_perms
    )


def _report_builder() -> Callable[[str], str]:
    from services.growth_autopilot import build_growth_autopilot_report

    return build_growth_autopilot_report


def _inbox_builder() -> Callable[[str], tuple[str, list[dict[str, Any]]]]:
    from services.growth_autopilot import build_growth_action_inbox_view

    return build_growth_action_inbox_view


def _card_builder() -> Callable[[str, str | None], str]:
    from services.growth_autopilot import build_growth_action_card_report

    return build_growth_action_card_report


def _conversion_builder() -> Callable[..., str]:
    from services.growth_conversion_runtime_report import build_owner_conversion_hub_report

    return build_owner_conversion_hub_report


def _apply_gateway_builder() -> Callable[..., str]:
    from services.growth_apply_gateway import build_apply_gateway_report

    return build_apply_gateway_report


def _apply_snapshot_builder() -> Callable[..., dict[str, Any]]:
    from services.growth_apply_gateway import apply_gateway_snapshot

    return apply_gateway_snapshot


def _review_preview_builder() -> Callable[..., dict[str, Any]]:
    from services.growth_apply_review import review_request_preview

    return review_request_preview


def _review_prepare_builder() -> Callable[..., dict[str, Any]]:
    from services.growth_apply_review import prepare_review_confirmation

    return prepare_review_confirmation


def _review_consume_builder() -> Callable[..., dict[str, Any]]:
    from services.growth_apply_review import consume_review_confirmation

    return consume_review_confirmation


def _review_cancel_builder() -> Callable[..., bool]:
    from services.growth_apply_review import cancel_review_confirmation

    return cancel_review_confirmation


def _period_buttons(active: str, *, target: str) -> list[list[InlineKeyboardButton]]:
    labels = (
        ("today", "Сегодня"),
        ("week", "7 дней"),
        ("month", "30 дней"),
        ("all", "Всё время"),
    )
    rows: list[list[InlineKeyboardButton]] = [[], []]
    for index, (key, title) in enumerate(labels):
        prefix = "✅ " if key == active else ""
        rows[0 if index < 2 else 1].append(
            InlineKeyboardButton(
                text=f"{prefix}{title}",
                callback_data=f"admin:growth:autopilot:{target}:{key}",
            )
        )
    return rows


def _growth_nav(active: str) -> list[list[InlineKeyboardButton]]:
    return [
        [InlineKeyboardButton(text="📥 Action Inbox", callback_data=f"admin:growth:autopilot:inbox:{active}")],
        [InlineKeyboardButton(text="🧪 Conversion Hub", callback_data=f"admin:growth:autopilot:conversions:{active}")],
        [InlineKeyboardButton(text="🛡 Guarded Apply", callback_data=f"admin:growth:autopilot:apply:{active}")],
        [InlineKeyboardButton(text="🤖 Отчёт Growth Autopilot", callback_data=f"admin:growth:autopilot:report:{active}")],
    ]


def _home_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text="⬅️ Админка", callback_data="admin:menu")]


def _kb(active: str) -> InlineKeyboardMarkup:
    rows = _period_buttons(active, target="report")
    rows.extend(_growth_nav(active)[:3])
    rows.append([InlineKeyboardButton(text="🔄 Коммерческий цикл", callback_data="admin:growth:autopilot:cycle")])
    from handlers.admin_shared_growth_budget import menu_button as shared_budget_button

    rows.append([shared_budget_button()])
    rows.append([InlineKeyboardButton(text="💳 Денежный резерв", callback_data="admin:growth:autopilot:spend")])
    rows.append([InlineKeyboardButton(text="📣 Подготовить рекламную кампанию", callback_data="admin:growth:autopilot:campaigns")])
    from handlers.admin_growth_placement_preview import menu_button

    rows.append([menu_button()])
    rows.append([InlineKeyboardButton(text="🎨 Creative Studio", callback_data=VISUAL_CREATIVE_PERMISSION)])
    rows.append([InlineKeyboardButton(text="🧲 Коммерческая воронка", callback_data="admin:funnel2")])
    rows.append([InlineKeyboardButton(text="🎯 Эксперименты · равные окна", callback_data=f"admin:growth:autopilot:creativewindow:{active}:0:24")])
    rows.append([InlineKeyboardButton(text="📚 Зарегистрированные эксперименты", callback_data="admin:growth:autopilot:studio-catalog:0")])
    rows.append([InlineKeyboardButton(text="🛑 Заявка на остановку рекламы", callback_data="admin:growth:autopilot:pause:list:0")])
    rows.append([InlineKeyboardButton(text="🔌 Подключения рекламы", callback_data="admin:growth:autopilot:connect:setup")])
    rows.append([InlineKeyboardButton(text="💳 Баланс и пополнение", callback_data="admin:growth:autopilot:funding")])
    rows.append([InlineKeyboardButton(text="📈 Метрика и цели", callback_data="admin:growth:autopilot:metrika:today")])
    rows.append([InlineKeyboardButton(text="📋 Инвентарь Директа", callback_data="admin:growth:autopilot:inv:0")])
    rows.append([InlineKeyboardButton(text="📋 VK Реклама", callback_data="admin:growth:autopilot:vkads")])
    rows.append([InlineKeyboardButton(text="📊 Фактические расходы · Директ",
                                      callback_data="admin:growth:autopilot:direct:7")])
    rows.append([_direct_report_button("📊 Расход с начала месяца", "month")])
    rows.append([_direct_report_button("🔎 Сверить объявление и таргетинг", "list:config:0")])
    rows.append([InlineKeyboardButton(text="📋 История модерации", callback_data="admin:growth:autopilot:mod:list:0")])
    rows.append([InlineKeyboardButton(text="📣 Рекламные ссылки", callback_data="admin:adlinks")])
    rows.append([InlineKeyboardButton(text="💰 Деньги и клиенты", callback_data="admin:money:today")])
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _inbox_kb(active: str, cards: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows = _period_buttons(active, target="inbox")
    for card in cards[:10]:
        rows.append([InlineKeyboardButton(
            text=f"{card['idx']}. {str(card['title'])[:52]}",
            callback_data=f"admin:growth:autopilot:action:{card['view_id']}:{active}",
        )])
    rows.extend(_growth_nav(active)[1:])
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _card_kb(active: str) -> InlineKeyboardMarkup:
    rows = _growth_nav(active)
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _conversion_kb(active: str) -> InlineKeyboardMarkup:
    rows = _period_buttons(active, target="conversions")
    rows.append([InlineKeyboardButton(text="📥 Локальная сверка CSV", callback_data=f"admin:growth:autopilot:conversioncsv:{active}")])
    rows.append([InlineKeyboardButton(text="🎯 Анализ креативов и мессенджеров", callback_data=f"admin:growth:autopilot:creativereview:{active}:0")])
    rows.append([InlineKeyboardButton(text="⏱ Равные окна 24 ч / 7 дней", callback_data=f"admin:growth:autopilot:creativewindow:{active}:0:24")])
    rows.append([InlineKeyboardButton(text="📊 Прямые входы без сайта", callback_data=f"admin:growth:autopilot:directwindow:{active}:0:24")])
    rows.extend(_growth_nav(active)[0:1] + _growth_nav(active)[2:])
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _apply_kb(
    active: str,
    snapshot: dict[str, Any] | None = None,
) -> InlineKeyboardMarkup:
    """Build Guarded Apply navigation.

    ``snapshot`` remains optional for backward compatibility with the original
    read-only surface contract and its regression tests.
    """

    rows: list[list[InlineKeyboardButton]] = []
    data = snapshot or {}
    selected = list({row["id"]: row for row in (list(data.get("reconciliation") or [])[:8] + list(data.get("latest") or [])[:8])}.values())
    for item in selected:
        request_id = int(item.get("id") or 0)
        status = str(item.get("execution_status") or item.get("status") or "unknown")
        action_type = str(item.get("action_type") or "action")
        rows.append([
            InlineKeyboardButton(
                text=f"🔎 #{request_id} {action_type} · {status}",
                callback_data=f"admin:growth:autopilot:apply:req:{request_id}:{active}",
            )
        ])
    rows.extend(_growth_nav(active)[:2] + _growth_nav(active)[3:])
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _request_text(preview: dict[str, Any]) -> str:
    request = dict(preview.get("request") or {})
    evaluation = dict(preview.get("evaluation") or {})
    violations = list(evaluation.get("violations") or [])
    payload = dict(evaluation.get("payload") or {})
    return "\n".join([
        f"🛡 Guarded Apply · заявка #{request.get('id')}",
        "",
        f"Статус: {request.get('status')}",
        f"Действие: {request.get('action_type')}",
        f"Платформа: {request.get('target_platform')}",
        f"Цель: {request.get('target_ref')}",
        f"Запросил: {request.get('requested_by')}",
        f"Создана: {request.get('requested_at')}",
        f"Истекает: {request.get('expires_at') or '—'}",
        "",
        f"Policy passed: {bool(evaluation.get('policy_passed'))}",
        f"Нарушения: {', '.join(str(item) for item in violations) if violations else 'нет'}",
        "",
        "dispatch_allowed=False",
        "Одобрение не отправляет запрос в рекламный кабинет.",
        *([f"Черновик: {payload['draft_name']}, дата: {payload['start_date']}"] if payload.get("draft_name") else []),
        *([f"РСЯ, только сети · максимум за клик: {payload['bid_ceiling_minor']} коп."] if payload.get("placement") == "network" else []),
        *([f"Объявление Директа: #{payload['ad_id']}"] if payload.get("ad_id") else []),
        *([_prepared_ad_summary(payload)] if request.get("action_type") in {"ad_draft_prepare", "campaign_launch"} and payload.get("ad_title") else []),
        *([f"Задача студии: {payload['creative_job_id']}"] if payload.get("creative_job_id") else []),
        *([_rendered_image_label(payload["rendered_image"])] if payload.get("rendered_image") else []),
        *([_rendered_image_label(payload["rendered_video"])] if payload.get("rendered_video") else []),
        *([f"Готовое видео Директа: {payload['video_id']}"] if payload.get("video_id") else []),
        *([f"Видеорасширение Директа: #{payload['video_creative_id']}"] if payload.get("video_creative_id") else []),
        *([f"Кабинет: {payload.get('account')}",
           f"Недельный лимит в копейках: {payload.get('previous_weekly_minor') or '—'} → {payload.get('weekly_budget_minor') or '—'}"]
          if payload.get("intent") == "direct_campaign_weekly_v2" else []),
    ])


def _rendered_image_label(image: dict[str, Any]) -> str:
    return f"Готовый макет студии: {image['pack_id']} · {image['format_id']}"

def _prepared_ad_summary(payload: dict[str, Any]) -> str:
    from services.growth_yandex_campaigns import targeting_profile_summary, targeting_summary

    image = payload.get("image_hash")
    return (f"Регион Директа: {payload['region_id']}; {'максимум за клик в РСЯ' if payload.get('placement') == 'network' else 'ставка'}: {payload['bid_minor']} коп.\n"
            f"Фраза: {payload['keyword']}\nЗаголовок: {payload['ad_title']}\n"
            f"Текст: {payload['ad_text']}\nСсылка: {payload['landing_url']}"
            + (f"\nИзображение Директа: {image if image != 'none' else 'нет'}" if image else "")
            + ("\n" + targeting_profile_summary(payload) if payload.get("targeting_profile") else "")
            + ("\n" + targeting_summary(payload) if "targeting" in payload else ""))


def _request_kb(
    active: str,
    preview: dict[str, Any],
    *,
    can_review: bool,
) -> InlineKeyboardMarkup:
    request_id = int(dict(preview.get("request") or {}).get("id") or 0)
    rows: list[list[InlineKeyboardButton]] = []
    if can_review and bool(preview.get("can_approve")):
        rows.append([
            InlineKeyboardButton(
                text="✅ Подготовить одобрение",
                callback_data=f"admin:growth:autopilot:apply:prep:approve:{request_id}:{active}",
            )
        ])
    if can_review and bool(preview.get("can_reject")):
        rows.append([
            InlineKeyboardButton(
                text="⛔ Подготовить отклонение",
                callback_data=f"admin:growth:autopilot:apply:prep:reject:{request_id}:{active}",
            )
        ])
    if preview.get("can_execute_metrika"):
        rows.append([InlineKeyboardButton(text="Проверить настройку цели",
                                         callback_data=f"admin:growth:autopilot:mg:run:{request_id}")])
    if preview.get("can_reconcile_metrika"):
        rows.append([InlineKeyboardButton(text="Сверить цель без записи",
                                         callback_data=f"admin:growth:autopilot:mg:check:{request_id}")])
    if preview.get("can_execute_campaign"):
        rows.append([
            InlineKeyboardButton(text="Проверить перед исполнением",
                                 callback_data=f"admin:growth:autopilot:apply:run:{request_id}")
        ])
    rows.append([InlineKeyboardButton(text="⬅️ К Guarded Apply", callback_data=f"admin:growth:autopilot:apply:{active}")])
    rows.append(_home_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _confirmation_text(prepared: dict[str, Any]) -> str:
    request = dict(prepared.get("request") or {})
    decision = str(prepared.get("decision") or "")
    label = "ОДОБРИТЬ" if decision == "approve" else "ОТКЛОНИТЬ"
    return "\n".join([
        "⚠️ Финальное подтверждение",
        "",
        f"Решение: {label}",
        f"Заявка: #{request.get('id')} {request.get('action_type')}",
        f"Платформа: {request.get('target_platform')}",
        f"Цель: {request.get('target_ref')}",
        *(["Согласование владельцем: только техническая цель Метрики, без расходов или передачи конверсий."]
           if decision == "approve" and (prepared.get("evaluation") or {}).get("metrika_owner_approval") is True else []),
        f"Токен истекает: {prepared.get('expires_at')}",
        "",
        "После подтверждения изменится только review-статус.",
        "dispatch_allowed останется False.",
    ])


def _confirmation_kb(active: str, prepared: dict[str, Any]) -> InlineKeyboardMarkup:
    token = str(prepared.get("token") or "")
    decision = str(prepared.get("decision") or "")
    label = "✅ Да, одобрить" if decision == "approve" else "⛔ Да, отклонить"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"admin:growth:autopilot:apply:confirm:{token}:{active}")],
        [InlineKeyboardButton(text="Отмена", callback_data=f"admin:growth:autopilot:apply:cancel:{token}:{active}")],
        _home_row(),
    ])


def _degraded_apply_text(reason: BaseException) -> str:
    return "\n".join([
        "🛡 Guarded Apply Gateway",
        "Статус: DEGRADED",
        f"Причина: {type(reason).__name__}",
        "dispatch_allowed=False",
    ])


async def _show_apply_overview(cb: CallbackQuery, period: str) -> None:
    snapshot: dict[str, Any] = {}
    try:
        snapshot = await asyncio.to_thread(_apply_snapshot_builder())
        text = await asyncio.to_thread(_apply_gateway_builder(), snapshot)
    except RuntimeError as exc:
        snapshot = {}
        text = _degraded_apply_text(exc)
    except OSError as exc:
        snapshot = {}
        text = _degraded_apply_text(exc)
    except sqlite3.Error as exc:
        snapshot = {}
        text = _degraded_apply_text(exc)

    await safe_edit(cb, text, reply_markup=_apply_kb(period, snapshot))


async def _alert_failure(cb: CallbackQuery, exc: BaseException) -> None:
    await safe_answer_callback(cb, str(exc), show_alert=True)


_CAMPAIGN_EXECUTION_KEY = "admin_campaign_execution_pending"
_CAMPAIGN_CANCEL = "admin:growth:autopilot:apply:cancel_execution"


async def _handle_campaign_execution(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx, data: str) -> bool:
    from services.growth_apply_gateway import (
        GrowthApplyGatewayUnavailable,
        execute_campaign_change,
        preview_campaign_execution,
    )

    from services.growth_yandex_campaigns import DIRECT_VIDEO_SEARCH_NOTE

    message = cb.message
    if not isinstance(message, Message) or message.chat.type != "private":
        await safe_answer_callback(cb, "Доступно только в личном чате.", show_alert=True)
        return True
    try:
        if ":run:" in data:
            request_id = int(data.rsplit(":", 1)[-1])
            await state.update_data({_CAMPAIGN_EXECUTION_KEY: None})
            view = await asyncio.to_thread(preview_campaign_execution, request_id=request_id, actor=ctx.uid)
            nonce = token_hex(5)
            await state.update_data({_CAMPAIGN_EXECUTION_KEY: [
                ctx.uid, request_id, message.message_id, nonce, int(time()) + 120,
            ]})
            target = f"кампания #{view['campaign_id']}" if view["campaign_id"] else (
                f"черновик «{view['draft_name']}», дата {view['start_date']}"
            )
            if view["ad_id"]:
                target += f", объявление #{view['ad_id']}"
            if view.get("placement") == "network":
                target += f"\nРСЯ, только сети · максимум за клик {view['bid_ceiling_minor']} коп."
            if view.get("ad_draft"):
                target += "\n" + _prepared_ad_summary(view["ad_draft"])
            if view["creative_job_id"]:
                target += f", креатив {view['creative_job_id']}"
            if view.get("rendered_image"):
                target += "\n" + _rendered_image_label(view["rendered_image"])
            if view.get("rendered_video"):
                target += "\n" + _rendered_image_label(view["rendered_video"])
            if view.get("video_id"):
                target += f", видео {view['video_id']}"
            await safe_edit(
                cb, f"Директ, кабинет {view['account']}, {target}\n"
                    f"Действие: {view['action']}\n"
                    f"Недельный бюджет (коп.): {view['previous_weekly_minor'] or '—'} → {view['weekly_budget_minor'] or '—'}\n\n"
                    + ("Это только загрузка видео, не прикрепление, модерация или запуск показов."
                       if view["action"] == "creative_upload_video" else
                       "Подтверждение отправит запрос в Директ. После одобрения Директом показы могут начаться автоматически и привести к расходам."),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Подтвердить действие в Директе",
                                          callback_data=f"admin:growth:autopilot:apply:go:{request_id}:{nonce}")],
                    [InlineKeyboardButton(text="Не исполнять", callback_data=_CAMPAIGN_CANCEL)],
                ]),
            )
        else:
            _, raw_id, nonce = data.rsplit(":", 2)
            pending = (await state.get_data()).get(_CAMPAIGN_EXECUTION_KEY)
            if (not raw_id.isascii() or not raw_id.isdecimal() or not isinstance(pending, list) or len(pending) != 5
                    or pending[:4] != [ctx.uid, int(raw_id), message.message_id, nonce] or pending[4] <= int(time())):
                raise ValueError("Подтверждение отсутствует или истекло.")
            await state.update_data({_CAMPAIGN_EXECUTION_KEY: None})
            await safe_answer_callback(cb, "Проверяю состояние в Директе.")
            request_id = int(raw_id)
            result = await asyncio.to_thread(execute_campaign_change, request_id=request_id, actor=ctx.uid)
            label = {"verified": "Состояние подтверждено", "blocked": "Изменение не выполнено",
                     "unknown": "Не подтверждено. Проверьте кабинет вручную"}[result["status"]]
            detail = result.get("reason") or result.get("state", "")
            if result.get("moderation"):
                label = "Статус объявления подтверждён"
                detail = {"MODERATION": "На модерации", "ACCEPTED": "Модерация пройдена",
                          "REJECTED": "Отклонено модерацией"}[result["moderation"]]
                detail += ". Показы не подтверждены."
            if result.get("ad_draft_ready"):
                detail = (f"Группа #{result['group_id']}, фраза и объявление #{result['ad_id']} сохранены. "
                          "Модерация и показы не запускались.")
            if result.get("video_uploaded"):
                detail = "Видео готово в Директе. Теперь выберите «Прикрепить готовое видео» для отдельной заявки. Показы не запущены."
            elif result.get("video_upload_status") == "ERROR":
                detail = "Директ сообщил об ошибке обработки видео. Прикрепление невозможно."
            if result.get("video_attached"):
                detail = (f"Видео прикреплено к черновику объявления #{result['ad_id']}. Показы не запущены. "
                          f"{DIRECT_VIDEO_SEARCH_NOTE}")
            if result.get("image_attached"):
                detail = f"Изображение прикреплено к черновику объявления #{result['ad_id']}. Показы не запущены."
            if result.get("draft"):
                detail = f"Создан выключенный черновик #{result['campaign_id']}. Объявления не опубликованы."
            upload_keyboard = None
            if result.get("video_upload"):
                rows = []
                if result.get("video_uploaded"):
                    rows.append([InlineKeyboardButton(text="Прикрепить готовое видео",
                        callback_data=f"admin:growth:autopilot:video:pick:{result['campaign_id']}")])
                elif result["status"] == "unknown":
                    rows.append([InlineKeyboardButton(text="Сверить обработку видео",
                        callback_data=f"admin:growth:autopilot:apply:recheck:{request_id}")])
                rows.append([InlineKeyboardButton(text="К управлению рекламой",
                            callback_data="admin:growth:autopilot:campaigns")])
                upload_keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
            if upload_keyboard is None:
                await safe_edit(cb, f"Заявка #{request_id}: {label}.\n{detail}")
            else:
                await safe_edit(cb, f"Заявка #{request_id}: {label}.\n{detail}", reply_markup=upload_keyboard)
    except (ValueError, PermissionError) as exc:
        await _alert_failure(cb, exc)
    except (GrowthApplyGatewayUnavailable, sqlite3.Error, OSError):
        await safe_answer_callback(cb, "Исполнение не подтверждено. Проверьте кабинет.", show_alert=True)
    return True


_DIRECT_REPORT = "admin:growth:autopilot:direct"
_DIRECT_REPORT_BACK = "admin:growth:autopilot:report:today"


def _direct_report_button(text: str, suffix: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"{_DIRECT_REPORT}:{suffix}")


async def _show_direct_choices(
    cb: CallbackQuery, ctx: AdminCtx, days: str, offset: int,
) -> None:
    from services.growth_autopilot import list_provider_report_campaigns
    from services.growth_yandex_campaigns import CampaignUnconfirmed

    rows = []
    try:
        choices, has_next = await asyncio.to_thread(list_provider_report_campaigns, staff_id=ctx.uid, offset=offset)
        rows = [[_direct_report_button(f"{name or 'Без названия'} · #{campaign_id}", f"{days}:{campaign_id}")]
                for campaign_id, name in choices]
        text = ("Выберите кампанию для сверки настроек" if days == "config" else f"Выберите кампанию Директа · {days} дн.") if choices else "На этой странице нет доступных кампаний."
        pages = []
        if offset:
            pages.append(_direct_report_button("← Назад", f"list:{days}:{offset - 8}"))
        if has_next:
            pages.append(_direct_report_button("Далее →", f"list:{days}:{offset + 8}"))
        if pages:
            rows.append(pages)
    except (ValueError, CampaignUnconfirmed, PermissionError) as exc:
        text = str(exc)
    rows.append([InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data=_DIRECT_REPORT_BACK)])
    await safe_edit(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


def _private_callback(cb: CallbackQuery) -> bool:
    return getattr(getattr(getattr(cb, "message", None), "chat", None), "type", None) == "private"


async def _show_direct_report(cb: CallbackQuery, ctx: AdminCtx, data: str) -> bool:
    from services.growth_autopilot import build_provider_campaign_report
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignSelectionRequired, CampaignUnconfirmed, bounded_int

    if not _private_callback(cb):
        await safe_answer_callback(cb, "Рекламные данные доступны только в личном чате с ботом.", show_alert=True)
        return True
    if data == f"{_DIRECT_REPORT}:month":
        from services.growth_autopilot import build_provider_monthly_spend_report

        rows = [[InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data=_DIRECT_REPORT_BACK)]]
        try:
            text, threshold_reached = await asyncio.to_thread(build_provider_monthly_spend_report, staff_id=ctx.uid)
            if threshold_reached and (ctx.is_superadmin or GROWTH_AD_PAUSE_PERMISSION in (ctx.allowed_perms or set())):
                rows.insert(0, [_pause_campaign_button()])
        except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
            text = str(exc)
        await safe_edit(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return True
    parts = data.removeprefix(_DIRECT_REPORT + ":").split(":")
    if parts[0] == "config" or (parts[:2] == ["list", "config"]):
        from services.growth_autopilot import build_provider_configuration_review

        if getattr(getattr(cb, "from_user", None), "id", None) != ctx.uid:
            await safe_answer_callback(cb, "Нет доступа к рекламным отчётам.", show_alert=True)
            return True
        if len(parts) == 3 and parts[:2] == ["list", "config"] and parts[2].isascii() and parts[2].isdigit() and len(parts[2]) <= 4:
            await _show_direct_choices(cb, ctx, "config", int(parts[2]))
            return True
        rows = [[_direct_report_button("Выбрать кампанию", "list:config:0")],
                [InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data=_DIRECT_REPORT_BACK)]]
        try:
            if len(parts) != 2 or parts[0] != "config":
                raise CampaignBlocked("Выберите кампанию для сверки настроек.")
            cid = bounded_int(parts[1])
            text = await asyncio.to_thread(build_provider_configuration_review, staff_id=ctx.uid, campaign_id=cid)
            rows.insert(0, [_direct_report_button("Обновить сверку", f"config:{cid}")])
            rows.insert(1, [InlineKeyboardButton(text="История модерации", callback_data=f"admin:growth:autopilot:mod:{cid}:0")])
        except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
            text = str(exc)
            text += "\nСверка не подтверждена. Никаких изменений."
        except (OSError, sqlite3.Error):
            text = "Не удалось подтвердить рекламные настройки. Никаких изменений."
        except RuntimeError:
            text = "Сверка рекламных настроек временно недоступна. Никаких изменений."
        await safe_edit_report(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return True
    if parts[0] == "compare" and len(parts) in (2, 3) and parts[1] in {"7", "30"}:
        from services.growth_autopilot import build_provider_campaign_review
        days = parts[1]
        rows = [[_direct_report_button("К отчёту", ":".join(parts[1:]))]]
        try:
            cid = bounded_int(parts[2]) if len(parts) == 3 else None
            text, pause_id = await asyncio.to_thread(build_provider_campaign_review, staff_id=ctx.uid,
                                                      campaign_id=cid, days=int(days))
            if pause_id and (ctx.is_superadmin or GROWTH_AD_PAUSE_PERMISSION in (ctx.allowed_perms or set())):
                rows.insert(0, [InlineKeyboardButton(text="Проверить заявку на остановку",
                    callback_data=f"admin:growth:autopilot:pause:pick:{pause_id}")])
        except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
            text = str(exc)
        rows.append([InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data=_DIRECT_REPORT_BACK)])
        await safe_edit(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return True
    if len(parts) == 3 and parts[0] == "list" and parts[1] in {"1", "7", "30"} and parts[2].isascii() and parts[2].isdigit():
        await _show_direct_choices(cb, ctx, parts[1], int(parts[2]))
        return True
    days = parts[0]
    if len(parts) > 2 or days not in {"1", "7", "30"}:
        await safe_answer_callback(cb, "Выберите 1, 7 или 30 завершённых дней.", show_alert=True)
        return True
    campaign_id = None
    can_compare = False
    try:
        campaign_id = bounded_int(parts[1]) if len(parts) == 2 else None
        text = await asyncio.to_thread(build_provider_campaign_report, staff_id=ctx.uid, days=int(days), campaign_id=campaign_id)
        can_compare = days in {"7", "30"}
    except CampaignSelectionRequired:
        await _show_direct_choices(cb, ctx, days, 0)
        return True
    except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
        text = str(exc)
    rows = [[_direct_report_button(f"{n} дн.", f"{n}:{campaign_id}" if campaign_id else str(n)) for n in (1, 7, 30)]]
    if can_compare:
        rows.append([_direct_report_button("Сравнить с предыдущим периодом", f"compare:{days}:{campaign_id}" if campaign_id else f"compare:{days}")])
    rows.append([_direct_report_button("Сверить объявление и таргетинг", f"config:{campaign_id}" if campaign_id else "list:config:0")])
    rows.append([InlineKeyboardButton(text="История модерации", callback_data=f"admin:growth:autopilot:mod:{campaign_id}:0" if campaign_id else "admin:growth:autopilot:mod:list:0")])
    if campaign_id:
        rows.append([_direct_report_button("Выбрать другую кампанию", f"list:{days}:0")])
    rows.append([InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data=_DIRECT_REPORT_BACK)])
    await safe_edit(cb, f"Growth Autopilot · фактические данные\n\n{text}", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    return True


_MODERATION_HISTORY = "admin:growth:autopilot:mod:"
_MODERATION_READ = "admin:growth:autopilot:mr:"



def _moderation_page_button(text: str, suffix: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=_MODERATION_HISTORY + suffix)


async def _show_moderation_history(cb: CallbackQuery, ctx: AdminCtx, data: str) -> bool:
    from services.growth_apply_gateway import moderation_history_campaigns, moderation_history_page, observe_reviewed_moderation
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, bounded_int
    from services.admin_growth_materials import format_moderation_history, format_moderation_observation

    if not _private_callback(cb) or getattr(getattr(cb, "from_user", None), "id", None) != ctx.uid:
        await safe_answer_callback(cb, "История модерации доступна только в личном чате с ботом.", show_alert=True)
        return True
    # A provider verification is deliberately read twice and can exceed the
    # callback acknowledgement deadline. Stop the client's spinner once,
    # before any storage/network work; the final report is still fail-closed.
    if data.startswith(_MODERATION_READ):
        await safe_answer_callback(cb, "Проверяю статус объявления…")
    else:
        await safe_answer_callback(cb)
    rows = [[_moderation_page_button("Выбрать кампанию", "list:0")],
            [InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data=_DIRECT_REPORT_BACK)]]
    try:
        if data.startswith(_MODERATION_READ):
            request_id = bounded_int(data.removeprefix(_MODERATION_READ))
            view = await asyncio.to_thread(observe_reviewed_moderation, staff_id=ctx.uid, request_id=request_id)
            cid = view["campaign_id"]
            text = format_moderation_observation(view)
            rows.insert(0, [InlineKeyboardButton(text="Обновить проверку", callback_data=f"{_MODERATION_READ}{request_id}")])
            rows.insert(1, [_moderation_page_button("К истории кампании", f"{cid}:0")])
        else:
            parts = data.removeprefix(_MODERATION_HISTORY).split(":")
            if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdecimal() or len(parts[1]) > 18:
                raise CampaignBlocked("Выберите страницу истории модерации.")
            cursor = int(parts[1])
            if parts[0] == "list":
                ids, more = await asyncio.to_thread(moderation_history_campaigns, staff_id=ctx.uid, offset=cursor)
                rows = [[_moderation_page_button(f"Кампания #{cid}", f"{cid}:0")] for cid in ids] + rows[1:]
                navigation = []
                if cursor:
                    navigation.append(_moderation_page_button("← Назад", f"list:{cursor-8}"))
                if more:
                    navigation.append(_moderation_page_button("Далее →", f"list:{cursor+8}"))
                if navigation:
                    rows.insert(-1, navigation)
                text = "📋 История модерации · выберите кампанию" if ids else "На этой странице нет разрешённых кампаний."
            else:
                cid = bounded_int(parts[0])
                history, next_cursor = await asyncio.to_thread(moderation_history_page, staff_id=ctx.uid, campaign_id=cid, before_id=cursor)
                text = format_moderation_history(cid, history)
                for item in history:
                    rid = item["request_id"]
                    if item["complete"]:
                        rows.insert(-2, [InlineKeyboardButton(text=f"Проверить в Директе #{rid}", callback_data=f"{_MODERATION_READ}{rid}")])
                navigation = []
                if cursor:
                    navigation.append(_moderation_page_button("К началу", f"{cid}:0"))
                if next_cursor:
                    navigation.append(_moderation_page_button("Далее →", f"{cid}:{next_cursor}"))
                if navigation:
                    rows.insert(-2, navigation)
    except (CampaignBlocked, CampaignUnconfirmed, PermissionError) as exc:
        text = f"{exc}\nНичего не отправлялось на модерацию повторно."
    except (OSError, sqlite3.Error):
        text = "Не удалось прочитать историю модерации. Повторной отправки не было."
    except RuntimeError:
        text = "История модерации временно недоступна. Повторной отправки не было."
    await safe_edit_report(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    return True


_TARIFF_REVIEW = "admin:growth:autopilot:tariff_review"
_TARIFF_REVIEW_BACK = "admin:growth:autopilot:campaigns"


async def _show_tariff_review(cb: CallbackQuery, ctx: AdminCtx, data: str) -> bool:
    from services.growth_apply_gateway import GrowthApplyGatewayUnavailable, campaign_tariff_review
    from services.admin_growth_materials import format_tariff_review

    if not _private_callback(cb):
        await safe_answer_callback(cb, "Рекламные данные доступны только в личном чате с ботом.", show_alert=True)
        return True
    raw = data.removeprefix(_TARIFF_REVIEW + ":")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 4:
        await safe_answer_callback(cb, "Выберите страницу проверки.", show_alert=True)
        return True
    offset = int(raw)
    buttons = [[InlineKeyboardButton(text="К управлению рекламой", callback_data=_TARIFF_REVIEW_BACK)]]
    try:
        results, more = await asyncio.to_thread(campaign_tariff_review, actor=ctx.uid, offset=offset)
    except PermissionError as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
        return True
    except (ValueError, sqlite3.Error, GrowthApplyGatewayUnavailable):
        await safe_edit(cb, "Проверка записей о ценах недоступна. Актуальность рекламы не подтверждена.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        return True
    text = format_tariff_review(results)
    nav = []
    if offset:
        nav.append(InlineKeyboardButton(text="← Назад", callback_data=f"{_TARIFF_REVIEW}:{offset - 8}"))
    if more:
        nav.append(InlineKeyboardButton(text="Далее →", callback_data=f"{_TARIFF_REVIEW}:{offset + 8}"))
    if nav:
        buttons.insert(0, nav)
    if ctx.is_superadmin or GROWTH_AD_PAUSE_PERMISSION in (ctx.allowed_perms or set()):
        buttons.insert(0, [_pause_campaign_button()])
    await safe_edit(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    return True


def _pause_campaign_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="Заявка на остановку", callback_data="admin:growth:autopilot:pause:list:0")


async def _show_commercial_provider_read(cb: CallbackQuery, ctx: AdminCtx, data: str, period: str) -> bool:
    """Explicit, private read buttons. Never call provider write methods."""
    if not _private_callback(cb):
        await safe_answer_callback(cb, "Рекламные данные доступны только в личном чате.", show_alert=True)
        return True
    from services.growth_apply_gateway import GrowthApplyGatewayUnavailable
    from services.growth_yandex_campaigns import CampaignUnconfirmed

    rows = []
    try:
        if ":metrika:" in data:
            from services.growth_conversion_runtime_report import build_metrika_admin_report
            text = await asyncio.to_thread(build_metrika_admin_report, period, staff_id=ctx.uid)
            rows.append([InlineKeyboardButton(text="Настроить нейтральные цели", callback_data="admin:growth:autopilot:mg:setup")])
        elif ":insights:" in data:
            from services.growth_apply_gateway import read_provider_campaign_insights

            campaign_id = int(data.rsplit(":", 1)[-1])
            report = await asyncio.to_thread(read_provider_campaign_insights, staff_id=ctx.uid,
                                             provider="yandex_direct", campaign_id=campaign_id, days=7)
            lines = [f"Директ · кампания #{campaign_id}", f"Период: {report['since']} — {report['until']}",
                     f"Состояние: {report.get('state')} / модерация: {report.get('moderation')}",
                     "Статистика фактических показов/кликов; не подтверждение покупок."]
            for key, label in (("totals", "Итого"), ("ad_performance", "Объявления"),
                               ("keyword_performance", "Ключевые слова"), ("placement_performance", "Площадки")):
                values = report.get(key)
                if isinstance(values, dict):
                    values = [values]
                lines.append(label + ":")
                if not values:
                    lines.append("— Нет подтверждённых строк.")
                for item in (values or [])[:5]:
                    dimension = item.get("ad_id") or item.get("criterion_id") or item.get("placement") or "итого"
                    label_value = " ".join(str(dimension).split())[:80].translate(str.maketrans("<>&","‹›＆"))
                    lines.append(f"— {label_value}: показы {item.get('impressions')}, клики {item.get('clicks')}, расход (коп.) {item.get('spend_minor')}, CTR {item.get('ctr_pct') if item.get('ctr_pct') is not None else '—'}, CPC (коп.) {item.get('cpc_minor') if item.get('cpc_minor') is not None else '—'}")
                if len(values or []) > 5:
                    lines.append("Показаны первые 5 строк.")
            text = "\n".join(lines)
        elif data.endswith(":vkads"):
            from services.growth_autopilot import _require_provider_report
            from services.growth_vk_campaigns import configuration_status

            _require_provider_report(ctx.uid)
            vk = configuration_status()
            text = ("VK Реклама · готовность интеграции\n"
                    f"Включена: {vk.get('enabled')}; реквизиты настроены: {vk.get('credentials_configured')}.\n"
                    f"Статус: {vk.get('state', 'CONTRACT_UNVERIFIED')}.\n"
                    "Контракт API пока не подтверждён. Чтение и запись заблокированы.\n"
                    "Личность кабинета, кампании, валюта и фактические расходы (НДС и комиссии) не подтверждены. "
                    "Расходы неизвестны; это не ноль. Эта проверка не отправляет запросов в рекламный кабинет.")

        else:
            from services.growth_apply_gateway import read_provider_campaign_inventory

            provider = "yandex_direct"
            offset = 0 if provider == "vk_ads" else int(data.rsplit(":", 1)[-1])
            if offset < 0 or offset > 50 or offset % 8:
                raise ValueError("Некорректная страница.")
            inventory = await asyncio.to_thread(read_provider_campaign_inventory, staff_id=ctx.uid, provider=provider)
            campaigns = inventory.get("campaigns")
            if not isinstance(campaigns, list):
                raise ValueError("Инвентарь не подтверждён.")
            text = f"Рекламный инвентарь · {provider}\nКампаний: {len(campaigns)}. Чтение без запуска рекламы."
            for campaign in campaigns[offset:offset+8]:
                cid = int(campaign["campaign_id"])
                label = str(campaign.get("name") or "")[:35].translate(str.maketrans("<>&","‹›＆"))
                text += f"\n#{cid} · {label} · {campaign.get('state') or 'не подтверждено'}"
                if provider == "yandex_direct" and campaign.get("manageable"):
                    rows.append([InlineKeyboardButton(text=f"#{cid} · {label}",
                        callback_data=f"admin:growth:autopilot:insights:{cid}")])
                else:
                    text += " (только инвентарь)"
            nav = []
            if offset:
                nav.append(InlineKeyboardButton(text="← Назад", callback_data=f"admin:growth:autopilot:inv:{offset-8}"))
            if offset+8 < len(campaigns):
                nav.append(InlineKeyboardButton(text="Далее →", callback_data=f"admin:growth:autopilot:inv:{offset+8}"))
            if nav:
                rows.append(nav)
    except (CampaignUnconfirmed, GrowthApplyGatewayUnavailable, ValueError):
        text = "Рекламные данные недоступны или не подтверждены. Проверьте конфигурацию и права. Никаких изменений не сделано."
    except (sqlite3.Error, OSError):
        text = "Источник рекламных данных недоступен или нет прав доступа. Никаких изменений не сделано."
    rows.append([InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data=f"admin:growth:autopilot:report:{period}")])
    await safe_edit_report(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    return True


async def _show_provider_readiness(cb: CallbackQuery, ctx: AdminCtx, data: str) -> bool:
    if not _private_callback(cb):
        await safe_answer_callback(cb, "Только личный чат.", show_alert=True)
        return True
    from services.growth_provider_readiness import build_provider_readiness_snapshot, format_provider_readiness

    probe = {"setup": "", "direct": "yandex_direct", "metrika": "yandex_metrika", "vk": "vk_ads", "vkreport": "vk_report", "vkhistory": "vk_history"}.get(data.rsplit(":", 1)[-1])
    if probe is None:
        return False
    try:
        result = await asyncio.to_thread(build_provider_readiness_snapshot, ctx.uid, probe)
    except PermissionError:
        await safe_answer_callback(cb, "Нет доступа или конфигурация изменилась.", show_alert=True)
        return True
    except (ValueError, sqlite3.Error, OSError):
        await safe_answer_callback(cb, "Проверка недоступна. Изменений нет.", show_alert=True)
        return True
    rows = [[InlineKeyboardButton(text="Проверить Директ", callback_data="admin:growth:autopilot:connect:direct")],
            [InlineKeyboardButton(text="Проверить Метрику", callback_data="admin:growth:autopilot:connect:metrika")],
            [InlineKeyboardButton(text="Проверить VK Рекламу", callback_data="admin:growth:autopilot:connect:vk")],
            [InlineKeyboardButton(text="Статистика VK за 7 дней", callback_data="admin:growth:autopilot:connect:vkreport")],
            [InlineKeyboardButton(text="История снимков VK", callback_data="admin:growth:autopilot:connect:vkhistory")],
            [InlineKeyboardButton(text="Обновить настройки", callback_data="admin:growth:autopilot:connect:setup")],
            [InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data="admin:growth:autopilot:report:today")]]
    await safe_edit_report(cb, format_provider_readiness(result), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    return True


async def _show_funding(cb: CallbackQuery, ctx: AdminCtx, *, probe_direct: bool = False, probe_forecast: bool = False, probe_vk: bool = False) -> bool:
    if not _private_callback(cb):
        await safe_answer_callback(cb, "Только личный чат.", show_alert=True)
        return True
    from services.admin_growth_funding_ui import read_funding_view, format_funding_view
    from services.growth_funding_requests import FundingRequestBlocked

    try:
        snapshot = await asyncio.to_thread(read_funding_view, ctx.uid, probe_direct=probe_direct, probe_forecast=probe_forecast, probe_vk=probe_vk)
    except PermissionError:
        await safe_answer_callback(cb, "Нет доступа.", show_alert=True)
        return True
    except (FundingRequestBlocked, sqlite3.Error, OSError):
        await safe_answer_callback(cb, "Данные пополнения недоступны.", show_alert=True)
        return True
    rows = [[InlineKeyboardButton(text="Открыть " + row["title"], url=row["official_cabinet_url"])]
            for row in snapshot["providers"] if row["official_cabinet_url"]]
    rows.append([InlineKeyboardButton(text="Проверить баланс Директа", callback_data="admin:growth:autopilot:funding:direct")])
    rows.append([InlineKeyboardButton(text="Проверить баланс VK", callback_data="admin:growth:autopilot:funding:vk")])
    rows.append([InlineKeyboardButton(text="Прогноз расхода Директа", callback_data="admin:growth:autopilot:funding:forecast")])
    rows.append([InlineKeyboardButton(text="Коммерческий отчёт и ограничения", callback_data="admin:growth:autopilot:funding:advisory")])
    rows.append([InlineKeyboardButton(text="Обновить историю", callback_data="admin:growth:autopilot:funding")])
    from handlers.admin_shared_growth_budget import menu_button as budget_button
    rows.append([budget_button()])
    rows.append([InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data="admin:growth:autopilot:report:today")])
    await safe_edit_report(cb, format_funding_view(snapshot, include_urls=False),
                           reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    return True


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx, log) -> bool:
    del log
    data = str(getattr(cb, "data", "") or "")
    period = _period_from_callback(data)

    from handlers import admin_growth_placement_preview, admin_shared_growth_budget, admin_metrika_goals

    if data.startswith(admin_metrika_goals.PREFIX + ":"):
        return await admin_metrika_goals.run(cb, state, ctx)

    if data.startswith(admin_shared_growth_budget.PREFIX + ":"):
        return await admin_shared_growth_budget.run(cb, state, ctx)

    if data == admin_growth_placement_preview.PREFIX or data.startswith(admin_growth_placement_preview.PREFIX + ":"):
        return await admin_growth_placement_preview.run(cb, ctx)

    if data == "admin:growth:autopilot:funding:advisory":
        from services.growth_autopilot import build_owner_autopilot_report

        if not _private_callback(cb) or cb.from_user.id != ctx.uid:
            await safe_answer_callback(cb, "Только личный чат владельца.", show_alert=True)
            return True
        try:
            text = await asyncio.to_thread(build_owner_autopilot_report, ctx.uid)
        except PermissionError:
            await safe_answer_callback(cb, "Нет доступа.", show_alert=True)
            return True
        except (sqlite3.Error, OSError, ValueError):
            await safe_answer_callback(cb, "Данные недоступны.", show_alert=True)
            return True
        await safe_edit_report(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="К балансу и пополнению", callback_data="admin:growth:autopilot:funding")]]))
        return True

    if data in {"admin:growth:autopilot:funding", "admin:growth:autopilot:funding:direct", "admin:growth:autopilot:funding:forecast", "admin:growth:autopilot:funding:vk"}:
        return await _show_funding(cb, ctx, probe_direct=data.endswith(":direct"), probe_forecast=data.endswith(":forecast"), probe_vk=data.endswith(":vk"))

    if data.startswith("admin:growth:autopilot:connect:"):
        return await _show_provider_readiness(cb, ctx, data)

    if data.startswith(("admin:growth:autopilot:metrika:", "admin:growth:autopilot:inv:",
                        "admin:growth:autopilot:insights:")) or data == "admin:growth:autopilot:vkads":
        return await _show_commercial_provider_read(cb, ctx, data, period)

    if data == "admin:growth:autopilot:spend":
        if not _private_callback(cb):
            await safe_answer_callback(cb, "Коммерческие данные доступны только в личном чате.", show_alert=True)
            return True
        from services.growth_autopilot import _require_provider_report
        from services.growth_budget_reservations import budget_snapshot, format_budget_snapshot

        try:
            await asyncio.to_thread(_require_provider_report, ctx.uid)
            text = await asyncio.to_thread(lambda: format_budget_snapshot(budget_snapshot()))
        except PermissionError:
            await safe_answer_callback(cb, "Нет доступа к денежному резерву.", show_alert=True)
            return True
        await safe_edit_report(cb, text, reply_markup=_kb(period))
        return True

    if data == "admin:growth:autopilot:cycle":
        if not _private_callback(cb):
            await safe_answer_callback(cb, "Коммерческие данные доступны только в личном чате.", show_alert=True)
            return True
        from services.growth_autopilot import build_growth_cycle_report

        await safe_edit_report(cb, await asyncio.to_thread(build_growth_cycle_report), reply_markup=_kb(period))
        return True

    if data.startswith(("admin:growth:autopilot:apply:run:", "admin:growth:autopilot:apply:go:")):
        return await _handle_campaign_execution(cb, state, ctx, data)
    if data == _CAMPAIGN_CANCEL:
        await state.update_data({_CAMPAIGN_EXECUTION_KEY: None})
        await safe_edit(cb, "Действие отменено. Запрос в Директ не отправлен.", reply_markup=_kb(period))
        return True
    if data.startswith(_TARIFF_REVIEW + ":"):
        return await _show_tariff_review(cb, ctx, data)
    if data.startswith((_MODERATION_HISTORY, _MODERATION_READ)):
        return await _show_moderation_history(cb, ctx, data)
    if data.startswith(_DIRECT_REPORT + ":"):
        return await _show_direct_report(cb, ctx, data)
    if data.startswith("admin:growth:autopilot:apply:recheck:"):
        if not _private_callback(cb):
            await safe_answer_callback(cb, "Сверка доступна только в личном чате с ботом.", show_alert=True)
            return True
        from services.growth_apply_gateway import GrowthApplyGatewayUnavailable, reconcile_campaign_change
        from services.growth_yandex_campaigns import DIRECT_VIDEO_SEARCH_NOTE, CampaignUnconfirmed, bounded_int

        try:
            request_id = bounded_int(data.rsplit(":", 1)[-1])
            evidence = await asyncio.to_thread(reconcile_campaign_change, request_id=request_id, actor=ctx.uid)
        except (ValueError, CampaignUnconfirmed, PermissionError) as exc:
            await _alert_failure(cb, exc)
        except (GrowthApplyGatewayUnavailable, sqlite3.Error, OSError):
            await safe_answer_callback(cb, "Не удалось записать сверку. Повтора не будет.", show_alert=True)
        else:
            detail = ""
            if "weekly_budget_minor" in evidence:
                rubles, kopecks = divmod(evidence["weekly_budget_minor"], 100)
                detail = f" Недельный бюджет: {rubles}.{kopecks:02d} ₽."
            if evidence.get("draft"):
                subject = f"выключенный черновик кампании #{evidence['campaign_id']} найден.{detail}"
            elif evidence.get("ad_draft_ready"):
                subject = (f"выключенный черновик объявления #{evidence['ad_id']} в группе #{evidence['group_id']} найден. "
                           "Сверка не отправляет черновик на модерацию.")
                if evidence.get("price_recheck_required"):
                    subject += " Подтвердить актуальную цену не удалось. Подготовьте новый черновик перед модерацией."
            elif evidence.get("video_uploaded"):
                subject = "видео готово. Выберите «Прикрепить готовое видео» для отдельной заявки."
            elif evidence.get("video_upload_status") == "ERROR":
                subject = "ошибка обработки видео; прикрепление невозможно."
            elif evidence.get("video_attached"):
                subject = f"видео прикреплено к черновику объявления #{evidence['ad_id']}. {DIRECT_VIDEO_SEARCH_NOTE}"
            elif evidence.get("image_attached"):
                subject = f"изображение прикреплено к черновику объявления #{evidence['ad_id']}."
            elif evidence.get("moderation"):
                status = {"MODERATION": "на модерации", "ACCEPTED": "принято модерацией",
                          "REJECTED": "отклонено модерацией"}[evidence["moderation"]]
                subject = f"объявление #{evidence['ad_id']} {status}. Фактические показы не подтверждены."
            elif evidence.get("state") == "ON":
                subject = (f"кампания #{evidence['campaign_id']} сейчас включена.{detail} "
                           "Фактические показы этой сверкой не подтверждены.")
            else:
                subject = f"кампания #{evidence['campaign_id']} остановлена.{detail}"
            markup = _kb(period)
            if evidence.get("video_uploaded"):
                markup.inline_keyboard.insert(0, [InlineKeyboardButton(text="Прикрепить готовое видео",
                    callback_data=f"admin:growth:autopilot:video:pick:{evidence['campaign_id']}")])
            await safe_edit(
                cb, f"Директ подтвердил: {subject} Это сверка текущего состояния. Повторное действие не отправлялось.",
                reply_markup=markup,
            )
        return True
    if data.startswith("admin:growth:autopilot:draft:"):
        from handlers.admin_campaign_draft import run as run_draft

        return await run_draft(cb, state, ctx)
    if data.startswith("admin:growth:autopilot:launch:"):
        from handlers.admin_campaign_launch import run as run_launch

        return await run_launch(cb, state, ctx)
    if data.startswith("admin:growth:autopilot:video:"):
        from handlers.admin_campaign_video import run as run_video

        return await run_video(cb, state, ctx)
    if data.startswith("admin:growth:autopilot:prep:"):
        from handlers.admin_campaign_prepare import run as run_prepare

        return await run_prepare(cb, state, ctx)
    if data.startswith(("admin:growth:autopilot:pause:", "admin:growth:autopilot:resume:", "admin:growth:autopilot:budget:")):
        from handlers.admin_campaign_controls import run as run_controls

        return await run_controls(cb, state, ctx)
    if data == "admin:growth:autopilot:campaigns":
        from services.growth_apply_gateway import CAMPAIGN_STATE_RECONCILIATION_ACTIONS, campaign_action_permission

        snapshot = await asyncio.to_thread(_apply_snapshot_builder())
        keyboard = _kb(period)
        create_perm = campaign_action_permission("campaign_create")
        if ctx.is_superadmin or create_perm in (ctx.allowed_perms or set()):
            keyboard.inline_keyboard.insert(0, [
                InlineKeyboardButton(text="Новый черновик Директа", callback_data="admin:growth:autopilot:draft:start")
            ])
        prepare_perm = campaign_action_permission("ad_draft_prepare")
        if ctx.is_superadmin or prepare_perm in (ctx.allowed_perms or set()):
            keyboard.inline_keyboard.insert(0, [
                InlineKeyboardButton(text="Подготовить объявление", callback_data="admin:growth:autopilot:prep:list:0")
            ])
        launch_perm = campaign_action_permission("campaign_launch")
        if ctx.is_superadmin or launch_perm in (ctx.allowed_perms or set()):
            keyboard.inline_keyboard.insert(0, [
                InlineKeyboardButton(text="Заявка на модерацию", callback_data="admin:growth:autopilot:launch:list:0")
            ])
        if ctx.is_superadmin or GROWTH_AD_PAUSE_PERMISSION in (ctx.allowed_perms or set()):
            keyboard.inline_keyboard.insert(0, [_pause_campaign_button()])
        for action_key, action, label in [
            ("resume", "campaign_resume", "Заявка на возобновление"),
            ("budget", "budget_change", "Изменить недельный бюджет"),
            ("video", "creative_attach", "Прикрепить готовое видео"),
        ]:
            if ctx.is_superadmin or campaign_action_permission(action) in (ctx.allowed_perms or set()):
                keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(
                    text=label, callback_data=f"admin:growth:autopilot:{action_key}:list:0",
                )])
        if ctx.is_superadmin or any(campaign_action_permission(action) in (ctx.allowed_perms or set())
                                    for action in ("campaign_launch", "campaign_resume", "creative_attach", "campaign_pause")):
            keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(
                text="🏷 Проверка цен в рекламе", callback_data=f"{_TARIFF_REVIEW}:0",
            )])
        visible = list({row["id"]: row for row in (list(snapshot.get("reconciliation") or []) + list(snapshot.get("latest") or []))}.values())
        for row in reversed(visible):
            right = campaign_action_permission(row["action_type"])
            if row["target_platform"] == "yandex_metrika" and right and (ctx.is_superadmin or right in (ctx.allowed_perms or set())):
                if row.get("metrika_goal_reconciliation"):
                    keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(
                        text=f"Сверить цель Метрики #{row['id']}", callback_data=f"admin:growth:autopilot:mg:check:{row['id']}")])
                elif row["status"] == "approved" and not row.get("execution_status"):
                    keyboard.inline_keyboard.insert(0, [InlineKeyboardButton(
                        text=f"Проверить цель Метрики #{row['id']}", callback_data=f"admin:growth:autopilot:mg:run:{row['id']}")])
            if (
                (row.get("execution_status") == "unknown" or row.get("video_upload_reconciliation")) and row["target_platform"] == "yandex_direct"
                and (row["action_type"] in CAMPAIGN_STATE_RECONCILIATION_ACTIONS
                     or row.get("attachment_reconciliation") or row.get("draft_reconciliation")
                     or row.get("prepared_ad_reconciliation") or row.get("video_upload_reconciliation")
                     or (ctx.is_superadmin and row.get("owner_draft_lookup")))
                and (ctx.is_superadmin or right in (ctx.allowed_perms or set()))
            ):
                keyboard.inline_keyboard.insert(0, [
                    InlineKeyboardButton(text=f"Сверить в Директе #{row['id']}",
                                         callback_data=f"admin:growth:autopilot:apply:recheck:{row['id']}")
                ])
            if (
                row["status"] == "approved" and row["target_platform"] == "yandex_direct"
                and not row.get("execution_status") and right
                and (ctx.is_superadmin or right in (ctx.allowed_perms or set()))
            ):
                keyboard.inline_keyboard.insert(0, [
                    InlineKeyboardButton(text=f"Проверить заявку #{row['id']}",
                                         callback_data=f"admin:growth:autopilot:apply:run:{row['id']}")
                ])
        await safe_edit(
            cb,
            "📣 Управление рекламой · Яндекс Директ\n\n"
            "/ad_request draft ГГГГ-ММ-ДД БЮДЖЕТ НАЗВАНИЕ — создать выключенный черновик\n\n"
            "Для существующих кампаний из списка разрешённых:\n"
            "/ad_request prepare ID РЕГИОН БЮДЖЕТ СТАВКА ФРАЗА | ЗАГОЛОВОК | ТЕКСТ — создать группу и объявление без показов\n"
            "/ad_request pause ID — остановить показы\n"
            "/ad_request launch ID БЮДЖЕТ ID_ОБЪЯВЛЕНИЯ — отправить готовый черновик на модерацию\n"
            "/ad_request resume ID БЮДЖЕТ — возобновить показы\n"
            "/ad_request budget ID СТАРЫЙ НОВЫЙ — изменить недельный бюджет остановленной кампании\n"
            "/creative_attach ID ID_ОБЪЯВЛЕНИЯ ID_ЗАДАЧИ — прикрепить изображение из студии к черновику\n"
            "/ad_results ID [1|7|30] — расходы, показы и клики за завершённые дни (по умолчанию 7)\n\n"
            "Суммы в копейках. Сначала заявка и согласование, потом отдельное подтверждение исполнения.",
            reply_markup=keyboard,
        )
        return True

    if data.startswith("admin:growth:autopilot:inbox"):
        text, cards = await asyncio.to_thread(_inbox_builder(), period)
        await safe_edit_report(cb, text, reply_markup=_inbox_kb(period, cards))
        return True

    if data.startswith("admin:growth:autopilot:action:"):
        text = await asyncio.to_thread(_card_builder(), period, _card_id_from_callback(data))
        await safe_edit_report(cb, text, reply_markup=_card_kb(period))
        return True

    if data.startswith("admin:growth:autopilot:studio-catalog:"):
        from handlers.admin import _active_funding_telegram_actor
        from services.growth_conversion_runtime_report import authorize_studio_experiment, build_studio_experiment_catalog
        from types import SimpleNamespace

        # A callback's Message.from_user is the bot; use the actual private
        # callback sender and original chat for the canonical recipient check.
        recipient = SimpleNamespace(from_user=cb.from_user, chat=getattr(cb.message, "chat", None))
        def active_recipient() -> bool:
            return bool(_private_callback(cb) and cb.from_user.id == ctx.uid
                        and _active_funding_telegram_actor(recipient, ctx.uid))
        if not await asyncio.to_thread(active_recipient):
            await safe_answer_callback(cb, "Только личный чат владельца.", show_alert=True)
            return True
        cursor = data.removeprefix("admin:growth:autopilot:studio-catalog:")
        if not cursor.isascii() or not cursor.isdigit() or len(cursor) > 18:
            await safe_answer_callback(cb, "Некорректная страница экспериментов.", show_alert=True)
            return True
        before = int(cursor)
        try:
            text, next_before = await asyncio.to_thread(build_studio_experiment_catalog, staff_id=ctx.uid, before=before)
            if not await asyncio.to_thread(active_recipient):
                return True
            await asyncio.to_thread(authorize_studio_experiment, ctx.uid)
        except (ValueError, PermissionError):
            await safe_answer_callback(cb, "Данные недоступны, никаких изменений.", show_alert=True)
            return True
        except (sqlite3.Error, OSError):
            await safe_answer_callback(cb, "Данные недоступны, никаких изменений.", show_alert=True)
            return True
        rows = []
        if next_before is not None:
            rows.append([InlineKeyboardButton(text="Далее →", callback_data=f"admin:growth:autopilot:studio-catalog:{next_before}")])
        if before:
            rows.append([InlineKeyboardButton(text="К началу", callback_data="admin:growth:autopilot:studio-catalog:0")])
        rows.append([InlineKeyboardButton(text="⬅️ Growth Autopilot", callback_data="admin:growth:autopilot")])
        # Eight bounded entries and fixed text fit one Telegram message.
        await safe_edit_report(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return True

    if data.startswith(("admin:growth:autopilot:creativereview:", "admin:growth:autopilot:creativewindow:", "admin:growth:autopilot:directwindow:")):
        from services.growth_conversion_runtime_report import build_local_creative_review

        if not _private_callback(cb) or cb.from_user.id != ctx.uid:
            await safe_answer_callback(cb, "Рекламные данные доступны только в личном чате с ботом.", show_alert=True)
            return True
        parts = data.split(":")
        direct = parts[3] == "directwindow"
        fixed = direct or parts[3] == "creativewindow"
        if (len(parts) != (7 if fixed else 6) or parts[4] not in _PERIODS
                or not parts[5].isascii() or not parts[5].isdigit() or len(parts[5]) > 4
                or (fixed and parts[6] not in ("24", "168"))):
            await safe_answer_callback(cb, "Некорректная страница анализа.", show_alert=True)
            return True
        page = int(parts[5])
        horizon = int(parts[6]) if fixed else None
        kwargs: dict[str, Any] = {"horizon_hours": horizon} if fixed else {}
        if direct:
            kwargs["entry_kind"] = "direct"
        try:
            text, has_next = await asyncio.to_thread(build_local_creative_review, parts[4], staff_id=ctx.uid, page=page, **kwargs)
        except (ValueError, PermissionError) as exc:
            await safe_answer_callback(cb, str(exc), show_alert=True)
            return True
        except (sqlite3.Error, OSError):
            await safe_answer_callback(cb, "Не удалось прочитать данные анализа.", show_alert=True)
            return True
        except RuntimeError:
            await safe_answer_callback(cb, "Анализ временно недоступен.", show_alert=True)
            return True
        target = "directwindow" if direct else "creativewindow" if fixed else "creativereview"
        suffix = f":{horizon}" if fixed else ""
        rows = _period_buttons(period, target=target)
        for row in rows:
            for button in row:
                button.callback_data += ":0"+suffix
        rows.append([InlineKeyboardButton(text=("✅ " if horizon == hours else "")+label,
                       callback_data=f"admin:growth:autopilot:{'directwindow' if direct else 'creativewindow'}:{period}:0:{hours}")
                     for hours, label in ((24, "Первые 24 ч"), (168, "Первые 7 дней"))])
        if fixed:
            if not direct:
                rows.append([InlineKeyboardButton(text="Накопительный анализ", callback_data=f"admin:growth:autopilot:creativereview:{period}:0")])
            rows.append([InlineKeyboardButton(text="📥 CSV прямых входов" if direct else "📥 CSV равного окна",
                          callback_data=f"admin:growth:autopilot:{'directcsv' if direct else 'windowcsv'}:{period}:{horizon}")])
        navigation = []
        if page:
            navigation.append(InlineKeyboardButton(text="← Назад", callback_data=f"admin:growth:autopilot:{target}:{period}:{page-1}{suffix}"))
        if has_next:
            navigation.append(InlineKeyboardButton(text="Далее →", callback_data=f"admin:growth:autopilot:{target}:{period}:{page+1}{suffix}"))
        if navigation:
            rows.append(navigation)
        if getattr(ctx, "is_superadmin", False) or VISUAL_CREATIVE_PERMISSION in (getattr(ctx, "allowed_perms", None) or set()):
            rows.append([InlineKeyboardButton(text="🎨 Студия креативов", callback_data=VISUAL_CREATIVE_PERMISSION)])
        rows.extend(([InlineKeyboardButton(text="Рекламные ссылки", callback_data="admin:adlinks")],
                     [InlineKeyboardButton(text="⬅️ Conversion Hub", callback_data=f"admin:growth:autopilot:conversions:{period}")]))
        await safe_edit_report(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return True

    if data == f"admin:growth:autopilot:conversioncsv:{period}" or data.startswith(("admin:growth:autopilot:windowcsv:", "admin:growth:autopilot:directcsv:")):
        from services.growth_conversion_runtime_report import build_local_conversion_export

        message = cb.message
        if not isinstance(message, Message) or not _private_callback(cb) or cb.from_user.id != ctx.uid:
            await safe_answer_callback(cb, "Выгрузка доступна только в личном чате с ботом.", show_alert=True)
            return True
        horizon = None
        direct = data.startswith("admin:growth:autopilot:directcsv:")
        if direct or data.startswith("admin:growth:autopilot:windowcsv:"):
            pieces = data.split(":")
            if len(pieces) != 6 or pieces[4] not in _PERIODS or pieces[5] not in ("24", "168"):
                await safe_answer_callback(cb, "Некорректное окно выгрузки.", show_alert=True)
                return True
            horizon = int(pieces[5])
        try:
            kwargs = {"horizon_hours": horizon} if horizon is not None else {}
            if direct:
                kwargs["entry_kind"] = "direct"
            content = await asyncio.to_thread(build_local_conversion_export, period, staff_id=ctx.uid, **kwargs)
        except (ValueError, PermissionError) as exc:
            await safe_answer_callback(cb, str(exc), show_alert=True)
            return True
        except (sqlite3.Error, OSError):
            await safe_answer_callback(cb, "Не удалось прочитать данные для выгрузки.", show_alert=True)
            return True
        except RuntimeError:
            await safe_answer_callback(cb, "Выгрузка временно недоступна.", show_alert=True)
            return True
        try:
            await message.answer_document(
                BufferedInputFile(content, filename=f"metro-local-{'direct-starts' if direct else 'conversions'}-{period}{'-'+str(horizon)+'h' if horizon else ''}.csv"),
                caption="Локальная сверка (UTC). Не загружайте в рекламный кабинет.",
            )
        except (TelegramAPIError, asyncio.TimeoutError):
            await safe_answer_callback(cb, "Доставка выгрузки не подтверждена.", show_alert=True)
        return True

    if data.startswith("admin:growth:autopilot:conversions"):
        if (not _private_callback(cb) or getattr(getattr(cb, "from_user", None), "id", None) != ctx.uid
                or getattr(getattr(cb.message, "chat", None), "id", None) != ctx.uid):
            await safe_answer_callback(cb, "Рекламные данные доступны только в личном чате с ботом.", show_alert=True)
            return True
        try:
            text = await asyncio.to_thread(_conversion_builder(), period, staff_id=ctx.uid)
        except PermissionError:
            await safe_answer_callback(cb, "Нет доступа к рекламным отчётам.", show_alert=True)
            return True
        except (sqlite3.Error, OSError):
            await safe_answer_callback(cb, "Данные конверсий недоступны.", show_alert=True)
            return True
        except (ValueError, RuntimeError):
            await safe_answer_callback(cb, "Данные конверсий недоступны.", show_alert=True)
            return True
        await safe_edit_report(cb, text, reply_markup=_conversion_kb(period))
        return True

    if data.startswith("admin:growth:autopilot:apply:req:"):
        try:
            preview = await asyncio.to_thread(
                _review_preview_builder(),
                request_id=_request_id_from_callback(data),
                admin_id=ctx.uid,
            )
        except PermissionError:
            await safe_answer_callback(cb, "Нет права review Growth Apply.", show_alert=True)
            return True
        except ValueError as exc:
            await _alert_failure(cb, exc)
            return True
        except RuntimeError as exc:
            await _alert_failure(cb, exc)
            return True
        await safe_edit(
            cb,
            _request_text(preview),
            reply_markup=_request_kb(
                period,
                preview,
                can_review=_can_render_review_controls(ctx),
            ),
        )
        return True

    if data.startswith("admin:growth:autopilot:apply:prep:"):
        try:
            prepared = await asyncio.to_thread(
                _review_prepare_builder(),
                request_id=_request_id_from_callback(data),
                decision=_decision_from_callback(data),
                admin_id=ctx.uid,
                owner_private=_private_callback(cb) and getattr(getattr(cb, "from_user", None), "id", None) == ctx.uid,
            )
        except PermissionError:
            await safe_answer_callback(cb, "Нет права review Growth Apply.", show_alert=True)
            return True
        except ValueError as exc:
            await _alert_failure(cb, exc)
            return True
        except RuntimeError as exc:
            await _alert_failure(cb, exc)
            return True
        await safe_edit(
            cb,
            _confirmation_text(prepared),
            reply_markup=_confirmation_kb(period, prepared),
        )
        return True

    if data.startswith("admin:growth:autopilot:apply:confirm:"):
        try:
            result = await asyncio.to_thread(
                _review_consume_builder(),
                token=_token_from_callback(data, "confirm"),
                admin_id=ctx.uid,
                owner_private=_private_callback(cb) and getattr(getattr(cb, "from_user", None), "id", None) == ctx.uid,
            )
        except PermissionError:
            await safe_answer_callback(cb, "Нет права review Growth Apply.", show_alert=True)
            return True
        except ValueError as exc:
            await _alert_failure(cb, exc)
            return True
        except RuntimeError as exc:
            await _alert_failure(cb, exc)
            return True
        request = dict(result.get("request") or {})
        await safe_answer_callback(
            cb,
            f"Заявка #{request.get('id')}: {request.get('status')}",
            show_alert=True,
        )
        await _show_apply_overview(cb, period)
        return True

    if data.startswith("admin:growth:autopilot:apply:cancel:"):
        try:
            await asyncio.to_thread(
                _review_cancel_builder(),
                token=_token_from_callback(data, "cancel"),
                admin_id=ctx.uid,
            )
        except PermissionError:
            await safe_answer_callback(cb, "Нет права review Growth Apply.", show_alert=True)
            return True
        except ValueError as exc:
            await _alert_failure(cb, exc)
            return True
        except RuntimeError as exc:
            await _alert_failure(cb, exc)
            return True
        await _show_apply_overview(cb, period)
        return True

    if data.startswith("admin:growth:autopilot:apply"):
        if state is not None:
            await state.update_data({_CAMPAIGN_EXECUTION_KEY: None})
        await _show_apply_overview(cb, period)
        return True

    text = await asyncio.to_thread(_report_builder(), period)
    await safe_edit_report(cb, text, reply_markup=_kb(period))
    return True
