"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import asyncio
import inspect
import warnings
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch

import pytest
from microsoft_teams.api import (
    Account,
    ApiClient,
    ConversationAccount,
    ConversationReference,
    MessageActivityInput,
    SentActivity,
    TypingActivityInput,
)
from microsoft_teams.apps import HttpStream
from microsoft_teams.apps.context_streamer import ContextStreamer
from microsoft_teams.apps.plugins.streamer import StreamerProtocol, TerminalStreamError
from microsoft_teams.cards import AdaptiveCard, TextBlock
from microsoft_teams.common import ExperimentalWarning


def test_construction_does_not_read_or_invoke_the_transport():
    transport = MagicMock(spec=StreamerProtocol)
    getters = []
    for name in ("canceled", "timed_out", "closed", "count", "sequence"):
        getter = PropertyMock(side_effect=AssertionError(f"Constructor read {name}"))
        setattr(type(transport), name, getter)
        getters.append(getter)

    ContextStreamer(transport, MagicMock())

    assert transport.mock_calls == []
    for getter in getters:
        getter.assert_not_called()


def test_operations_forward_original_payloads_formats_and_handlers():
    transport = MagicMock(spec=StreamerProtocol)
    stream = ContextStreamer(transport, MagicMock())
    message = MessageActivityInput(text="Answer").add_card(AdaptiveCard(body=[TextBlock(text="Card")]))
    typing = TypingActivityInput(text="Thinking")
    on_chunk = AsyncMock()
    on_close = AsyncMock()

    stream.on_chunk(on_chunk)
    stream.on_close(on_close)
    stream.emit("First")
    stream.emit(message)
    stream.emit(typing)
    stream.update("Thinking", "extendedmarkdown")
    stream.update("Default")
    stream.update("Explicit default", None)
    stream.clear_text()

    assert transport.mock_calls == [
        call.on_chunk(on_chunk),
        call.on_close(on_close),
        call.emit("First"),
        call.emit(message),
        call.emit(typing),
        call.update("Thinking", "extendedmarkdown"),
        call.update("Default", None),
        call.update("Explicit default", None),
        call.clear_text(),
    ]
    assert transport.emit.call_args_list[1].args[0] is message
    assert transport.emit.call_args_list[2].args[0] is typing
    assert transport.on_chunk.call_args.args[0] is on_chunk
    assert transport.on_close.call_args.args[0] is on_close


@pytest.mark.parametrize("timed_out", [False, True, None], ids=["false", "true", "unsupported"])
def test_timed_out_forwards_live_state_or_defaults_for_standalone_streams(timed_out):
    transport = MagicMock(spec=StreamerProtocol)
    if timed_out is not None:
        transport.timed_out = timed_out
    stream = ContextStreamer(transport, MagicMock())

    assert stream.timed_out is (timed_out if timed_out is not None else False)
    transport.timed_out = not timed_out
    assert stream.timed_out is (not timed_out)


