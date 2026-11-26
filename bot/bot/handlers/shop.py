from __future__ import annotations

from decimal import Decimal
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.content import texts
from bot.db import repo
from bot.db.models import PaymentKind, PaymentStatus
from bot.handlers.common import (
    deal_of,
    ensure_user,
    show_invoice,
    show_main,
    show_online_payment,
)
from bot.services import promo as promo_service
from bot.services.delivery import deliver_payment
from bot.services.payments.methods import METHOD_LABELS, ONLINE_METHODS
from bot.services.subscriptions import (
    attach_online_payment,
    check_payment,
    refresh_subscription,
    start_payment,
)
from bot.ui import Btn, photo_for, show
from bot.utils.fmt import cb_int, fmt_dt, fmt_gb, user_link

router = Router(name="shop")


class GiftStates(StatesGroup):
    target = State()


async def _show_already_subscribed(callback: CallbackQuery, sub) -> None:
    await show(
        callback,
        texts.ALREADY_SUBSCRIBED.format(until=fmt_dt(sub.expires_at)),
        [
            [("Докупить устройства", "dev:buy")],
            [("Подарить подписку", "gift:start")],
            [("В меню", "screen:main")],
        ],
        photo_for("shop"),
    )


async def _owned_payment(callback: CallbackQuery, session: AsyncSession):
    user = await ensure_user(session, callback.from_user)
    payment_id = cb_int(callback.data, 2)
    if payment_id is None:
        await callback.answer("Счёт не найден", show_alert=True)
        return None, None
    payment = await repo.get_payment(session, payment_id)
    if not payment or payment.user_id != user.id:
        await callback.answer("Счёт не найден", show_alert=True)
        return None, None
    return payment, user


@router.callback_query(F.data == "buy:open")
async def cb_buy(callback: CallbackQuery, session: AsyncSession) -> None:
    user = await ensure_user(session, callback.from_user)
    sub = await repo.get_active_subscription(session, user.id)
    if sub:
        await refresh_subscription(session, user, sub)
        sub = await repo.get_active_subscription(session, user.id)
    if sub:
        await _show_already_subscribed(callback, sub)
        return

    plans = await repo.list_plans(session)
    if not plans:
        await show(
            callback, texts.SHOP_EMPTY, [[("Назад", "screen:main")]], photo_for("shop")
        )
        return
    base = next((p for p in plans if p.code == "month"), None)
    rows: list[list[Btn]] = []
    for plan in plans:
        label = f"{plan.title} · {plan.price_label}"
        if base and deal_of(base.price_rub, base.days, plan):
            label += " · выгодно"
        rows.append([(label, f"buy:plan:{plan.id}")])
    rows.append([("Назад", "screen:main")])
    await show(callback, texts.SHOP_INTRO, rows, photo_for("shop"))


@router.callback_query(F.data.startswith("buy:plan:"))
async def cb_plan(callback: CallbackQuery, session: AsyncSession) -> None:
    plan_id = cb_int(callback.data, 2)
    plan = await repo.get_active_plan(session, plan_id) if plan_id else None
    if not plan:
        await callback.answer("Тариф не найден", show_alert=True)
        return
    user = await ensure_user(session, callback.from_user)
    promo, use, pending = await promo_service.active_for_user(session, user)
    caption = texts.PLAN_CARD.format(
        title=escape(plan.title, quote=False),
        days=plan.days,
        price=plan.price_label,
        per_day=plan.per_day_label,
        devices=plan.device_limit,
        traffic=fmt_gb(plan.traffic_gb * 1024**3 if plan.traffic_gb else 0),
    )
    if promo and use and not pending:
        price = promo_service.discounted_amount(plan, promo)
        caption += texts.PROMO_PRICE.format(
            percent=promo.percent,
            price=f"{price:.0f} ₽",
            old=plan.price_label,
        )
    base = next((p for p in await repo.list_plans(session) if p.code == "month"), None)
    if base:
        deal = deal_of(base.price_rub, base.days, plan)
        if deal:
            old, percent = deal
            caption += texts.PLAN_HIGHLIGHT.format(
                old=old, price=plan.price_label, percent=percent
            )
    rows: list[list[Btn]] = []
    if settings.rollypay_enabled:
        rows.append(
            [
                (label, f"buy:online:{plan.id}:{code}")
                for label, code in ONLINE_METHODS[:2]
            ]
        )
        rows.append(
            [
                (label, f"buy:online:{plan.id}:{code}")
                for label, code in ONLINE_METHODS[2:]
            ]
        )
    else:
        rows.append([("Оплата недоступна", "pay:disabled")])
    rows.append([("В меню", "screen:main")])
    await show(callback, caption, rows, photo_for("pay"))


