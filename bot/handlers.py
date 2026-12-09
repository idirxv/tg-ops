"""Telegram handlers: /ping, /status, /docker commands, callback dispatch, rendering."""

from __future__ import annotations

import asyncio
import html
import logging
import time

from telegram import CallbackQuery, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot.config import BotMode, Config
from bot.dockhand import DockhandClient, DockhandError, DockhandTimeout
from bot.keyboards import (
    Action,
    CallbackError,
    confirm_stop_keyboard,
    decode,
    error_keyboard,
    stack_detail_keyboard,
    stack_list_keyboard,
)
from bot.stacks import STATUS_DOT, Stack, StackStatus, container_status, parse_stacks

log = logging.getLogger(__name__)

# Action -> (Dockhand endpoint verb, progress wording)
_ACTIONS = {
    Action.START: ("start", "Starting"),
    Action.CONFIRM_STOP: ("stop", "Stopping"),
    Action.RESTART: ("restart", "Restarting"),
}


def _config(context: ContextTypes.DEFAULT_TYPE) -> Config:
    return context.bot_data["config"]


def _client(context: ContextTypes.DEFAULT_TYPE) -> DockhandClient:
    return context.bot_data["client"]


def _in_flight(context: ContextTypes.DEFAULT_TYPE) -> set[str]:
    return context.bot_data.setdefault("in_flight", set())


def render_list(stacks: list[Stack]) -> str:
    if not stacks:
        return "No controllable stacks found in Dockhand."
    return "<b>Stacks</b> — tap one to manage it."


def _container_dot(state: str) -> str:
    return STATUS_DOT[container_status(state)]


def render_detail(stack: Stack) -> str:
    lines = [
        f"{STATUS_DOT[stack.status]} <b>{html.escape(stack.name)}</b>"
        f" — {stack.status.value}"
    ]
    for c in stack.containers:
        lines.append(
            f"{_container_dot(c.state)} <code>{html.escape(c.name)}</code>"
            f" ({html.escape(c.state)})"
        )
    if not stack.containers:
        lines.append("<i>no containers</i>")
    return "\n".join(lines)


def format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def render_status(
    config: Config,
    uptime_seconds: float,
    stacks: list[Stack] | None,
    error: str | None = None,
) -> str:
    mode = (
        BotMode.WEBHOOK.value if config.webhook is not None else BotMode.POLLING.value
    )
    lines = [
        "<b>Bot status</b>",
        f"Mode: <code>{mode}</code>",
        f"Uptime: <code>{format_uptime(uptime_seconds)}</code>",
    ]
    if error is not None or stacks is None:
        detail = html.escape(error or "unknown error")
        lines.append(f"Dockhand: 🔴 {detail}")
        return "\n".join(lines)

    lines.append("Dockhand: 🟢 reachable")
    total = len(config.allowed_stacks)
    running = sum(s.status is StackStatus.RUNNING for s in stacks)
    partial = sum(s.status is StackStatus.PARTIAL for s in stacks)
    stopped = sum(s.status is StackStatus.STOPPED for s in stacks)
    missing = total - len(stacks)
    breakdown: list[str] = []
    if partial:
        breakdown.append(f"{partial} partial")
    if stopped:
        breakdown.append(f"{stopped} stopped")
    if missing > 0:
        breakdown.append(f"{missing} not found")
    suffix = f" ({', '.join(breakdown)})" if breakdown else ""
    lines.append(f"Stacks: <b>{running}/{total}</b> running{suffix}")
    return "\n".join(lines)


async def _fetch_stacks(context: ContextTypes.DEFAULT_TYPE) -> list[Stack]:
    payload = await asyncio.to_thread(_client(context).list_stacks)
    return parse_stacks(payload, _config(context).allowed_stacks)


async def safe_answer(
    query: CallbackQuery, text: str | None = None, *, show_alert: bool = False
) -> None:
    """Answer a callback query, ignoring stale/expired query errors."""
    try:
        if text is None and not show_alert:
            await query.answer()
        else:
            await query.answer(text, show_alert=show_alert)
    except BadRequest as exc:
        msg = str(exc).lower()
        if "query is too old" not in msg and "query id is invalid" not in msg:
            raise
        log.debug("Ignoring expired callback query: %s", exc)


