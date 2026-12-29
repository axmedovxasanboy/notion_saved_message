import os
from typing import Optional

from aiogram import Bot
from aiogram.types import CallbackQuery, Message

from bot import keyboards
from bot.model.bot_models import BotSteps, User
from bot.services import random_feed_service, review_service, user_service

ADMIN_CHAT_ID = os.getenv("CHAT_ID")


async def open_settings(message: Message, bot: Bot) -> None:
    chat_id = str(message.chat.id)
    if chat_id != ADMIN_CHAT_ID:
        await bot.send_message(chat_id, "Settings are admin-only.")
        return
    user = user_service.get_user_by_chat_id(chat_id)
    if user is None:
        return
    user.step = BotSteps.SETTINGS
    user_service.save_or_update_user(user=user)
    await bot.send_message(chat_id, _format(user), reply_markup=keyboards.get_settings_keyboard(user))


async def handle_callback(query: CallbackQuery, bot: Bot) -> None:
    if query.message is None or not query.data:
        return
    chat_id = str(query.message.chat.id)
    user = user_service.get_user_by_chat_id(chat_id)
    if user is None:
        await bot.answer_callback_query(query.id)
        return

    data = query.data
    if data.startswith("SET_AI_"):
        ai = data.replace("SET_AI_", "", 1)
        try:
            user = user_service.set_auto_title_ai(user, ai)
        except ValueError as exc:
            await bot.answer_callback_query(query.id, text=str(exc), show_alert=True)
            return
    elif data == "SET_AUTOSAVE_TOGGLE":
        user = user_service.set_auto_save(user, not user.auto_save)
    elif data == "SET_POSTS_SORT_TOGGLE":
        current = user.posts_sort_order or "desc"
        new_order = "asc" if current == "desc" else "desc"
        user = user_service.set_posts_sort_order(user, new_order)
    elif data.startswith("SET_FEED_MODE_"):
        try:
            user = user_service.set_feed_mode(user, data.replace("SET_FEED_MODE_", "", 1))
        except ValueError as exc:
            await bot.answer_callback_query(query.id, text=str(exc), show_alert=True)
            return
    elif data.startswith("SET_RANDOM_"):
        count = _parse_int(data, "SET_RANDOM_")
        if count is None:
            await bot.answer_callback_query(query.id)
            return
        user = user_service.set_random_feed_count(user, count)
    elif data.startswith("SET_SYNC_"):
        minutes = _parse_int(data, "SET_SYNC_")
        if minutes is None:
            await bot.answer_callback_query(query.id)
            return
        user = user_service.set_auto_sync_interval(user, minutes)
    else:
        await bot.answer_callback_query(query.id)
        return

    try:
        await bot.edit_message_text(
            text=_format(user),
            chat_id=query.message.chat.id,
            message_id=query.message.message_id,
            reply_markup=keyboards.get_settings_keyboard(user),
        )
    except Exception as exc:  # noqa: BLE001 — tapping the already-selected option changes nothing
        if "message is not modified" not in str(exc).lower():
            raise
    await bot.answer_callback_query(query.id, text="Saved.")


def _format(user: User) -> str:
    ai_label = "GPT" if user.auto_title_ai == "gpt" else "Claude"
    save_label = "ON" if user.auto_save else "OFF"
    sync = user.auto_sync_interval_minutes
    if sync <= 0:
        sync_label = "Off"
    elif sync < 60:
        sync_label = f"every {sync} minutes"
    elif sync % 60 == 0:
        hours = sync // 60
        sync_label = f"every {hours} hour{'s' if hours != 1 else ''}"
    else:
        sync_label = f"every {sync} minutes"
    sort_label = (
        "Newest first (by post date)"
        if (user.posts_sort_order or "desc") == "desc"
        else "Oldest first (by post date)"
    )
    sequential = review_service.is_sequential(user)
    if sequential:
        mode_label = (
            f"In order, {review_service.remaining()} post(s) left "
            "(each one repeats until you tag or delete it)"
        )
    else:
        mode_label = "Random"
    feed = user.random_feed_count or 0
    if feed <= 0:
        feed_label = "Off — nothing is sent" if sequential else "Off"
    else:
        feed_label = (
            f"{feed} per day, "
            f"{random_feed_service.WINDOW_START.strftime('%H:%M')}–"
            f"{random_feed_service.WINDOW_END.strftime('%H:%M')} "
            f"({random_feed_service.feed_timezone().key})"
        )
    return (
        "<b>⚙️ Settings</b>\n\n"
        f"🤖 Auto-title AI: <b>{ai_label}</b>\n"
        f"💾 Auto-save forwards: <b>{save_label}</b>\n"
        f"🗓 Posts order: <b>{sort_label}</b>\n"
        f"⏰ Auto-sync from Notion: <b>{sync_label}</b>\n"
        f"{'📖' if sequential else '🎲'} Feed mode: <b>{mode_label}</b>\n"
        f"📬 Daily posts: <b>{feed_label}</b>"
    )


def _parse_int(data: str, prefix: str) -> Optional[int]:
    raw = data.replace(prefix, "", 1)
    try:
        return int(raw)
    except ValueError:
        return None