@router.callback_query(F.data.startswith("buy:online:"))
async def cb_buy_online(callback: CallbackQuery, session: AsyncSession) -> None:
    parts = callback.data.split(":")
    if len(parts) != 4:
        await callback.answer(texts.STALE_BUTTON, show_alert=True)
        return
    plan_id = cb_int(callback.data, 2)
    method = parts[3]
    plan = await repo.get_active_plan(session, plan_id) if plan_id else None
    if not plan:
        await callback.answer("Тариф не найден", show_alert=True)
        return
    if method not in METHOD_LABELS:
        await callback.answer("Способ недоступен", show_alert=True)
        return
    if not settings.rollypay_enabled:
        await callback.answer(texts.ONLINE_DISABLED, show_alert=True)
        return

    user = await ensure_user(session, callback.from_user)
    sub = await repo.get_active_subscription(session, user.id)
    if sub:
        await refresh_subscription(session, user, sub)
        sub = await repo.get_active_subscription(session, user.id)
    if sub:
        await _show_already_subscribed(callback, sub)
        return

    promo, use, pending = await promo_service.active_for_user(session, user)
    if pending:
        await callback.answer(texts.PROMO_PENDING_INVOICE, show_alert=True)
        await show_invoice(callback, pending)
        return

    amount = (
        promo_service.discounted_amount(plan, promo)
        if promo and use
        else Decimal(plan.price_rub)
    )
    payment = await start_payment(
        session,
        user,
        amount=amount,
        kind=PaymentKind.SUBSCRIPTION,
        plan=plan,
        description=f"{settings.shop_name} / {plan.title} / {user.tg_id}",
    )
    if not await attach_online_payment(session, payment, user, method):
        await callback.answer(texts.ONLINE_ERROR, show_alert=True)
        await show_invoice(callback, payment)
        return
    if promo and use:
        await promo_service.consume(session, use, payment)
    await show_online_payment(callback, payment)


@router.callback_query(F.data == "pay:disabled")
async def cb_pay_disabled(callback: CallbackQuery) -> None:
    await callback.answer(texts.ONLINE_DISABLED, show_alert=True)


@router.callback_query(F.data.startswith("pay:online:"))
async def cb_pay_online(callback: CallbackQuery, session: AsyncSession) -> None:
    payment, user = await _owned_payment(callback, session)
    if not payment:
        return
    if payment.status != PaymentStatus.PENDING:
        await callback.answer("Счёт уже закрыт", show_alert=True)
        return
    parts = callback.data.split(":")
    method = parts[3] if len(parts) > 3 else ""
    if method not in METHOD_LABELS:
        await callback.answer("Способ недоступен", show_alert=True)
        return
    if not settings.rollypay_enabled:
        await callback.answer(texts.ONLINE_DISABLED, show_alert=True)
        return
    if not await attach_online_payment(session, payment, user, method):
        await callback.answer(texts.ONLINE_ERROR, show_alert=True)
        await show_invoice(callback, payment)
        return
    await show_online_payment(callback, payment)


@router.callback_query(F.data.startswith("pay:methods:"))
async def cb_pay_methods(callback: CallbackQuery, session: AsyncSession) -> None:
    payment, _ = await _owned_payment(callback, session)
    if not payment:
        return
    await show_invoice(callback, payment, methods_only=True)


@router.callback_query(F.data.startswith("pay:invoice:"))
async def cb_invoice_again(callback: CallbackQuery, session: AsyncSession) -> None:
    payment, _ = await _owned_payment(callback, session)
    if not payment:
        return
    await show_invoice(callback, payment)


