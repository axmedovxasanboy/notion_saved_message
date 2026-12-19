"""Daily check-in decision prompt.

Every day at 10:30 (Asia/Tashkent) the admin gets a message with two buttons:

* **Yuborish** — the scheduled check-in in "Saboxat apkam" is sent right now
  (MCP tool ``checkin_send_now``; the server deletes the scheduled copy).
* **Ertaga qoldirish** — today's scheduled check-in is replaced with one for
  tomorrow 14:00 (MCP tool ``checkin``).
* **No answer** — nothing is done: the already-scheduled message goes out by
  itself at 14:00 and no new one is scheduled. At 14:00 the prompt's buttons
  are removed so a late tap can't act on a message that has already gone.

The Telegram side (which chat, which text) lives entirely in the MCP server;
this module only decides *when* to call which tool. The server URL comes from
``TG_MCP_URL`` (see ``mcp_client``); the feature stays off without it.

State (the day's prompt message id and the decision) is kept in a small JSON
file in DATA_DIR, so a restart neither re-sends the prompt nor forgets that the
day was already decided.
"""

import asyncio
import html
import json
import logging
import os
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import CallbackQuery, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services import mcp_client

_log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Tashkent")
PROMPT_AT = time(10, 30)
DEADLINE = time(14, 0)  # when the scheduled check-in goes out on its own

TOOL_SEND_NOW = "checkin_send_now"
TOOL_POSTPONE = "checkin"
TOOL_STATUS = "checkin_status"

CB_SEND = "CHECKIN_SEND_"
CB_LATER = "CHECKIN_LATER_"

PROMPT_TEXT = "Rejalashtirilgan xabar uchun sizning qaroringiz"

_POLL_SECONDS = 30

# Serialises button handling and the 14:00 expiry, so a double tap can't call a
# tool twice and the deadline can't expire a prompt mid-call.
_lock = asyncio.Lock()

_PROJECT_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# Persistent state
# ---------------------------------------------------------------------------

def _state_path() -> Path:
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    if not data_dir.is_absolute():
        data_dir = _PROJECT_ROOT / data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "checkin_state.json"


