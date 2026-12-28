"""Presentation of existing verified advertising material history and observations.

No new owner, stored lifecycle state, provider mutation or external disclosure.
"""
from __future__ import annotations

import sqlite3
from typing import Any

_MODERATION_LABELS = {"MODERATION": "На модерации", "ACCEPTED": "Принято", "REJECTED": "Отклонено"}
_SERVING_LABELS = {"ON": "включено", "OFF": "выключено", "SUSPENDED": "остановлено"}

def format_moderation_observation(view: dict[str, Any]) -> str:
    from services.growth_autopilot_core import money_rub_from_minor

    cid, request_id = view["campaign_id"], view["request_id"]
    lines = [f"📋 Кампания #{cid} · заявка #{request_id} · объявление #{view['ad_id']}",
             f"Первоначальный ответ: {_MODERATION_LABELS[view['initial']]}",
             f"Сейчас: {_MODERATION_LABELS[view['moderation']]}",
             f"Кампания: {_SERVING_LABELS[view['campaign_state']]}; объявление: {_SERVING_LABELS[view['ad_state']]}",
             f"Недельный лимит стратегии: {money_rub_from_minor(view['weekly_budget_minor'])} без НДС."]
    if view["weekly_budget_changed"]:
        lines.append("Лимит отличается от исходной заявки. Это не доказательство несогласованного изменения; проверьте историю бюджета.")
    if "video_moderation_confirmed" in view:
        lines.append("Видеодополнение подтверждено." if view["video_moderation_confirmed"] else "Приём видеодополнения не подтверждён.")
    if view["moderation"] == "REJECTED":
        lines.append("Проверьте причины отклонения в Директе, исправьте материал и подготовьте новую заявку. Повторной отправки не было.")
    elif view["moderation"] == "MODERATION":
        lines.append("Дождитесь решения Директа и обновите проверку, не отправляйте объявление повторно.")
    else:
        lines.append("Принятие объявления не доказывает фактические показы или расходы.")
    lines.extend([f"Проверено (UTC): {view['observed_at']}", "Статус относится к совпадающей версии материалов на момент проверки, не обязательно к той же операции модерации.", "Наблюдение записано в историю. Исходная заявка и квитанция не изменены. В Директ отправлялись только запросы чтения."])
    return "\n".join(lines)


def format_moderation_history(cid: int, history: list[dict[str, Any]]) -> str:
    lines = [f"📋 Кампания #{cid} · подтверждённые заявки на модерацию", "Сохранённые ответы, не текущие статусы. Для новой проверки откройте заявку."]
    for item in history:
        rid = item["request_id"]
        if not item["complete"]:
            lines.append(f"#{rid}: доказательство неполное, проверка недоступна.")
            continue
        last = item["last"]
        lines.append(f"#{rid}, объявление #{item['ad_id']}: первоначально {_MODERATION_LABELS[item['initial']]}.")
        if last:
            lines.append(f"Последняя запись: {_MODERATION_LABELS[last['moderation']]} · {last['observed_at']} UTC.")
    if not history:
        lines.append("Подтверждённых заявок на этой странице нет. Это не означает, что в кабинете нет объявлений.")
    return "\n".join(lines)


def format_tariff_review(results: list[dict[str, Any]]) -> str:
    lines = ["🏷 Проверка цен в рекламе", "",
             "Только история подтверждённых действий. Не проверяет текущие показы в кабинете.",
             "Старые материалы могут быть уже заменены. Сверьте их перед новыми показами.", ""]
    for row in results:
        label = f"Кампания #{row['campaign_id']}: "
        if row["stale_copy"] or row["stale_image"] or row.get("stale_video"):
            video = f", видео: {row['stale_video']}" if row.get("stale_video") else ""
            label += (f"⚠️ нужна сверка (текст: {row['stale_copy']}, изображение: {row['stale_image']}{video}).")
        elif row["recorded"]:
            label += "в сохранённых проверках цены актуальны."
        else:
            label += "связь с тарифом не подтверждена."
        lines.append(label)
    if not results:
        lines.append("Нет кампаний на этой странице.")
    lines.extend(["", "При старой цене: проверьте кампанию, при необходимости остановите показы и подготовьте новый черновик."])
    return "\n".join(lines)


