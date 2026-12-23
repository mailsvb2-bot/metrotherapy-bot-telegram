"""Private Telegram preparation form; creation and execution stay with Growth Apply."""
from __future__ import annotations

import asyncio
import re
from html import escape
from secrets import token_hex
from time import time
from typing import Any

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ForceReply, InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.callback_utils import safe_answer_callback
from handlers.admin_inline_common import AdminCtx, safe_edit
from handlers.admin_inline_states import AdminManageState
from services.ai_copywriter import suggest_direct_ads
from services.growth_apply_gateway import (
    GrowthApplyGatewayUnavailable,
    create_campaign_change,
    list_preparation_campaigns,
    preview_ad_draft_copy,
    preview_ad_preparation,
    require_campaign_operator,
    search_preparation_regions,
)
from services.growth_yandex_campaigns import PRECISE_SEARCH_PROFILE, CampaignUnconfirmed, bounded_int, targeting_profile_summary
from services.practice_package_prices import public_practice_packages

PREFIX = "admin:growth:autopilot:prep"
_KEY = "admin_campaign_preparation"
_ACTION = "ad_draft_prepare"
_STATE = AdminManageState.waiting_campaign_prepare
_PROMPTS = {
    "region_query": "Ответьте названием региона или города, например «Нижний Новгород».",
    "bid": "Ответьте ставкой в рублях, например 25 или 25,50.",
    "keyword": "Ответьте одной ключевой фразой (до семи слов, без операторов).",
    "title": "Ответьте заголовком объявления, до 56 символов.",
    "text": "Ответьте текстом объявления, до 81 символа. Цену пакета можно добавить на предпросмотре.",
}


def _private(message: Message | None) -> bool:
    return getattr(getattr(message, "chat", None), "type", None) == "private"


def _button(text: str, suffix: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=f"{PREFIX}:{suffix}")


def _markup(rows: list[list[InlineKeyboardButton]], token: str | None = None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows,
        ([_button("Отмена", f"cancel:{token}")] if token else [
            InlineKeyboardButton(text="К управлению рекламой", callback_data="admin:growth:autopilot:campaigns"),
        ]),
    ])


async def _flow(state: FSMContext) -> dict[str, Any]:
    value = (await state.get_data()).get(_KEY)
    return value if await state.get_state() == _STATE.state and isinstance(value, dict) and value["expires"] > time() else {}


async def _end(state: FSMContext) -> None:
    await state.update_data({_KEY: None})
    if await state.get_state() == _STATE.state:
        await state.set_state(None)


async def _prompt(message: Message, state: FSMContext, flow: dict[str, Any], step: str) -> None:
    prompt = await message.answer(_PROMPTS[step], reply_markup=ForceReply())
    await state.update_data({_KEY: {**flow, "step": step, "reply_to": prompt.message_id}})


def _copy_choice(token: str, *, has_draft_idea: bool = False) -> InlineKeyboardMarkup:
    return _markup([
        *([[_button("Взять идею черновика", f"brief:{token}")]] if has_draft_idea else []),
        [_button("ИИ: варианты объявления", f"ideas:{token}")],
        [_button("Ввести вручную", f"manual:{token}")],
    ], token)


def _rubles(minor: int) -> str:
    rubles, kopecks = divmod(minor, 100)
    return f"{rubles}.{kopecks:02d} ₽"


def _read_bid(text: str, cap: int) -> int:
    amount = re.fullmatch(r"([0-9]{1,10})(?:[,.]([0-9]{1,2}))?", text)
    minor = int(amount[1]) * 100 + int((amount[2] or "").ljust(2, "0")) if amount else 0
    if not 0 < minor <= cap:
        raise ValueError(f"Ставка должна быть больше нуля и не выше {_rubles(cap)}.")
    return minor


def _draft_fields(flow: dict[str, Any]) -> dict[str, Any]:
    return {key: flow[key] for key in ("region_id", "bid_minor", "keyword", "title", "text", "targeting_profile") if key in flow}


