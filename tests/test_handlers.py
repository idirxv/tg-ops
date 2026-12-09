import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import BadRequest

from bot.config import Config
from bot.dockhand import DockhandError, DockhandTimeout
from bot.handlers import (
    cmd_docker,
    cmd_ping,
    cmd_status,
    format_uptime,
    on_callback,
    render_detail,
    render_list,
    render_status,
    safe_answer,
    safe_edit,
)
from bot.stacks import Container, Stack, StackStatus


def _ctx(config, client):
    context = MagicMock()
    context.bot_data = {"config": config, "client": client}
    return context


def _update(callback_data):
    q = AsyncMock()
    q.data = callback_data
    update = MagicMock()
    update.callback_query = q
    update.effective_chat.id = 111
    return update, q


def test_render_list_empty():
    assert "No controllable stacks" in render_list([])


def test_render_detail_shows_status_and_containers():
    stack = Stack(
        "media",
        StackStatus.PARTIAL,
        (Container("media-app-1", "running"), Container("media-db-1", "exited")),
    )
    text = render_detail(stack)
    assert "🟡" in text
    assert "media-app-1" in text
    assert "exited" in text


def test_render_detail_shows_yellow_for_restarting_container():
    stack = Stack(
        "media",
        StackStatus.PARTIAL,
        (Container("media-app-1", "restarting"), Container("media-db-1", "paused")),
    )
    text = render_detail(stack)
    assert "🟡 <code>media-app-1</code> (restarting)" in text
    assert "🟡 <code>media-db-1</code> (paused)" in text


def test_render_detail_escapes_html():
    stack = Stack("media", StackStatus.STOPPED, (Container("<b>x</b>", "exited"),))
    text = render_detail(stack)
    assert "<b>x</b>" not in text
    assert "&lt;b&gt;x&lt;/b&gt;" in text


async def test_invalid_callback_rejected_without_action(config):
    update, q = _update("start|not-allowlisted")
    client = MagicMock()
    await on_callback(update, _ctx(config, client))
    q.answer.assert_awaited_once()
    q.edit_message_text.assert_not_awaited()
    client.stack_action.assert_not_called()


async def test_stop_asks_for_confirmation_without_calling_api(config):
    update, q = _update("stop|media")
    client = MagicMock()
    await on_callback(update, _ctx(config, client))
    client.stack_action.assert_not_called()
    kb = q.edit_message_text.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == "cstop|media"


async def test_confirmed_stop_calls_api_and_rerenders(config):
    client = MagicMock()
    client.list_stacks.return_value = [
        {"name": "media", "status": "stopped", "containers": []}
    ]
    update, q = _update("cstop|media")
    await on_callback(update, _ctx(config, client))
    client.stack_action.assert_called_once_with("media", "stop")
    final_text = q.edit_message_text.await_args.args[0]
    assert "🔴" in final_text


async def test_start_calls_api(config):
    client = MagicMock()
    client.list_stacks.return_value = [
        {
            "name": "media",
            "status": "running",
            "containerDetails": [{"name": "c", "state": "running"}],
        }
    ]
    update, _ = _update("start|media")
    await on_callback(update, _ctx(config, client))
    client.stack_action.assert_called_once_with("media", "start")


async def test_dockhand_error_reported_to_user(config):
    client = MagicMock()
    client.list_stacks.side_effect = DockhandError("Dockhand unreachable (X)")
    update, q = _update("show|media")
    await on_callback(update, _ctx(config, client))
    text = q.edit_message_text.await_args.args[0]
    assert "⚠" in text


async def test_action_is_audit_logged(config, caplog):
    client = MagicMock()
    client.list_stacks.return_value = [{"name": "media", "status": "running"}]
    update, q = _update("restart|media")
    q.from_user.id = 42
    q.from_user.username = "alice"
    with caplog.at_level("INFO", logger="bot.handlers"):
        await on_callback(update, _ctx(config, client))
    assert "restart on stack 'media' requested by user_id=42 (@alice)" in caplog.text
    assert "restart on stack 'media' succeeded" in caplog.text


async def test_action_timeout_warns_before_retry(config):
    client = MagicMock()
    client.stack_action.side_effect = DockhandTimeout("did not answer within 180s")
    update, q = _update("restart|media")
    await on_callback(update, _ctx(config, client))
    call = q.edit_message_text.await_args
    assert "may still be running" in call.args[0]
    # Recovery buttons point at the same stack, not a dead end.
    refresh = call.kwargs["reply_markup"].inline_keyboard[0][0]
    assert refresh.callback_data == "show|media"


async def test_post_action_refresh_failure_still_confirms_action_succeeded(config):
    client = MagicMock()
    client.list_stacks.side_effect = DockhandError("Dockhand unreachable (X)")
    update, q = _update("restart|media")
    await on_callback(update, _ctx(config, client))
    client.stack_action.assert_called_once_with("media", "restart")
    text = q.edit_message_text.await_args.args[0]
    assert "Restart succeeded" in text
    assert "failed to refresh" in text


async def test_exit_deletes_message(config):
    update, q = _update("exit|")
    await on_callback(update, _ctx(config, MagicMock()))
    q.delete_message.assert_awaited_once()
    q.edit_message_text.assert_not_awaited()


async def test_exit_falls_back_to_clearing_buttons_when_too_old(config):
    update, q = _update("exit|")
    q.delete_message.side_effect = BadRequest("Message can't be deleted for everyone")
    await on_callback(update, _ctx(config, MagicMock()))
    call = q.edit_message_text.await_args
    assert "Panel closed" in call.args[0]
    assert call.kwargs["reply_markup"] is None