async def safe_edit(
    query: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup | None
) -> None:
    """Edit the callback message, ignoring Telegram's 'message is not
    modified' complaint (e.g. Refresh with unchanged status)."""
    try:
        await query.edit_message_text(
            text, reply_markup=keyboard, parse_mode=ParseMode.HTML
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def safe_delete(query: CallbackQuery) -> None:
    """Delete the callback message, falling back to clearing buttons when
    Telegram refuses (e.g. messages older than 48 hours)."""
    try:
        await query.delete_message()
    except BadRequest as exc:
        if "not found" in str(exc).lower():
            return
        log.debug("Could not delete message, clearing buttons instead: %s", exc)
        await safe_edit(query, "Panel closed.", None)
    except TypeError:
        log.debug("Message is inaccessible, cannot delete")


async def _show_list(query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE) -> None:
    stacks = await _fetch_stacks(context)
    await safe_edit(query, render_list(stacks), stack_list_keyboard(stacks))


async def _show_detail(
    query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, name: str
) -> None:
    stacks = await _fetch_stacks(context)
    stack = next((s for s in stacks if s.name == name), None)
    if stack is None:
        await safe_edit(
            query,
            f"⚠️ Stack <b>{html.escape(name)}</b> not found in Dockhand.",
            stack_list_keyboard(stacks),
        )
        return
    await safe_edit(query, render_detail(stack), stack_detail_keyboard(stack))


async def _run_action(
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    action: Action,
    name: str,
) -> None:
    verb, wording = _ACTIONS[action]
    user = query.from_user
    chat_id = query.message.chat.id if query.message else "?"
    # Audit trail: who changed what, and whether it worked.
    log.info(
        "Action %s on stack %r requested by user_id=%s (%s) in chat_id=%s",
        verb,
        name,
        user.id,
        f"@{user.username}" if user.username else user.full_name,
        chat_id,
    )
    await safe_edit(
        query,
        f"⏳ {wording} <b>{html.escape(name)}</b>…",
        None,  # no buttons while the action runs: prevents double-taps
    )
    try:
        await asyncio.to_thread(_client(context).stack_action, name, verb)
    except DockhandTimeout as exc:
        log.warning("Action %s on stack %r timed out: %s", verb, name, exc)
        # Retrying blindly could run the action twice.
        raise DockhandError(
            f"{exc}. The {verb} may still be running: tap Refresh to see the"
            " current state before retrying."
        ) from exc
    except DockhandError as exc:
        log.warning("Action %s on stack %r failed: %s", verb, name, exc)
        raise
    log.info("Action %s on stack %r succeeded", verb, name)
    try:
        await _show_detail(query, context, name)
    except (DockhandError, ValueError) as exc:
        log.warning("Post-%s refresh on stack %r failed: %s", verb, name, exc)
        await safe_edit(
            query,
            f"✅ {verb.capitalize()} succeeded for <b>{html.escape(name)}</b>, "
            f"but failed to refresh: {html.escape(str(exc))}",
            error_keyboard(name),
        )


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:  # CommandHandler always carries one
        return
    await message.reply_text("Pong")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:  # CommandHandler always carries one
        return
    config = _config(context)
    started_at: float | None = context.bot_data.get("started_at")
    uptime = 0.0 if started_at is None else time.monotonic() - started_at
    try:
        stacks = await _fetch_stacks(context)
    except (DockhandError, ValueError) as exc:
        log.error("/status failed to reach Dockhand: %s", exc)
        text = render_status(config, uptime, None, error=str(exc))
    else:
        text = render_status(config, uptime, stacks)
    await message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_docker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:  # CommandHandler always carries one
        return
    try:
        stacks = await _fetch_stacks(context)
    except (DockhandError, ValueError) as exc:
        log.error("/docker failed: %s", exc)
        await message.reply_text(f"⚠️ {exc}", reply_markup=error_keyboard())
        return
    await message.reply_text(
        render_list(stacks),
        reply_markup=stack_list_keyboard(stacks),
        parse_mode=ParseMode.HTML,
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:  # CallbackQueryHandler always carries one
        return
    try:
        action, stack_name = decode(query.data, _config(context).allowed_stacks)
    except CallbackError as exc:
        chat = update.effective_chat
        log.warning(
            "Rejected callback from chat_id=%s: %s", chat.id if chat else "?", exc
        )
        await safe_answer(query, "Expired or invalid — send /docker", show_alert=True)
        return

    if action in _ACTIONS:
        in_flight = _in_flight(context)
        if stack_name in in_flight:
            await safe_answer(
                query,
                f"An action is already running on {stack_name}",
                show_alert=True,
            )
            return
        in_flight.add(stack_name)
        try:
            await safe_answer(query)
            await _run_action(query, context, action, stack_name)
        except (DockhandError, ValueError) as exc:
            log.error("Callback %r failed: %s", query.data, exc)
            await safe_edit(
                query, f"⚠️ {html.escape(str(exc))}", error_keyboard(stack_name)
            )
        finally:
            in_flight.discard(stack_name)
        return

    await safe_answer(query)
    try:
        if action is Action.LIST:
            await _show_list(query, context)
        elif action is Action.SHOW:
            await _show_detail(query, context, stack_name)
        elif action is Action.STOP:
            await safe_edit(
                query,
                f"Stop <b>{html.escape(stack_name)}</b>?",
                confirm_stop_keyboard(stack_name),
            )
        elif action is Action.EXIT:
            await safe_delete(query)
    except (DockhandError, ValueError) as exc:
        log.error("Callback %r failed: %s", query.data, exc)
        await safe_edit(query, f"⚠️ {html.escape(str(exc))}", error_keyboard(stack_name))


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Unhandled error", exc_info=context.error)
