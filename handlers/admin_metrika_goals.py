"""Private configuration workflow through the existing Guarded Apply owner."""
from __future__ import annotations

import asyncio
import sqlite3
from secrets import token_hex
from time import time

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import safe_edit_report
from services.growth_apply_gateway import (
    GrowthApplyGatewayUnavailable, create_metrika_goal_request, execute_metrika_goal,
    preview_metrika_goal_setup, preview_metrika_goal_execution, reconcile_metrika_goal_execution, metrika_owner_goal_approval_enabled,
)
from services.growth_goal_mapping import OWNER_CONFIRMABLE_SITE_GOALS, SITE_GOALS
from services.growth_yandex_metrika import MetrikaGoalUnknown, MetrikaUnavailable

PREFIX = "admin:growth:autopilot:mg"
_KEY = "admin_metrika_goal_pending"


def _button(text, callback):
    return [InlineKeyboardButton(text=text, callback_data=callback)]


async def run(cb, state, ctx) -> bool:
    message = cb.message
    if not isinstance(message, Message) or message.chat.type != "private" or cb.from_user.id != ctx.uid:
        await safe_answer_callback(cb, "Только в личном чате.", show_alert=True)
        return True
    args = cb.data[len(PREFIX) + 1:].split(":")
    rows = []
    try:
        if args == ["setup"]:
            await state.update_data({_KEY: None})
            plan = await asyncio.to_thread(preview_metrika_goal_setup, actor=ctx.uid)
            text = f"Настройка нейтральных целей счётчика #{plan['counter_id']}\nЗаписи пользователей не отправляются. Каждая новая цель требует отдельного согласования."
            for index, code in enumerate(SITE_GOALS):
                item = plan["goals"][code]
                label = {"missing": "отсутствует", "conflict": "конфликт (не изменяем)", "verified": "подтверждена"}[item["status"]]
                text += f"\n{code}: {label}"
                if item["status"] == "missing":
                    rows.append(_button(f"Заявка: {code}", f"{PREFIX}:req:{plan['counter_id']}:{index}"))
        elif len(args) == 3 and args[0] == "req":
            index = int(args[2])
            if not 0 <= index < len(SITE_GOALS):
                raise ValueError("invalid goal")
            created = await asyncio.to_thread(create_metrika_goal_request, actor=ctx.uid,
                                              counter_id=int(args[1]), code=SITE_GOALS[index])
            reviewer = ("Владелец может отдельно согласовать только эту техническую цель." if metrika_owner_goal_approval_enabled(ctx.uid) and SITE_GOALS[index] in OWNER_CONFIRMABLE_SITE_GOALS
                        else "Нужен другой уполномоченный сотрудник.")
            text = f"Заявка #{created['id']}. Статус: {created['status']}. {reviewer} Цель ещё не создана."
            rows.append(_button("Guarded Apply", f"admin:growth:autopilot:apply:req:{created['id']}:today"))
        elif len(args) == 2 and args[0] == "run":
            request_id = int(args[1])
            await state.update_data({_KEY: None})
            view = await asyncio.to_thread(preview_metrika_goal_execution, request_id=request_id, actor=ctx.uid)
            nonce = token_hex(5)
            await state.update_data({_KEY: [ctx.uid, request_id, message.message_id, nonce, int(time()) + 120]})
            text = (f"Счётчик #{view['counter_id']} · {view['goal_code']}\n"
                    "Подтвердите создание только этой цели или проверку уже существующей точной цели. "
                    "Расходов, отправки конверсий, редактирования и удаления нет.")
            rows.append(_button("Подтвердить настройку", f"{PREFIX}:go:{request_id}:{nonce}"))
            rows.append(_button("Отмена", f"{PREFIX}:setup"))
        elif len(args) == 3 and args[0] == "go":
            request_id = int(args[1])
            pending = (await state.get_data()).get(_KEY)
            if (not isinstance(pending, list) or len(pending) != 5
                    or pending[:4] != [ctx.uid, request_id, message.message_id, args[2]] or pending[4] <= int(time())):
                raise ValueError("missing confirmation")
            await state.update_data({_KEY: None})
            result = await asyncio.to_thread(execute_metrika_goal, request_id=request_id, actor=ctx.uid)
            text = {"verified": "Точная цель подтверждена независимым чтением.",
                    "unknown": "Неопределённый результат. Повторной записи не будет.",
                    "blocked": "Запись заблокирована."}[result["status"]]
            if result["status"] == "unknown":
                rows.append(_button("Сверить без записи", f"{PREFIX}:check:{request_id}"))
        elif len(args) == 2 and args[0] == "check":
            result = await asyncio.to_thread(reconcile_metrika_goal_execution, request_id=int(args[1]), actor=ctx.uid)
            text = ("Точная цель обнаружена независимым чтением; происхождение не утверждается."
                    if result["status"] == "verified" else "Точное подтверждение отсутствует. Повторной записи не будет.")
        else:
            raise ValueError("invalid action")
    except (ValueError, PermissionError):
        text = "Настройка не подтверждена. Проверьте конфигурацию, права, срок действия OAuth и согласование."
    except (MetrikaUnavailable, MetrikaGoalUnknown):
        text = "Настройка не подтверждена. Проверьте результат чтением, без повторной записи."
    except (GrowthApplyGatewayUnavailable, sqlite3.Error, OSError):
        text = "Настройка не подтверждена: хранилище недоступно. Не повторяйте запись автоматически."
    rows.append(_button("Назад к Метрике", "admin:growth:autopilot:metrika:today"))
    await safe_edit_report(cb, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    return True