async def test_exit_ignores_already_deleted_or_inaccessible_message(config):
    for exc in (BadRequest("Message to delete not found"), TypeError("inaccessible")):
        update, q = _update("exit|")
        q.delete_message.side_effect = exc
        await on_callback(update, _ctx(config, MagicMock()))
        q.edit_message_text.assert_not_awaited()


async def test_safe_answer_ignores_expired_query():
    q = AsyncMock()
    q.answer.side_effect = BadRequest(
        "Query is too old and response timeout expired or query ID is invalid"
    )
    await safe_answer(q)


async def test_safe_answer_reraises_other_bad_request():
    q = AsyncMock()
    q.answer.side_effect = BadRequest("Something else")
    with pytest.raises(BadRequest, match="Something else"):
        await safe_answer(q)


async def test_safe_edit_swallows_not_modified_only():
    q = AsyncMock()
    q.edit_message_text.side_effect = BadRequest("Message is not modified")
    await safe_edit(q, "hi", None)

    q.edit_message_text.side_effect = BadRequest("Message too long")
    with pytest.raises(BadRequest, match="Message too long"):
        await safe_edit(q, "hi", None)


async def test_concurrent_action_on_same_stack_is_blocked(config):
    started = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_action(name, verb):
        loop.call_soon_threadsafe(started.set)
        fut = asyncio.run_coroutine_threadsafe(release.wait(), loop)
        fut.result(timeout=5)

    client = MagicMock()
    client.stack_action.side_effect = slow_action
    client.list_stacks.return_value = [{"name": "media", "status": "running"}]
    ctx = _ctx(config, client)

    u1, _ = _update("restart|media")
    u2, q2 = _update("restart|media")

    task1 = asyncio.create_task(on_callback(u1, ctx))
    await started.wait()

    # Second tap while first is in flight: alerted, no duplicate Dockhand call.
    await on_callback(u2, ctx)
    q2.answer.assert_awaited_once()
    assert "already running" in q2.answer.await_args.args[0]
    assert q2.answer.await_args.kwargs["show_alert"] is True

    release.set()
    await task1
    client.stack_action.assert_called_once_with("media", "restart")
    assert "media" not in ctx.bot_data["in_flight"]


async def test_cmd_ping_replies_pong(config):
    update = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    await cmd_ping(update, _ctx(config, MagicMock()))
    update.effective_message.reply_text.assert_awaited_once_with("Pong")


async def test_cmd_docker_error_includes_recovery_buttons(config):
    client = MagicMock()
    client.list_stacks.side_effect = DockhandError("Dockhand unreachable (X)")
    update = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    await cmd_docker(update, _ctx(config, client))
    call = update.effective_message.reply_text.await_args
    assert "⚠️" in call.args[0]
    kb = call.kwargs["reply_markup"]
    assert [b.callback_data for b in kb.inline_keyboard[0]] == ["list|", "exit|"]


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-5, "0s"),
        (0, "0s"),
        (42, "42s"),
        (65, "1m 5s"),
        (3665, "1h 1m"),
        (90120, "1d 1h 2m"),
    ],
)
def test_format_uptime(seconds, expected):
    assert format_uptime(seconds) == expected


def test_render_status_healthy_and_webhook_mode(webhook_env):
    cfg = Config.from_env(webhook_env)
    text = render_status(
        cfg,
        3660,
        [Stack("media", StackStatus.RUNNING), Stack("vpn", StackStatus.RUNNING)],
    )
    assert "Mode: <code>webhook</code>" in text
    assert "Uptime: <code>1h 1m</code>" in text
    assert "Dockhand: 🟢 reachable" in text
    assert "Stacks: <b>2/2</b> running" in text
    assert "(" not in text


def test_render_status_shows_breakdown_when_degraded_or_missing(config):
    text = render_status(
        config,
        125,
        [Stack("media", StackStatus.PARTIAL)],
    )
    assert "Mode: <code>polling</code>" in text
    assert "Stacks: <b>0/2</b> running (1 partial, 1 not found)" in text


def test_render_status_escapes_dockhand_error(config):
    text = render_status(config, 10, None, error="<boom>")
    assert "Dockhand: 🔴 &lt;boom&gt;" in text


async def test_cmd_status_reports_dockhand_and_stacks(config):
    client = MagicMock()
    client.list_stacks.return_value = [
        {"name": "media", "status": "running", "containerDetails": []},
        {"name": "vpn", "status": "stopped", "containerDetails": []},
    ]
    ctx = _ctx(config, client)
    ctx.bot_data["started_at"] = 0.0
    update = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    await cmd_status(update, ctx)
    call = update.effective_message.reply_text.await_args
    assert "Dockhand: 🟢 reachable" in call.args[0]
    assert "Stacks: <b>1/2</b> running (1 stopped)" in call.args[0]


async def test_cmd_status_still_replies_when_dockhand_unreachable(config):
    client = MagicMock()
    client.list_stacks.side_effect = DockhandError("Dockhand unreachable (X)")
    update = MagicMock()
    update.effective_message.reply_text = AsyncMock()
    await cmd_status(update, _ctx(config, client))
    text = update.effective_message.reply_text.await_args.args[0]
    assert "Mode: <code>polling</code>" in text
    assert "Dockhand: 🔴 Dockhand unreachable (X)" in text