@router.callback_query(F.data.startswith("pay:check:"))
async def cb_check(callback: CallbackQuery, session: AsyncSession) -> None:
    payment, user = await _owned_payment(callback, session)
    if not payment:
        return
    if payment.provider != "rollypay" or not payment.provider_id:
        if payment.status == PaymentStatus.PENDING:
            await callback.answer("Выбери способ оплаты", show_alert=True)
            await show_invoice(callback, payment)
        else:
            await callback.answer(texts.ONLINE_ERROR, show_alert=True)
        return

    status = await check_payment(payment)
    if status == "succeeded":
        if not await deliver_payment(callback.bot, session, payment):
            await callback.answer(
                "Не удалось активировать подписку. Напиши в поддержку.",
                show_alert=True,
            )
            return
        await show_main(callback, session, user)
        return
    if status == "canceled":
        await promo_service.release_for_payment(session, payment)
        await callback.answer(texts.REJECTED, show_alert=True)
        return

    await callback.answer(texts.ONLINE_PENDING, show_alert=True)


@router.callback_query(F.data == "pay:qr")
async def cb_qr_legacy(callback: CallbackQuery) -> None:
    await callback.answer(
        "Оплата обновлена. Открой тарифы заново.", show_alert=True
    )


@router.callback_query(F.data.startswith("pay:transfer:"))
async def cb_transfer_legacy(
    callback: CallbackQuery, session: AsyncSession
) -> None:
    payment, _ = await _owned_payment(callback, session)
    if not payment:
        return
    await callback.answer("Выбери способ оплаты", show_alert=True)
    await show_invoice(callback, payment)


@router.callback_query(F.data.startswith("buy:transfer:"))
async def cb_buy_transfer_legacy(
    callback: CallbackQuery, session: AsyncSession
) -> None:
    await callback.answer("Выбери способ оплаты", show_alert=True)
    await cb_plan(callback, session)


@router.callback_query(F.data == "gift:start")
async def cb_gift_start(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(GiftStates.target)
    await show(
        callback,
        texts.GIFT_PROMPT,
        [[("Отмена", "gift:cancel")]],
        photo_for("gift"),
    )


@router.callback_query(F.data == "gift:cancel")
async def cb_gift_cancel(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession
) -> None:
    await state.clear()
    await callback.answer("Отменено")
    user = await ensure_user(session, callback.from_user)
    await show_main(callback, session, user)


@router.message(GiftStates.target, F.text)
async def gift_target(
    message: Message, state: FSMContext, session: AsyncSession
) -> None:
    raw = message.text.strip()
    target = None
    if raw.isdigit() and len(raw) <= 19 and int(raw) < 2**63:
        target = await repo.get_user(session, int(raw))
    elif raw.startswith("@") and 1 < len(raw) <= 64:
        target = await repo.get_user_by_username(session, raw[1:])
    else:
        await state.clear()
        await message.answer(texts.GIFT_NEED_AT)
        user = await ensure_user(session, message.from_user)
        await show_main(message, session, user)
        return

    if not target or target.tg_id == message.from_user.id:
        await message.answer(texts.GIFT_NOT_FOUND)
        return

    await state.update_data(target_tg_id=target.tg_id)
    plans = await repo.list_plans(session)
    rows = [[(f"{p.title} · {p.price_label}", f"gift:plan:{p.id}")] for p in plans]
    rows.append([("Отмена", "gift:cancel")])
    await show(
        message,
        f"▫️ Получатель: <b>{user_link(target.username, target.tg_id, target.display_name)}</b>\n\n"
        "Выбери срок подписки:",
        rows,
        photo_for("gift"),
    )


@router.callback_query(F.data.startswith("gift:plan:"))
async def cb_gift_plan(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession
) -> None:
    data = await state.get_data()
    target_tg_id = data.get("target_tg_id")
    if not target_tg_id:
        await callback.answer("Сначала укажи получателя", show_alert=True)
        return
    plan_id = cb_int(callback.data, 2)
    plan = await repo.get_active_plan(session, plan_id) if plan_id else None
    user = await ensure_user(session, callback.from_user)
    if not plan:
        await callback.answer("Тариф не найден", show_alert=True)
        return

    promo, use, pending = await promo_service.active_for_user(session, user)
    if pending:
        await callback.answer(texts.PROMO_PENDING_INVOICE, show_alert=True)
        await show_invoice(callback, pending)
        return
    amount = (
        promo_service.discounted_amount(plan, promo)
        if promo and use
        else Decimal(plan.price_rub)
    )
    payment = await start_payment(
        session,
        user,
        amount=amount,
        kind=PaymentKind.GIFT,
        plan=plan,
        target_tg_id=target_tg_id,
        description=f"Подарок {plan.title} для {target_tg_id}",
    )
    if promo and use:
        await promo_service.consume(session, use, payment)
    await state.clear()
    await show_invoice(callback, payment)