_MENU = (
    "Материалы рекламы · Директ\n"
    "/admaterials tariffs [смещение] — сохранённые привязки цен и актуальный каталог\n"
    "/admaterials moderation [смещение] — разрешённые кампании\n"
    "/admaterials campaign ID [до_заявки] — история модерации\n"
    "/admaterials check ID_ЗАЯВКИ — явное чтение текущей совпадающей версии\n"
    "Только чтение и запись наблюдения. Не запускает рекламу и не тратит бюджет."
)


def is_materials_command(text: str) -> bool:
    return text == "/admaterials" or text.startswith("/admaterials ")


def _number(raw: str, *, digits: int = 18) -> int:
    if not raw.isascii() or not raw.isdecimal() or len(raw)>digits:
        raise ValueError("Некорректный идентификатор или страница.")
    return int(raw)


def execute_materials_command(actor: int, text: str) -> str:
    from services.growth_apply_gateway import (
        GrowthApplyGatewayUnavailable, campaign_tariff_review, moderation_history_campaigns,
        moderation_history_page, observe_reviewed_moderation,
    )
    from services.growth_autopilot import _require_provider_report
    from services.growth_yandex_campaigns import CampaignUnconfirmed, bounded_int

    args = text.split()
    if not args or args[0] != "/admaterials" or len(args)>4:
        return "Некорректная команда. /admaterials"
    op = args[1] if len(args)>1 else "menu"
    key = 0
    cursor = 0
    try:
        # Validate command input separately from the owner I/O and rendering.
        if op == "menu" and len(args)==1:
            pass
        elif op in {"tariffs", "moderation"} and len(args) in {2,3}:
            key = _number(args[2],digits=4) if len(args)==3 else 0
            if key >= 10000 or key % 8:
                raise ValueError("Некорректное смещение.")
        elif op=="campaign" and len(args) in {3,4}:
            key = bounded_int(_number(args[2]))
            cursor = _number(args[3]) if len(args)==4 else 0
        elif op=="check" and len(args)==3:
            key = bounded_int(_number(args[2]))
        else:
            return "Некорректная команда. /admaterials"
    except ValueError:
        return "Некорректный идентификатор или страница. Актуальность не подтверждена."

    # Keep only canonical owner operations inside the expected failure boundary.
    # Presentation is intentionally outside it; programming mistakes aren't
    # reported as provider outages. No retry or provider mutation is possible.
    read_error = "Проверка рекламных материалов недоступна или данные изменились. Актуальность не подтверждена. Повторной отправки не было."
    try:
        if op == "menu":
            _require_provider_report(actor)
            return _MENU
        if op == "tariffs":
            rows, more = campaign_tariff_review(actor=actor,offset=key)
        elif op == "moderation":
            ids, more = moderation_history_campaigns(staff_id=actor,offset=key)
        elif op=="campaign":
            history, next_cursor = moderation_history_page(staff_id=actor,campaign_id=key,before_id=cursor)
        else:
            view = observe_reviewed_moderation(staff_id=actor,request_id=key)
    except PermissionError:
        return "Нет права на проверку рекламных материалов."
    except (ValueError, CampaignUnconfirmed, GrowthApplyGatewayUnavailable):
        return read_error
    except (OSError, sqlite3.Error):
        return "Не удалось прочитать рекламные материалы. Актуальность не подтверждена. Повторной отправки не было."
    if op in {"tariffs", "moderation"}:
        if op == "tariffs":
            report = format_tariff_review(rows)
        else:
            report = "История модерации · разрешённые кампании\n"+(
                "\n".join(f"/admaterials campaign {cid}" for cid in ids)
                if ids else "На этой странице нет разрешённых кампаний.")
        return report + (f"\n/admaterials {op} {key+8}" if more else "") + (f"\n/admaterials {op} {key-8}" if key else "")
    if op=="campaign":
        result = format_moderation_history(key,history)
        for item in history:
            if item["complete"]:
                result += f"\n/admaterials check {item['request_id']}"
        if next_cursor:
            result += f"\n/admaterials campaign {key} {next_cursor}"
        if cursor:
            result += f"\n/admaterials campaign {key}"
        return result
    return format_moderation_observation(view)+f"\n/admaterials campaign {view['campaign_id']}"