@pytest.mark.asyncio
async def test_live_state_callbacks_and_clear_text_survive_close_and_reopen():
    client = MagicMock(spec=ApiClient)
    client.from_service_url.return_value = client
    client.conversations = MagicMock()
    client.conversations.create_activity = AsyncMock(
        side_effect=lambda conversation_id, activity: SentActivity(id="stream-id", activity_params=activity)
    )
    ref = ConversationReference(
        service_url="https://example.com",
        bot=Account(id="bot"),
        conversation=ConversationAccount(id="chat"),
        channel_id="msteams",
    )
    transport = HttpStream(client, ref)
    stream = ContextStreamer(transport, MagicMock())
    chunks = asyncio.Queue()
    closes = asyncio.Queue()

    async def on_chunk(activity):
        chunks.put_nowait(activity)

    async def on_close(activity):
        closes.put_nowait(activity)

    with patch.object(transport, "on_chunk", wraps=transport.on_chunk) as register_chunk:
        with patch.object(transport, "on_close", wraps=transport.on_close) as register_close:
            stream.on_chunk(on_chunk)
            stream.on_close(on_close)
    register_chunk.assert_called_once_with(on_chunk)
    register_close.assert_called_once_with(on_close)

    for restart in ("emit", "update"):
        if restart == "update":
            stream.update("Thinking")
            await transport._pending
            await asyncio.wait_for(chunks.get(), timeout=1)
        stream.emit("Discarded text")
        assert not stream.closed
        assert stream.count == transport.count == 1
        before_flush = stream.sequence
        await transport._pending
        chunk = await asyncio.wait_for(chunks.get(), timeout=1)
        assert chunk.activity_params.text == "Discarded text"
        assert stream.count == transport.count == 0
        assert stream.sequence == transport.sequence == before_flush + 1
        stream.clear_text()
        stream.emit(MessageActivityInput().add_card(AdaptiveCard(body=[TextBlock(text="Card only")])))
        result = await stream.close()

        assert result is not None
        assert result.activity_params.text == ""
        assert result.activity_params.attachments
        assert await asyncio.wait_for(closes.get(), timeout=1) is result
        assert stream.closed is transport.closed is True
        assert await stream.close() is result
        assert closes.empty()
        frame = inspect.currentframe()
        assert frame is not None
        with pytest.warns(DeprecationWarning, match="Teams no longer supports stopping a stream") as warnings:
            expected_line = frame.f_lineno + 1
            assert stream.canceled is False
        assert len(warnings) == 1
        assert warnings[0].filename == __file__
        assert warnings[0].lineno == expected_line

    assert stream.timed_out is False
    transport._timed_out = True
    assert stream.timed_out is True

    for name in ("canceled", "timed_out", "closed", "count", "sequence"):
        with pytest.raises(AttributeError):
            setattr(stream, name, 0)
    assert ContextStreamer.canceled.fget.__deprecated__ == HttpStream.canceled.fget.__deprecated__


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["result", "empty", "error", "cancel"])
async def test_async_close_preserves_completion_result_error_and_cancellation(outcome):
    transport = MagicMock(spec=StreamerProtocol)
    started = asyncio.Event()
    release = asyncio.Event()
    canceled = asyncio.Event()
    result = SentActivity(id="answer", activity_params=MessageActivityInput(text="Answer"))
    failure = TerminalStreamError("Rejected startup")

    async def close():
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            canceled.set()
            raise
        if outcome == "error":
            raise failure
        return None if outcome == "empty" else result

    transport.close = AsyncMock(side_effect=close)
    stream = ContextStreamer(transport, MagicMock())
    task = asyncio.create_task(stream.close())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert not task.done()
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert canceled.is_set()
        else:
            release.set()
            if outcome == "error":
                with pytest.raises(TerminalStreamError) as caught:
                    await task
                assert caught.value is failure
            else:
                assert await task is (None if outcome == "empty" else result)
        transport.close.assert_awaited_once_with()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_only_factory_calls_warn_with_the_threading_diagnostic():
    default = MagicMock(spec=StreamerProtocol)
    children = [MagicMock(spec=StreamerProtocol), MagicMock(spec=StreamerProtocol)]
    create = MagicMock(side_effect=children)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ExperimentalWarning)
        stream = ContextStreamer(default, create)
        assert stream.closed is default.closed
        assert stream.count is default.count
        assert stream.sequence is default.sequence
        stream.emit("Default response")
        stream.update("Thinking")
        await stream.close()
        assert caught == []

        assert stream.create() is children[0]
        assert stream.create(placement="match_level") is children[1]

    assert len(caught) == 2
    assert all(w.category is ExperimentalWarning for w in caught)
    assert all("ExperimentalTeamsThreading" in str(w.message) for w in caught)
    assert create.call_args_list == [call("thread"), call("match_level")]

    with warnings.catch_warnings():
        warnings.simplefilter("error", ExperimentalWarning)
        with pytest.raises(ExperimentalWarning, match="ExperimentalTeamsThreading"):
            stream.create()
    assert create.call_count == 2


@pytest.mark.asyncio
async def test_factory_returns_fresh_children_without_closing_or_replacing_the_default():
    default = MagicMock(spec=StreamerProtocol)
    children = [MagicMock(spec=StreamerProtocol), MagicMock(spec=StreamerProtocol)]
    create = MagicMock(side_effect=children)
    stream = ContextStreamer(default, create)
    registered = MagicMock()
    stream._on_stream_created(registered)

    first = stream.create()
    await default.close()
    second = stream.create(placement="match_level")
    await first.close()

    assert first is children[0]
    assert second is children[1]
    assert not hasattr(first, "create")
    assert create.call_args_list == [call("thread"), call("match_level")]
    assert registered.call_args_list == [call(first), call(second)]
    children[0].close.assert_awaited_once()
    children[1].close.assert_not_awaited()
    default.close.assert_awaited_once()
    await stream.close()
    assert default.close.await_count == 2
    children[1].close.assert_not_awaited()


@pytest.mark.parametrize("placement", ["unknown", "", None, 0, []])
def test_invalid_placement_rejects_before_construction_or_notification(placement):
    default = MagicMock(spec=StreamerProtocol)
    create = MagicMock()
    registered = MagicMock()
    stream = ContextStreamer(default, create)
    stream._on_stream_created(registered)

    with pytest.warns(ExperimentalWarning, match="ExperimentalTeamsThreading"):
        with pytest.raises(ValueError, match="Unsupported stream placement"):
            stream.create(placement=placement)

    create.assert_not_called()
    registered.assert_not_called()
    assert default.mock_calls == []


def test_creation_hook_cannot_be_replaced_or_registered_twice():
    default = MagicMock(spec=StreamerProtocol)
    child = MagicMock(spec=StreamerProtocol)
    create = MagicMock(return_value=child)
    original = MagicMock()
    replacement = MagicMock()
    stream = ContextStreamer(default, create)
    stream._on_stream_created(original)

    for handler in (original, replacement):
        with pytest.raises(RuntimeError, match="already registered"):
            stream._on_stream_created(handler)
    assert stream.create(placement="thread") is child

    original.assert_called_once_with(child)
    replacement.assert_not_called()