async def _show_review(
    message: Message, state: FSMContext, flow: dict[str, Any], *, refreshed: bool = False,
) -> None:
    candidate = flow["candidate"]
    token = flow["token"]
    revision = token_hex(4)
    shown = await asyncio.to_thread(preview_ad_draft_copy, **_draft_fields(flow))
    await state.update_data({_KEY: {**flow, "step": "review", "reply_to": None,
                                    "review_revision": revision, "reviewed_copy": shown}})
    await message.answer("\n".join((
        *(["Цена изменилась. Проверьте новый текст и подтвердите ещё раз."] if refreshed else []),
        f"Кампания: {candidate['campaign_name'] or candidate['campaign_id']}",
        f"Регион: {flow['region_label']}",
        f"{'РСЯ · максимум за клик' if candidate.get('placement') == 'network' else 'Ставка'}: {_rubles(flow['bid_minor'])} · Недельный бюджет: {_rubles(candidate['weekly_budget_minor'])}",
        f"Ключевая фраза: {shown['keyword']}", f"Заголовок: {shown['ad_title']}", f"Текст: {shown['ad_text']}",
        f"Ссылка: {candidate['landing_url']}",
        *([targeting_profile_summary(shown)] if candidate.get("placement") != "network" else []),
        *(["Посадочная страница предлагает добровольный учёт перехода. Данные не отправляются в рекламный кабинет."]
          if "/pay/r/ad_" in candidate["landing_url"] else []),
        "Заявка не отправляет объявление на модерацию.",
    )), parse_mode=None, reply_markup=_markup([
        [_button("Подать заявку", f"send:{revision}:{token}")],
        *([[_button("Оставить настройки Директа" if shown.get("targeting_profile") else "Настроить точный Поиск",
                    f"target:{revision}:{token}")]] if candidate.get("placement") != "network" else []),
        *([[_button("Добавить цену пакета", f"price:{revision}:{token}")]]
          if not any(k in shown for k in ("ad_title_template", "ad_text_template")) else []),
        [_button("Переписать вручную", f"manual:{token}")],
    ], token))


