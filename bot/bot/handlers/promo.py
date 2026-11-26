from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from bot.content import texts
from bot.handlers.common import ensure_user, show_main
from bot.services import promo as promo_service
from bot.ui import photo_for, show

router = Router(name="promo")


class PromoStates(StatesGroup):
    code = State()


@router.callback_query(F.data == "promo:enter")
async def cb_enter(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(PromoStates.code)
    await show(
        callback,
        texts.PROMO_PROMPT,
        [[("Отмена", "promo:cancel")]],
        photo_for("promo"),
    )


@router.callback_query(F.data == "promo:cancel")
async def cb_cancel(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession
) -> None:
    await state.clear()
    await callback.answer("Отменено")
    user = await ensure_user(session, callback.from_user)
    await show_main(callback, session, user)


@router.message(PromoStates.code, F.text)
async def msg_code(
    message: Message, state: FSMContext, session: AsyncSession
) -> None:
    await state.clear()
    user = await ensure_user(session, message.from_user)
    status, promo = await promo_service.activate(session, user, message.text)

    if status == "ok" and promo:
        await message.answer(
            texts.PROMO_OK.format(code=promo.code, percent=promo.percent)
        )
    elif status == "active" and promo:
        await message.answer(
            texts.PROMO_ALREADY.format(code=promo.code, percent=promo.percent)
        )
    elif status == "exhausted":
        await message.answer(texts.PROMO_EXHAUSTED)
    elif status == "used":
        await message.answer(texts.PROMO_USED)
    else:
        await message.answer(texts.PROMO_INVALID)

    await show_main(message, session, user)
