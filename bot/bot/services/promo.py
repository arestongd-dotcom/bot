from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from bot.db import repo
from bot.db.models import Payment, PaymentStatus, Plan, PromoCode, PromoUse, User


def normalize(code: str) -> str:
    return code.strip().upper()


def discounted_amount(plan: Plan, promo: PromoCode) -> Decimal:
    value = Decimal(plan.price_rub) * Decimal(100 - promo.percent) / Decimal(100)
    return value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


async def activate(
    session: AsyncSession, user: User, raw_code: str
) -> tuple[str, PromoCode | None]:
    code = normalize(raw_code)
    if not code:
        return "invalid", None

    promo = await repo.get_promo_by_code(session, code)
    if not promo or not promo.is_active:
        return "invalid", None

    existing = await repo.get_unused_promo_use(session, user.id)
    if existing:
        current = await session.get(PromoCode, existing.promo_id)
        return "active", current

    if promo.used_count >= promo.max_uses:
        return "exhausted", promo
    if await repo.get_promo_use(session, promo.id, user.id):
        return "used", promo

    await repo.create_promo_use(session, promo, user, None)
    promo.used_count += 1
    await session.commit()
    return "ok", promo


async def active_for_user(
    session: AsyncSession, user: User
) -> tuple[PromoCode | None, PromoUse | None, Payment | None]:
    use = await repo.get_unused_promo_use(session, user.id)
    if use:
        promo = await session.get(PromoCode, use.promo_id)
        if promo and promo.is_active:
            return promo, use, None
        return None, None, None

    use = await repo.get_pending_promo_use(session, user.id)
    if use and use.payment_id:
        promo = await session.get(PromoCode, use.promo_id)
        payment = await session.get(Payment, use.payment_id)
        if (
            promo
            and promo.is_active
            and payment
            and payment.status == PaymentStatus.PENDING
        ):
            return promo, use, payment

    return None, None, None


async def consume(
    session: AsyncSession, use: PromoUse, payment: Payment
) -> None:
    if use.payment_id is None:
        use.payment_id = payment.id
        await session.commit()


async def release_for_payment(
    session: AsyncSession, payment: Payment, *, commit: bool = True
) -> None:
    use = await repo.get_promo_use_by_payment(session, payment.id)
    if not use:
        return
    use.payment_id = None
    if commit:
        await session.commit()