def _load_state() -> dict:
    try:
        with _state_path().open(encoding="utf-8") as fh:
            state = json.load(fh)
        return state if isinstance(state, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        _log.error("Check-in: unreadable state file, starting fresh: %s", exc)
        return {}


def _save_state(state: dict) -> None:
    path = _state_path()
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(TZ)


def admin_user_id() -> Optional[int]:
    raw = (os.getenv("CHAT_ID") or "").strip()
    try:
        return int(raw)
    except ValueError:
        return None


def _keyboard(day: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="Yuborish", callback_data=f"{CB_SEND}{day}")
    builder.button(text="Ertaga qoldirish", callback_data=f"{CB_LATER}{day}")
    builder.adjust(2)
    return builder.as_markup()


def _fmt_time(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return str(iso)


def _scheduled_times(data: Any) -> list[str]:
    """Pull the check-in times out of a checkin_status payload
    (a list of {time_tashkent, created_by_checkin, ...})."""
    items = data if isinstance(data, list) else []
    return [
        _fmt_time(item["time_tashkent"])
        for item in items
        if isinstance(item, dict) and item.get("time_tashkent")
        and item.get("created_by_checkin", True)
    ]


async def _status_line() -> str:
    """Best-effort one-liner about what is scheduled; never raises."""
    try:
        result = await mcp_client.call_tool(TOOL_STATUS)
    except mcp_client.McpError as exc:
        _log.warning("Check-in: status unavailable: %s", exc)
        return ""
    times = _scheduled_times(mcp_client.tool_result_data(result))
    if not times:
        return "\n\n<i>Hozircha rejalashtirilgan check-in xabar topilmadi.</i>"
    return "\n\nRejalashtirilgan: <b>" + html.escape(", ".join(times)) + "</b>"


async def _edit(bot: Bot, chat_id: str, message_id: int, text: str,
                markup: Optional[InlineKeyboardMarkup] = None) -> None:
    try:
        await bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id, reply_markup=markup,
        )
    except Exception as exc:  # noqa: BLE001 — message deleted / unchanged / too old
        _log.warning("Check-in: could not edit prompt message: %s", exc)


# ---------------------------------------------------------------------------
# Background loop
# ---------------------------------------------------------------------------

async def _send_prompt(bot: Bot, chat_id: str, today: str) -> None:
    text = PROMPT_TEXT + await _status_line()
    msg = await bot.send_message(chat_id, text, reply_markup=_keyboard(today))
    _save_state({"date": today, "message_id": msg.message_id, "decision": None})
    _log.info("Check-in: decision prompt sent for %s", today)


async def _expire(bot: Bot, chat_id: str, state: dict) -> None:
    state["decision"] = "expired"
    _save_state(state)
    if state.get("message_id"):
        await _edit(
            bot, chat_id, int(state["message_id"]),
            f"{PROMPT_TEXT}\n\n⌛ Hech narsa tanlanmadi — rejalashtirilgan xabar "
            f"{DEADLINE.strftime('%H:%M')} da o'zi ketdi, ertangisi qo'yilmadi.",
        )
    _log.info("Check-in: no decision for %s; left to the scheduled send", state.get("date"))


async def _tick(bot: Bot, chat_id: str) -> None:
    now = _now()
    today = now.date().isoformat()
    state = _load_state()

    # Past the deadline (today's, or a previous day's prompt left open while
    # the bot was down) with no decision: drop the buttons.
    if state.get("date") and state.get("decision") is None and (
        state["date"] < today or now.time() >= DEADLINE
    ):
        async with _lock:
            state = _load_state()
            if state.get("decision") is None:
                await _expire(bot, chat_id, state)
        return

    if state.get("date") != today and PROMPT_AT <= now.time() < DEADLINE:
        await _send_prompt(bot, chat_id, today)


async def checkin_loop(bot: Bot) -> None:
    """Background task: send the daily prompt and expire it at 14:00."""
    chat_id = (os.getenv("CHAT_ID") or "").strip()
    if not chat_id:
        _log.warning("Check-in: CHAT_ID is not set; feature disabled")
        return
    if not mcp_client.is_configured():
        _log.warning("Check-in: TG_MCP_URL is not set; feature disabled")
        return

    _log.info(
        "Check-in prompt active: daily at %s, deadline %s (%s)",
        PROMPT_AT.strftime("%H:%M"), DEADLINE.strftime("%H:%M"), TZ.key,
    )
    await asyncio.sleep(20)  # let startup settle, like the other loops

    while True:
        try:
            await _tick(bot, chat_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a bad tick must not kill the loop
            _log.error("Check-in: tick failed: %s", exc, exc_info=True)
        await asyncio.sleep(_POLL_SECONDS)


# ---------------------------------------------------------------------------
# Button handling
# ---------------------------------------------------------------------------

async def _answer(query: CallbackQuery, text: str, alert: bool = False) -> None:
    try:
        await query.answer(text, show_alert=alert)
    except Exception:  # noqa: BLE001 — query may already be too old to ack
        pass


async def handle_callback(query: CallbackQuery, bot: Bot) -> None:
    # Only the admin, identified by Telegram user id (not by chat).
    admin_id = admin_user_id()
    if query.from_user is None or admin_id is None or query.from_user.id != admin_id:
        await _answer(query, "Bu tugma siz uchun emas.", alert=True)
        return

    data = query.data or ""
    if data.startswith(CB_SEND):
        action, day = "send", data[len(CB_SEND):]
    elif data.startswith(CB_LATER):
        action, day = "later", data[len(CB_LATER):]
    else:
        await _answer(query)
        return

    message = query.message
    chat_id = str(message.chat.id) if message else (os.getenv("CHAT_ID") or "")
    message_id = message.message_id if message else None

    async with _lock:
        now = _now()
        today = now.date().isoformat()
        state = _load_state()

        stale = (
            day != today
            or state.get("date") != today
            or (message_id is not None and state.get("message_id") != message_id)
            or now.time() >= DEADLINE
        )
        if state.get("date") == day and state.get("decision") not in (None, "expired"):
            await _answer(query, "Bu kun uchun qaror allaqachon qabul qilingan.")
            return
        if stale:
            await _answer(query, "Bu so'rov eskirgan.")
            if message_id is not None:
                await _edit(bot, chat_id, message_id,
                            f"{PROMPT_TEXT}\n\n⌛ So'rov muddati tugagan.")
            return

        await _answer(query, "Bajarilmoqda…")
        if message_id is not None:
            await _edit(bot, chat_id, message_id, f"{PROMPT_TEXT}\n\n⏳ Bajarilmoqda…")

        tool = TOOL_SEND_NOW if action == "send" else TOOL_POSTPONE
        try:
            await mcp_client.call_tool(tool)
        except mcp_client.McpError as exc:
            _log.error("Check-in: %s failed: %s", tool, exc)
            if message_id is not None:
                await _edit(
                    bot, chat_id, message_id,
                    f"{PROMPT_TEXT}\n\n❌ Bajarilmadi: <code>{html.escape(str(exc))}</code>\n"
                    "Qayta urinib ko'ring.",
                    _keyboard(today),
                )
            return

        state["decision"] = "sent" if action == "send" else "postponed"
        state["decided_at"] = now.isoformat(timespec="seconds")
        _save_state(state)
        _log.info("Check-in: %s for %s via %s", state["decision"], today, tool)

        if action == "send":
            result_text = "✅ Check-in xabar hozir yuborildi, rejalashtirilgani o'chirildi."
        else:
            tomorrow = date.fromordinal(now.date().toordinal() + 1)
            result_text = (
                f"🕑 Xabar ertaga — {tomorrow.strftime('%d.%m.%Y')} "
                f"{DEADLINE.strftime('%H:%M')} ga qoldirildi."
            )
        if message_id is not None:
            await _edit(bot, chat_id, message_id, f"{PROMPT_TEXT}\n\n{result_text}")
