from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from aiogram import Bot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.content import texts
from bot.db import repo
from bot.db.models import Payment, PaymentStatus, User, utcnow
from bot.db.session import SessionLocal
from bot.services import promo as promo_service
from bot.services.delivery import deliver_payment
from bot.services.payments import rollypay
from bot.utils.fmt import fmt_dt

log = logging.getLogger(__name__)


def _fmt_until(value: object) -> str:
    if not value:
        return "-"
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    return fmt_dt(moment)


def _local_id(order_id: str | None) -> int | None:
    if not order_id:
        return None
    head = order_id.split("-", 1)[0]
    return int(head) if head.isdigit() else None


def _amount_matches(payment: Payment, event: dict) -> bool:
    raw = event.get("amount")
    if raw in (None, ""):
        return True
    try:
        return Decimal(str(raw)) == Decimal(payment.amount)
    except (InvalidOperation, ValueError):
        return False


async def _find_payment(
    session: AsyncSession, provider_id: str, order_id: str
) -> Payment | None:
    payment = await session.scalar(
        select(Payment).where(Payment.provider_id == provider_id)
    )
    if payment:
        return payment
    local_id = _local_id(order_id)
    if local_id is None:
        return None
    return await session.get(Payment, local_id)


async def _notify_admins(bot: Bot, text: str) -> None:
    for admin_id in settings.admins:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


async def apply_status(
    bot: Bot,
    session: AsyncSession,
    payment: Payment,
    provider_id: str,
    status: str,
    event: dict | None = None,
) -> bool:
    payment.provider = "rollypay"
    payment.provider_status = status
    if provider_id and payment.provider_id != provider_id:
        payment.provider_id = provider_id

    if status == "paid":
        if payment.status == PaymentStatus.SUCCEEDED:
            await session.commit()
            return True
        if payment.status in (
            PaymentStatus.REFUNDED,
            PaymentStatus.CHARGEBACK,
        ):
            await session.commit()
            return True
        if payment.status == PaymentStatus.CANCELED:
            payment.status = PaymentStatus.PENDING
        await session.commit()
        ok = await deliver_payment(bot, session, payment)
        if not ok:
            log.error("RollyPay: не удалось выдать платёж #%s", payment.id)
        return ok

    if status in ("canceled", "expired"):
        if payment.status == PaymentStatus.PENDING:
            payment.status = PaymentStatus.CANCELED
            await promo_service.release_for_payment(
                session, payment, commit=False
            )
        await session.commit()
        return True

    if status in ("refunded", "chargeback"):
        new_status = (
            PaymentStatus.REFUNDED
            if status == "refunded"
            else PaymentStatus.CHARGEBACK
        )
        if payment.status != new_status:
            payment.status = new_status
            await session.commit()
        buyer = await session.get(User, payment.user_id)
        await _notify_admins(
            bot,
            "▫️ <b>RollyPay: возврат</b>\n\n"
            f"Счёт: <b>#{payment.id}</b>\n"
            f"Статус: <b>{status}</b>\n"
            f"Сумма: <b>{Decimal(payment.amount):.0f} ₽</b>\n"
            f"Пользователь: <code>{buyer.tg_id if buyer else payment.user_id}</code>\n"
            f"RollyPay: <code>{provider_id}</code>",
        )
        return True

    await session.commit()
    if event and event.get("event_type") == "payment.underpaid":
        crypto = event.get("crypto_paid") or {}
        remaining = crypto.get("remaining")
        until = crypto.get("top_up_until")
        if remaining:
            buyer = await session.get(User, payment.user_id)
            if buyer:
                try:
                    await bot.send_message(
                        buyer.tg_id,
                        texts.UNDERPAID.format(
                            amount=remaining, until=_fmt_until(until)
                        ),
                    )
                except Exception:
                    pass
    return True


async def process_event(bot: Bot, event: dict) -> bool:
    provider_id = str(event.get("payment_id") or "")
    order_id = str(event.get("order_id") or "")
    status = str(event.get("status") or "")
    if not provider_id or not status:
        log.warning("RollyPay: некорректный колбэк: %s", event)
        return True
    if event.get("test") and not settings.rollypay_test_mode:
        log.warning("RollyPay: тестовый колбэк проигнорирован")
        return True

    async with SessionLocal() as session:
        payment = await _find_payment(session, provider_id, order_id)
        if payment is None:
            log.warning(
                "RollyPay: платёж не найден: %s / %s", provider_id, order_id
            )
            return True
        if not _amount_matches(payment, event):
            log.warning(
                "RollyPay: сумма не совпадает для #%s: %s != %s",
                payment.id,
                payment.amount,
                event.get("amount"),
            )
            return True
        return await apply_status(
            bot, session, payment, provider_id, status, event
        )


async def poll_pending(bot: Bot) -> None:
    since = utcnow() - timedelta(days=2)
    async with SessionLocal() as session:
        payments = await repo.list_pending_online_payments(session, since)
        targets = [(p.id, p.provider_id) for p in payments if p.provider_id]

    for payment_id, provider_id in targets:
        async with SessionLocal() as session:
            payment = await session.get(Payment, payment_id)
            if payment is None or payment.status != PaymentStatus.PENDING:
                continue
            try:
                data = await rollypay.fetch_payment(provider_id)
            except rollypay.RollyPayError as exc:
                log.warning(
                    "RollyPay: статус #%s не получен: %s", payment_id, exc
                )
                continue
            status = str(data.get("status") or "")
            if not status:
                continue
            if data.get("test") and not settings.rollypay_test_mode:
                continue
            try:
                await apply_status(
                    bot, session, payment, provider_id, status, data
                )
            except Exception:
                log.exception(
                    "RollyPay: ошибка применения статуса #%s", payment_id
                )


async def rollypay_worker(bot: Bot, interval: int = 60) -> None:
    while True:
        try:
            await poll_pending(bot)
        except Exception:
            log.exception("RollyPay worker iteration failed")
        await asyncio.sleep(interval)
