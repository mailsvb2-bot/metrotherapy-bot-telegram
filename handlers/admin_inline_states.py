from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup


class AdminManageState(StatesGroup):
    waiting_tariffs_text = State()
    # Ввод одной цены после выбора тарифа кнопкой (ожидаем целое число в рублях)
    waiting_tariff_single_price = State()
    waiting_public_package_prices = State()
    confirming_public_package_prices = State()
    waiting_admin_user = State()
    waiting_sales_note = State()
    waiting_sales_message = State()
    waiting_campaign_draft = State()
    waiting_campaign_prepare = State()
    waiting_campaign_budget = State()
    waiting_shared_growth_budget = State()
    waiting_campaign_video = State()
