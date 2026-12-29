"""The "Keyingisi ▶️" button of the "In order" feed: open the next post right
away instead of waiting for its slot.

It never skips: the queue only moves past a post once that post is tagged or
gone, so pressing it earlier just brings the current post up again.
"""

from aiogram import Bot
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

from bot import keyboards
from bot.services import random_feed_service, review_service, user_service


async def show_next(query: CallbackQuery, bot: Bot) -> None:
    """REVIEW_NEXT — send the post the queue is at as a new message."""
    if query.message is None:
        return
    chat_id = str(query.message.chat.id)
    if not review_service.is_sequential(user_service.get_user_by_chat_id(chat_id)):
        await bot.answer_callback_query(
            query.id, text="“In order” mode is off — turn it on in Settings.", show_alert=True,
        )
        return
    if not review_service.remaining():
        await bot.answer_callback_query(query.id, text="🎉 Every post is tagged.", show_alert=True)
        return

    await bot.answer_callback_query(query.id)
    await _drop_button(query, bot)
    await random_feed_service.send_one(bot, chat_id)


async def offer_next(bot: Bot, chat_id: str, post_id: int) -> None:
    """After a delete or merge finished the current post, offer the next one.

    No-op in random mode, for any other post, and while the post still needs a
    tag (`tags.require_tags` handles that case)."""
    if not review_service.is_current(user_service.get_user_by_chat_id(chat_id), post_id):
        return
    if review_service.needs_tag(post_id):
        return
    left = review_service.remaining()
    if left:
        await bot.send_message(
            chat_id, f"✅ Done. {left} post(s) left.",
            reply_markup=keyboards.get_next_post_keyboard(),
        )
    else:
        await bot.send_message(chat_id, "🎉 Done — that was the last untagged post.")


async def _drop_button(query: CallbackQuery, bot: Bot) -> None:
    """Take the used button off its message so a second tap can't send a copy."""
    markup = getattr(query.message, "reply_markup", None)
    if markup is None:
        return
    rows = [
        [b for b in row if b.callback_data != keyboards.REVIEW_NEXT]
        for row in markup.inline_keyboard
    ]
    try:
        await bot.edit_message_reply_markup(
            chat_id=query.message.chat.id,
            message_id=query.message.message_id,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row]),
        )
    except Exception:  # noqa: BLE001 — cosmetic; the next post must still be sent
        pass