async def run(cb: CallbackQuery, state: FSMContext, ctx: AdminCtx) -> bool:
    message = cb.message
    if message is None or isinstance(message, InaccessibleMessage) or not _private(message):
        await safe_answer_callback(cb, "Форма доступна только в личном чате с ботом.", show_alert=True)
        return True
    args = (cb.data or "").removeprefix(PREFIX + ":").split(":")
    try:
        await asyncio.to_thread(require_campaign_operator, ctx.uid, _ACTION)
        current_state = await state.get_state()
        if current_state not in {None, _STATE.state}:
            raise ValueError("Сначала завершите другую форму.")
        action = args[0]
        if len(args) == 2 and action == "list" and args[1].isascii() and args[1].isdigit():
            offset = int(args[1])
            await _end(state)
            campaigns, more = await asyncio.to_thread(list_preparation_campaigns, actor=ctx.uid, offset=offset)
            rows = [[_button(f"{name or 'Без названия'} · #{cid}", f"pick:{cid}")] for cid, name in campaigns]
            pages = []
            if offset:
                pages.append(_button("← Назад", f"list:{offset - 8}"))
            if more:
                pages.append(_button("Далее →", f"list:{offset + 8}"))
            if pages:
                rows.append(pages)
            await safe_edit(cb, "Выберите выключенный черновик без групп." if campaigns else
                            "На этой странице нет доступных кампаний.", reply_markup=_markup(rows))
            return True
        if len(args) == 2 and action == "pick":
            await _end(state)
            candidate = await asyncio.to_thread(preview_ad_preparation, actor=ctx.uid, campaign_id=bounded_int(args[1]))
            draft_idea = candidate.pop("draft_idea", None)
            token = token_hex(5)
            await state.set_state(_STATE)
            title = f"Подготовка объявления · {escape(candidate['campaign_name']) or 'Без названия'}"
            if draft_idea:
                title += f"\nИдея черновика: {escape(draft_idea['angle'])}"
            await safe_edit(cb, title, reply_markup=_markup([], token))
            await _prompt(message, state, {
                "token": token, "expires": time() + 600, "candidate": candidate, "draft_idea": draft_idea,
            }, "region_query")
            return True

        flow = await _flow(state)
        if not flow or len(args) not in {2, 3} or args[-1] != flow["token"]:
            raise ValueError("Форма устарела. Снова выберите кампанию.")
        token = flow["token"]
        if len(args) == 2 and action == "cancel":
            await _end(state)
            await safe_edit(cb, "Форма закрыта. Заявка не создана.", reply_markup=_markup([]))
        elif len(args) == 2 and action == "region" and flow["step"] == "region_pick":
            await _prompt(message, state, flow, "region_query")
        elif len(args) == 3 and action == "rg" and flow["step"] == "region_pick":
            label = flow["regions"].get(args[1])
            if not label:
                raise ValueError("Регион не из последнего списка. Повторите поиск.")
            flow = {**flow, "region_id": bounded_int(args[1]), "region_label": label}
            if flow["candidate"].get("placement") == "network":
                bid = flow["candidate"]["bid_ceiling_minor"]
                await state.update_data({_KEY: {**flow, "step": "copy", "bid_minor": bid, "reply_to": None}})
                await message.answer(f"РСЯ: согласованный максимум за клик {_rubles(bid)}. Выберите текст объявления.",
                    reply_markup=_copy_choice(token, has_draft_idea=bool(flow.get("draft_idea"))))
            else:
                await _prompt(message, state, flow, "bid")
        elif len(args) == 2 and action == "manual" and flow["step"] in {"copy", "ideas_loading", "ideas", "review"}:
            await _prompt(message, state, {**flow, "ideas": None, "using_draft_idea": False}, "keyword")
        elif len(args) == 2 and action == "brief" and flow["step"] == "copy" and flow.get("draft_idea"):
            idea = flow["draft_idea"]
            await _show_review(message, state, {
                **flow, "using_draft_idea": True, **{key: idea[key] for key in ("keyword", "title", "text")},
            })
        elif len(args) == 2 and action == "ideas" and flow["step"] == "copy":
            await state.update_data({_KEY: {**flow, "step": "ideas_loading"}})
            await safe_answer_callback(cb, "Подбираю два варианта объявления.")
            ideas = await asyncio.to_thread(suggest_direct_ads)
            await asyncio.to_thread(require_campaign_operator, ctx.uid, _ACTION)
            active = await _flow(state)
            if active.get("token") != token or active.get("step") != "ideas_loading":
                return True
            if not ideas:
                await state.update_data({_KEY: {**active, "step": "copy"}})
                await safe_edit(cb, "ИИ не вернул подходящих вариантов. Можно заполнить объявление вручную.",
                                reply_markup=_copy_choice(token, has_draft_idea=bool(active.get("draft_idea"))))
                return True
            await state.update_data({_KEY: {**active, "step": "ideas", "ideas": ideas}})
            preview = "\n\n".join(
                f"{i}. {escape(item['title'])}\n{escape(item['text'])}\n"
                f"Ключевая фраза: {escape(item['keyword'])}\nИдея: {escape(item['angle'])}"
                for i, item in enumerate(ideas, 1)
            )
            await safe_edit(cb, "Выберите вариант ИИ и проверьте его перед согласованием.\n\n" + preview,
                            reply_markup=_markup([
                                [_button(f"Взять вариант {i+1}", f"idea{i}:{token}") for i in range(len(ideas))],
                                [_button("Ввести вручную", f"manual:{token}")],
                            ], token))
        elif len(args) == 2 and action in {"idea0", "idea1"} and flow["step"] == "ideas":
            idea = flow["ideas"][int(action[-1])]
            await _show_review(message, state, {**flow, **{key: idea[key] for key in ("keyword", "title", "text")}})
        elif (len(args) == 3 and action == "target" and flow["step"] == "review"
              and args[1] == flow.get("review_revision")):
            if flow["candidate"].get("placement") == "network":
                raise ValueError("Профиль Поиска недоступен для РСЯ.")
            changed = dict(flow)
            if changed.get("targeting_profile"):
                changed.pop("targeting_profile")
            else:
                changed["targeting_profile"] = PRECISE_SEARCH_PROFILE
            await _show_review(message, state, changed)
            await safe_answer_callback(cb)
        elif (len(args) == 3 and action == "price" and flow["step"] == "review"
              and args[1] == flow.get("review_revision")):
            if any(k in flow["reviewed_copy"] for k in ("ad_title_template", "ad_text_template")):
                raise ValueError("Цена уже связана с пакетом. Измените текст вручную.")
            packages = await asyncio.to_thread(public_practice_packages)
            revision = token_hex(4)
            await state.update_data({_KEY: {**flow, "step": "price_pick", "review_revision": revision,
                                            "price_packages": [p.package_id for p in packages]}})
            await safe_edit(cb, "Выберите публичный пакет. В текст подставится его актуальная цена в рублях.",
                            reply_markup=_markup([
                                *[[_button(f"{p.title} · {p.price_rub} ₽", f"p{i}:{revision}:{token}")]
                                  for i, p in enumerate(packages)],
                                [_button("Назад к объявлению", f"pback:{revision}:{token}")],
                            ], token))
        elif (len(args) == 3 and flow["step"] == "price_pick" and args[1] == flow.get("review_revision")):
            if action == "pback":
                await safe_answer_callback(cb)
                await _show_review(message, state, flow)
            elif re.fullmatch(r"p[0-9]{1,2}", action) and int(action[1:]) < len(flow["price_packages"]):
                package_id = flow["price_packages"][int(action[1:])]
                updated = {**flow, "text": f"{flow['text']} · [[price:{package_id}:rub]]"}
                await _show_review(message, state, updated)
                await safe_answer_callback(cb)
            else:
                raise ValueError("Выберите пакет из текущего списка.")
        elif (len(args) == 3 and action == "send" and flow["step"] == "review"
              and args[1] == flow.get("review_revision")):
            candidate = flow["candidate"]
            draft = _draft_fields(flow)
            if await asyncio.to_thread(preview_ad_draft_copy, **draft) != flow.get("reviewed_copy"):
                await safe_answer_callback(cb)
                await _show_review(message, state, flow, refreshed=True)
                return True
            row = await asyncio.to_thread(
                create_campaign_change, action=_ACTION, campaign_id=candidate["campaign_id"], actor=ctx.uid,
                weekly_budget_minor=candidate["weekly_budget_minor"], reviewed_preparation=candidate,
                ad_draft=draft, reviewed_copy=flow["reviewed_copy"],
                submission_id=f"ui-prepare:{flow['token']}",
            )
            if (await _flow(state)).get("token") == flow["token"]:
                await _end(state)
            await safe_edit(cb, f"Заявка #{row['id']} на подготовку объявления передана на согласование. Директ не изменялся.",
                            reply_markup=_markup([[
                                InlineKeyboardButton(text="К заявкам", callback_data="admin:growth:autopilot:apply:today")
                            ]]))
        else:
            raise ValueError("Эта кнопка не для текущего шага формы.")
    except (ValueError, PermissionError, CampaignUnconfirmed) as exc:
        await safe_answer_callback(cb, str(exc), show_alert=True)
    except GrowthApplyGatewayUnavailable:
        await safe_answer_callback(cb, "Не удалось записать заявку. Проверьте список.", show_alert=True)
    return True


async def handle_text(message: Message, state: FSMContext) -> None:
    flow = await _flow(state)
    if (not _private(message) or not flow or not message.from_user or not message.text
            or getattr(message.reply_to_message, "message_id", None) != flow.get("reply_to")):
        return
    step, text = flow["step"], " ".join(message.text.split())
    token, candidate = flow["token"], flow["candidate"]
    try:
        await asyncio.to_thread(require_campaign_operator, message.from_user.id, _ACTION)
        if step == "region_query":
            regions = await asyncio.to_thread(search_preparation_regions, actor=message.from_user.id, query=text)
            if not regions:
                await _prompt(message, state, flow, "region_query")
                await message.answer("Совпадений нет. Попробуйте другое название.")
                return
            await state.update_data({_KEY: {**flow, "step": "region_pick", "reply_to": None,
                                             "regions": {str(region): label for region, label in regions}}})
            rows = [[_button(label, f"rg:{region}:{token}")] for region, label in regions]
            await message.answer("Выберите точный регион в списке.", reply_markup=_markup(
                [*rows, [_button("Поиск заново", f"region:{token}")]], token,
            ))
        elif step == "bid":
            bid = _read_bid(text, candidate["weekly_budget_minor"])
            await state.update_data({_KEY: {**flow, "step": "copy", "bid_minor": bid, "reply_to": None}})
            await message.answer("Выберите, как заполнить объявление.",
                                 reply_markup=_copy_choice(token, has_draft_idea=bool(flow.get("draft_idea"))))
        elif step in {"keyword", "title", "text"}:
            values = {**flow, step: text}
            await asyncio.to_thread(
                preview_ad_draft_copy,
                region_id=flow["region_id"], bid_minor=flow["bid_minor"],
                keyword=values.get("keyword", "пример"), title=values.get("title", "Заголовок"),
                text=values.get("text", "Описание"),
            )
            if step != "text":
                await _prompt(message, state, values, "title" if step == "keyword" else "text")
                return
            await _show_review(message, state, values)
    except PermissionError as exc:
        await _end(state)
        await message.answer(str(exc))
    except (ValueError, CampaignUnconfirmed) as exc:
        await message.answer(str(exc))
        if step in _PROMPTS:
            await _prompt(message, state, flow, step)
