"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""
# pyright: basic

import asyncio
import json
import logging
import traceback
import warnings
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from httpx2 import HTTPStatusError, Request, Response
from microsoft_teams import apps
from microsoft_teams.api import (
    Account,
    ApiClient,
    CardAction,
    CardActionType,
    ChannelData,
    ConversationAccount,
    ConversationReference,
    MessageActivityInput,
    PlanInfoEntity,
    SensitivityUsageInfo,
    SentActivity,
    SuggestedActions,
    TypingActivityInput,
)
from microsoft_teams.api.clients.conversation import ConversationClient
from microsoft_teams.apps import HttpStream, StreamOptions, StreamReplyChain, plugins
from microsoft_teams.apps.plugins import (
    StreamNotAllowedError,
    StreamTimedOutError,
    TerminalStreamError,
)
from microsoft_teams.apps.plugins.streamer import PlanConflictStreamError, StreamCancelledError, StreamerProtocol
from microsoft_teams.cards import AdaptiveCard, TextBlock
from microsoft_teams.common import ExperimentalWarning
from microsoft_teams.common.http import Client, ClientOptions


@pytest.mark.parametrize("args", [(), ("legacy",), ("legacy", 1, None)])
def test_stream_cancelled_error_compatibility(args):
    assert apps.StreamCancelledError is plugins.StreamCancelledError is StreamCancelledError
    assert "StreamCancelledError" in apps.__all__
    assert "StreamCancelledError" in plugins.__all__

    with pytest.warns(
        DeprecationWarning,
        match="StreamCancelledError is deprecated",
    ) as warnings:
        error = StreamCancelledError(*args)

    assert warnings[0].filename == __file__
    assert error.args == args
    assert str(error) == str(asyncio.CancelledError(*args))
    assert isinstance(error, asyncio.CancelledError)
    assert not isinstance(error, Exception)
    with pytest.raises(asyncio.CancelledError) as caught:
        raise error
    assert caught.value is error


@pytest.mark.parametrize("stream_type", [HttpStream, StreamerProtocol])
def test_canceled_remains_a_deprecated_read_only_property(stream_type):
    descriptor = vars(stream_type)["canceled"]
    assert isinstance(descriptor, property)
    assert descriptor.fset is None
    assert descriptor.fget is not None
    assert "Teams no longer supports stopping a stream" in vars(descriptor.fget)["__deprecated__"]


class TestHttpStream:
    @pytest.fixture
    async def cleanup_stream_tasks(self):
        before = asyncio.all_tasks()
        yield
        created = asyncio.all_tasks() - before
        current = asyncio.current_task()
        if current is not None:
            created.discard(current)
        for task in created:
            task.cancel()
        await asyncio.gather(*created, return_exceptions=True)

    @pytest.fixture
    def mock_logger(self):
        return MagicMock()

    @pytest.fixture
    def mock_api_client(self):
        client = MagicMock(spec=ApiClient)

        mock_conversations = MagicMock()
        client.conversations = mock_conversations
        client.from_service_url.return_value = client

        client.send_call_count = 0
        client.sent_activities = []

        async def mock_send(conversation_id, activity):
            client.send_call_count += 1
            client.sent_activities.append(activity)

            stream_id = next(
                (
                    entity.stream_id
                    for entity in (activity.entities or [])
                    if entity.type == "streaminfo" and entity.stream_id
                ),
                None,
            )
            if stream_id:
                return SentActivity(id="DO_NOT_USE_PLACEHOLDER_ID", activity_params=activity)

            return SentActivity(id=f"activity-{client.send_call_count}", activity_params=activity)

        client.conversations.create_activity = mock_send

        return client

    @pytest.fixture
    def conversation_reference(self):
        return ConversationReference(
            service_url="https://smba.trafficmanager.net/teams/",
            bot=Account(id="test-bot", name="Test Bot"),
            conversation=ConversationAccount(id="test-conversation", conversation_type="personal"),
            activity_id="test-activity",
            channel_id="msteams",
        )

    @pytest.fixture
    def http_stream(self, mock_api_client, conversation_reference):
        return HttpStream(mock_api_client, conversation_reference)

    @pytest.mark.asyncio
    async def test_canceled_compatibility_across_stream_cycles(self, http_stream):
        def assert_not_canceled():
            with pytest.warns(DeprecationWarning, match="Teams no longer supports stopping a stream") as warnings:
                assert http_stream.canceled is False
            assert warnings[0].filename == __file__

        assert_not_canceled()
        with pytest.raises(AttributeError):
            http_stream.canceled = True

        for text in ("first", "second"):
            http_stream.emit(text)
            await http_stream._pending
            assert_not_canceled()
            assert await http_stream.close() is not None
            assert_not_canceled()

    @pytest.fixture
    def patch_loop_call_later(self):
        """Patch the event loop call_later to store scheduled callbacks."""
        scheduled = []

        def _patch(loop):
            def mock_call_later(delay, callback, *args):
                scheduled.append((callback, args))
                return MagicMock()  # fake TimerHandle

            return patch.object(loop, "call_later", side_effect=mock_call_later), scheduled

        return _patch

    async def _run_scheduled_flushes(self, scheduled):
        """Helper to run all scheduled flush callbacks asynchronously."""
        while scheduled:
            callback, args = scheduled.pop(0)
            callback(*args)
            await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_stream_multiple_emits_with_timer(self, http_stream, patch_loop_call_later):
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:
            for i in range(12):
                http_stream.emit(f"Message {i + 1}")

            await asyncio.sleep(0)
            # First flush drains the entire queue, no second flush needed
            assert http_stream._client.send_call_count == 1
            assert len(scheduled) == 0

    @pytest.mark.asyncio
    async def test_stream_error_handled_gracefully(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        call_count = 0
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:

            async def mock_send_with_timeout(conversation_id, activity):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise TimeoutError("Operation timed out")
                return SentActivity(id=f"success-after-timeout-{call_count}", activity_params=activity)

            mock_api_client.conversations.create_activity = mock_send_with_timeout
            stream = HttpStream(mock_api_client, conversation_reference)

            stream.emit("Test message with timeout")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)
            assert call_count == 2

            result = await stream.close()
            assert result is not None

    @pytest.mark.asyncio
    async def test_stream_all_timeouts_fail_handled_gracefully(self, mock_api_client, conversation_reference):
        call_count = 0
        error = TimeoutError("All operations timed out")

        async def mock_send_all_timeout(conversation_id, activity):
            nonlocal call_count
            call_count += 1
            raise error

        mock_api_client.conversations.create_activity = mock_send_all_timeout
        stream = HttpStream(mock_api_client, conversation_reference)
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock) as sleep:
            stream.emit("Test message with all timeouts")
            await stream._pending
            assert call_count == 8
            with pytest.raises(TimeoutError) as caught:
                await asyncio.wait_for(stream.close(), timeout=1)
            assert caught.value is error
            assert call_count == 16
            assert sleep.await_count == 14
            assert await stream.close() is None
            assert call_count == 16

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rejection_type", [TerminalStreamError, StreamNotAllowedError, PlanConflictStreamError, RuntimeError]
    )
    @pytest.mark.parametrize("first_operation", ["emit", "update"])
    @pytest.mark.parametrize("restart", ["emit", "update"])
    @pytest.mark.parametrize("queue_after_rejection", [False, True])
    async def test_rejected_start_raises_once_and_restarts_cleanly(
        self, http_stream, rejection_type, first_operation, restart, queue_after_rejection, monkeypatch
    ):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        error = (
            PlanConflictStreamError(
                "Plan conflict", request=Request("POST", "https://example.com"), response=Response(409)
            )
            if rejection_type is PlanConflictStreamError
            else rejection_type("Rejected startup")
        )
        create = AsyncMock(side_effect=error)
        http_stream._client.conversations.create_activity = create
        on_close = MagicMock()
        http_stream.on_close(on_close)
        if first_operation == "update":
            http_stream.update("Rejected status")
        http_stream.emit(
            MessageActivityInput(text="Rejected answer")
            .add_card(AdaptiveCard(body=[TextBlock(text="Rejected card")]))
            .with_channel_data(ChannelData.model_validate({"tenant": {"id": "rejected-tenant"}}))
        )
        await http_stream._pending
        if queue_after_rejection:
            http_stream.emit("Queued after rejection")
            await http_stream._pending

        with pytest.raises(rejection_type) as caught:
            await asyncio.wait_for(http_stream.close(), timeout=1)
        assert caught.value is error
        assert not http_stream.closed
        assert await http_stream.close() is None
        attempts = 1 if rejection_type is not RuntimeError else 8 * (3 if queue_after_rejection else 2)
        assert create.await_count == attempts
        on_close.assert_not_called()

        create.side_effect = lambda conversation_id, activity: SentActivity(id="fresh-stream", activity_params=activity)
        if restart == "update":
            http_stream.update("Fresh status")
            await http_stream._pending
            assert await http_stream.close() is None
            on_close.assert_not_called()
        http_stream.emit("Fresh answer")
        result = await asyncio.wait_for(http_stream.close(), timeout=1)

        assert result is not None
        assert result.id == "fresh-stream"
        assert result.activity_params.text == "Fresh answer"
        assert not result.activity_params.attachments
        assert await http_stream.close() is result
        fresh = [call.args[1] for call in create.await_args_list[attempts:]]
        assert fresh[0].id is None
        assert fresh[0].text == ("Fresh status" if restart == "update" else "Fresh answer")
        assert fresh[0].entities[0].stream_sequence == 1
        assert all(activity.channel_data.tenant is None for activity in fresh)
        on_close.assert_called_once_with(result)

    @pytest.mark.asyncio
    async def test_rejected_start_wakes_two_waiting_closes_after_retirement(self, http_stream):
        started = asyncio.Event()
        release = asyncio.Event()
        error = TerminalStreamError("Rejected startup")

        async def send(conversation_id, activity):
            started.set()
            await release.wait()
            raise error

        create = AsyncMock(side_effect=send)
        http_stream._client.conversations.create_activity = create
        on_close = MagicMock()
        http_stream.on_close(on_close)
        http_stream.emit("Rejected answer")
        await asyncio.wait_for(started.wait(), timeout=1)
        http_stream.emit("Queued while sending")
        closes = [asyncio.create_task(http_stream.close()), asyncio.create_task(http_stream.close())]
        try:
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*closes, return_exceptions=True), timeout=1)
        finally:
            release.set()
            for task in closes:
                task.cancel()
            await asyncio.gather(*closes, return_exceptions=True)

        assert sum(result is error for result in results) == 1
        assert sum(result is None for result in results) == 1
        assert await http_stream.close() is None
        create.assert_awaited_once()
        on_close.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [401, 404, 429, 500, "socket"])
    @pytest.mark.parametrize("operation", ["emit", "update"])
    async def test_unclassified_start_failure_keeps_accumulated_text_recovery(
        self, http_stream, failure, caplog, operation
    ):
        error = OSError("Socket failed") if failure == "socket" else _http_error(failure)
        attempts = 0

        async def send(conversation_id, activity):
            nonlocal attempts
            attempts += 1
            if attempts <= 8:
                raise error
            return SentActivity(id="recovered-stream", activity_params=activity)

        create = AsyncMock(side_effect=send)
        http_stream._client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock) as sleep:
            http_stream.emit("First")
            await http_stream._pending
            assert attempts == 8
            assert sleep.await_count == 7
            assert "Final attempt failed." in caplog.text
            getattr(http_stream, operation)(" second")
            result = await asyncio.wait_for(http_stream.close(), timeout=1)

        assert result is not None
        expected = "First second" if operation == "emit" else "First"
        assert result.activity_params.text == expected
        assert result.id == "recovered-stream"
        assert attempts == 10
        assert create.await_args_list[8].args[1].text == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("start", ["emit", "update"])
    async def test_close_reports_latest_start_error_after_one_final_normal_retry_budget(self, http_stream, start):
        initial = OSError("Initial outage")
        latest = OSError("Still unavailable")

        async def send(conversation_id, activity):
            if create.await_count > 16:
                return SentActivity(id="late-recovery", activity_params=activity)
            raise initial if create.await_count <= 8 else latest

        create = AsyncMock(side_effect=send)
        http_stream._client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock) as sleep:
            getattr(http_stream, start)("Pending response")
            await http_stream._pending
            assert create.await_count == 8
            with pytest.raises(OSError) as caught:
                await asyncio.wait_for(http_stream.close(), timeout=1)
            assert caught.value is latest
            assert create.await_count == 16
            assert sleep.await_count == 14
            assert [call.args[0] for call in sleep.await_args_list] == [0.5, 1, 2, 4, 4, 4, 4] * 2
            assert await http_stream.close() is None
            assert create.await_count == 16

    @pytest.mark.asyncio
    async def test_overlapping_closes_use_one_start_recovery_attempt_per_cycle(
        self, http_stream, mock_api_client, cleanup_stream_tasks
    ):
        create = AsyncMock()
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            for cycle in range(2):
                failed = asyncio.Event()
                initial = OSError(f"Initial outage {cycle}")
                latest = OSError(f"Recovery failed {cycle}")
                before = create.await_count

                async def send(conversation_id, activity, initial=initial, latest=latest, before=before, failed=failed):
                    if create.await_count - before == 8:
                        failed.set()
                    raise initial if create.await_count - before <= 8 else latest

                create.side_effect = send
                http_stream.emit(f"Response {cycle}")
                await asyncio.wait_for(failed.wait(), timeout=1)
                results = await asyncio.wait_for(
                    asyncio.gather(http_stream.close(), http_stream.close(), return_exceptions=True), timeout=1
                )
                assert create.await_count == before + 16, "Overlapping closes must share one final recovery budget"
                assert sum(result is latest for result in results) == 1
                assert sum(result is None for result in results) == 1
                assert await http_stream.close() is None

    @pytest.mark.asyncio
    async def test_cancelled_close_does_not_grant_another_start_recovery_budget(
        self, http_stream, mock_api_client, cleanup_stream_tasks
    ):
        initial_done = asyncio.Event()
        started = asyncio.Event()
        release = asyncio.Event()
        cancelled = asyncio.Event()
        initial = OSError("Startup unavailable")
        latest = OSError("Recovery unavailable")
        pause = asyncio.sleep

        async def delay(seconds):
            await pause(0)

        async def send(conversation_id, activity):
            if create.await_count <= 8:
                if create.await_count == 8:
                    initial_done.set()
                raise initial
            if create.await_count == 9:
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            raise latest

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new=delay):
            http_stream.emit("Answer")
            await asyncio.wait_for(initial_done.wait(), timeout=1)
            first = asyncio.create_task(http_stream.close())
            await asyncio.wait_for(started.wait(), timeout=1)
            second = asyncio.create_task(http_stream.close())
            await pause(0)
            try:
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                assert not cancelled.is_set(), "A cancelled closer must not cancel in-flight HTTP work"
                release.set()
                with pytest.raises(OSError) as caught:
                    await asyncio.wait_for(second, timeout=1)
                assert caught.value is latest
                assert create.await_count == 16, "Cancelled close must not grant another recovery budget"
                assert await http_stream.close() is None
            finally:
                release.set()

    @pytest.mark.asyncio
    async def test_close_deadline_without_a_recorded_failure_keeps_the_response(
        self, http_stream, mock_api_client, cleanup_stream_tasks
    ):
        started = asyncio.Event()
        release = asyncio.Event()
        requests = []
        http_stream._total_wait_timeout = 0.02

        async def send(conversation_id, activity):
            requests.append(activity.model_dump())
            if len(requests) == 1:
                started.set()
                await release.wait()
            return SentActivity(id=activity.id or "stream-id", activity_params=activity)

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        http_stream.emit("Old")
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert await asyncio.wait_for(http_stream.close(), timeout=0.5) is None
            assert not release.is_set(), "Close must return at its deadline while the start is still pending"
            release.set()
            await asyncio.sleep(0.05)
            assert len(requests) == 1
            assert not any(item["type"] == "message" for item in requests), "Expired close must not finalize"
            assert not http_stream.closed
            http_stream.emit(" New")
            result = await asyncio.wait_for(http_stream.close(), timeout=0.5)
            assert result is not None
            assert result.activity_params.text == "Old New", "Deadline must preserve the buffered response"
        finally:
            release.set()

    @pytest.mark.asyncio
    async def test_close_stops_before_a_late_start_failure_can_trigger_recovery(
        self, http_stream, mock_api_client, cleanup_stream_tasks
    ):
        started = asyncio.Event()
        release = asyncio.Event()
        exhausted = asyncio.Event()
        pause = asyncio.sleep
        initial = OSError("Startup failed after deadline")
        http_stream._total_wait_timeout = 0.02

        async def send(conversation_id, activity):
            if create.await_count == 1:
                started.set()
                await release.wait()
            if create.await_count == 8:
                exhausted.set()
            raise initial

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.emit("Answer")
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                assert await asyncio.wait_for(http_stream.close(), timeout=0.5) is None
                release.set()
                await asyncio.wait_for(exhausted.wait(), timeout=1)
                await pause(0.05)
                assert create.await_count == 8, "Expired closers must not start another recovery budget"
                create.side_effect = lambda conversation_id, activity: SentActivity(
                    id="recovered", activity_params=activity
                )
                http_stream.emit(" Next")
                result = await asyncio.wait_for(http_stream.close(), timeout=0.5)
                assert result is not None and result.activity_params.text == "Answer Next"
            finally:
                release.set()

    @pytest.mark.asyncio
    async def test_close_stale_response_does_not_change_a_reset_cycle(
        self, http_stream, mock_api_client, cleanup_stream_tasks
    ):
        initial = asyncio.Event()
        final_started = asyncio.Event()
        release_final = asyncio.Event()
        old_chunk_started = asyncio.Event()
        release_chunk = asyncio.Event()
        release_new = asyncio.Event()
        old_tasks = []

        async def send(conversation_id, activity):
            if create.await_count == 1:
                initial.set()
                return SentActivity(id="old-id", activity_params=activity)
            if isinstance(activity, MessageActivityInput) and activity.id == "old-id":
                final_started.set()
                await release_final.wait()
            elif activity.id == "old-id":
                task = asyncio.current_task()
                assert task is not None
                if not old_tasks:
                    old_tasks.append(task)
                old_chunk_started.set()
                await release_chunk.wait()
            else:
                await release_new.wait()
            return SentActivity(id=activity.id or "new-id", activity_params=activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        http_stream._total_wait_timeout = 0.8
        http_stream.emit("Old")
        try:
            await asyncio.wait_for(initial.wait(), timeout=1)
            closing = asyncio.create_task(http_stream.close())
            await asyncio.wait_for(final_started.wait(), timeout=1)
            http_stream.emit(" tail")
            await asyncio.wait_for(old_chunk_started.wait(), timeout=1)
            release_final.set()
            old_result = await asyncio.wait_for(closing, timeout=1)
            assert old_result is not None and old_result.id == "old-id"
            http_stream.emit("New")
            release_chunk.set()
            await asyncio.wait_for(old_tasks[0], timeout=1)
            assert http_stream.sequence == 1, "A stale chunk must not advance the new cycle's sequence"
            release_new.set()
            result = await asyncio.wait_for(http_stream.close(), timeout=1)
            assert result is not None and result.id == "new-id" and result.activity_params.text == "New"
        finally:
            release_final.set()
            release_chunk.set()
            release_new.set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 409])
    async def test_stale_plan_final_error_does_not_reset_a_newer_cycle(
        self, http_stream, mock_api_client, cleanup_stream_tasks, status
    ):
        initial = asyncio.Event()
        final_started = asyncio.Event()
        release_error = asyncio.Event()
        new_started = asyncio.Event()
        details = {"code": "PlanConflict"} if status == 409 else {"message": "exceeded streaming time"}
        error = HTTPStatusError(
            "Rejected",
            request=Request("POST", "https://sample.invalid"),
            response=Response(status, json={"error": details}),
        )

        async def send(conversation_id, activity):
            if create.await_count == 1:
                initial.set()
                return SentActivity(id="old-id", activity_params=activity)
            if isinstance(activity, MessageActivityInput) and activity.id == "old-id":
                final_started.set()
                await release_error.wait()
                raise error
            elif activity.id is None:
                new_started.set()
            return SentActivity(id=activity.id or "new-id", activity_params=activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        mock_api_client.conversations.update_activity = AsyncMock(
            side_effect=AssertionError("A stale final must not invoke timeout recovery for the new cycle")
        )
        http_stream.emit(MessageActivityInput(text="Old", entities=[PlanInfoEntity(plan_type="complete")]))
        try:
            await asyncio.wait_for(initial.wait(), timeout=1)
            closing = asyncio.create_task(http_stream.close())
            await asyncio.wait_for(final_started.wait(), timeout=1)
            # Advance the cycle directly now that concurrent closes share the same final.
            http_stream._reset_stream_for_next_stream()
            http_stream.emit("New")
            await asyncio.wait_for(new_started.wait(), timeout=1)
            release_error.set()
            expected = PlanConflictStreamError if status == 409 else StreamTimedOutError
            with pytest.raises(expected) as caught:
                await asyncio.wait_for(closing, timeout=1)
            assert caught.value.__cause__ is error
            assert not http_stream.timed_out
            result = await asyncio.wait_for(http_stream.close(), timeout=1)
            assert result is not None and result.id == "new-id" and result.activity_params.text == "New"
            mock_api_client.conversations.update_activity.assert_not_called()
        finally:
            release_error.set()

    @pytest.mark.asyncio
    async def test_start_attempt_in_flight_at_the_close_deadline_is_not_retried_after_it_fails(
        self, http_stream, mock_api_client, cleanup_stream_tasks, caplog
    ):
        outage = OSError("Unavailable")
        failed = asyncio.Event()
        started = asyncio.Event()
        release = asyncio.Event()
        pause = asyncio.sleep
        http_stream._total_wait_timeout = 0.05

        async def send(conversation_id, activity):
            if create.await_count == 8:
                failed.set()
            if create.await_count == 9:
                started.set()
                await release.wait()
            raise outage

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock) as backoff:
            http_stream.emit("Answer")
            await asyncio.wait_for(failed.wait(), timeout=1)
            closing = asyncio.create_task(http_stream.close())
            await asyncio.wait_for(started.wait(), timeout=1)
            with pytest.raises(OSError) as caught:
                await asyncio.wait_for(closing, timeout=1)
            assert caught.value is outage
            assert create.await_count == 9
            sleeps = backoff.await_count

            with caplog.at_level(logging.ERROR):
                release.set()
                await pause(0.05)
            assert backoff.await_count == sleeps, "A retired cycle's failed attempt must not wait out its backoff"
        assert create.await_count == 9, "A retired cycle's failed attempt must not start more requests"
        retired = "Stream flush failed after its cycle retired"
        stale = [record for record in caplog.records if record.getMessage() == retired]
        assert stale and stale[-1].exc_info is not None and stale[-1].exc_info[1] is outage

    @pytest.mark.asyncio
    async def test_close_uses_one_deadline_across_both_start_attempts(
        self, http_stream, mock_api_client, cleanup_stream_tasks
    ):
        initial = OSError("Slow startup failed")
        started = asyncio.Event()
        release = asyncio.Event()
        pause = asyncio.sleep
        http_stream._total_wait_timeout = 0.4

        async def delay(seconds):
            await pause(0)

        async def send(conversation_id, activity):
            if create.await_count == 1:
                await pause(0.3)
            if create.await_count <= 8:
                raise initial
            if create.await_count == 9:
                started.set()
                await release.wait()
                return SentActivity(id="late", activity_params=activity)
            return SentActivity(id=activity.id or "new-id", activity_params=activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new=delay):
            http_stream.emit("Answer")
            try:
                # A close deadline restarted for the recovery attempt would need about 0.7 s.
                with pytest.raises(OSError) as caught:
                    await asyncio.wait_for(http_stream.close(), timeout=0.6)
                assert caught.value is initial
                assert started.is_set() and create.await_count == 9
                http_stream.emit("New")
                current = await asyncio.wait_for(http_stream.close(), timeout=1)
                assert current is not None and current.activity_params.text == "New"
                release.set()
                await pause(0.05)
                assert await http_stream.close() is current, "A stale start must not replace the new result"
                assert not any(
                    isinstance(call.args[1], MessageActivityInput) and call.args[1].id == "late"
                    for call in create.await_args_list
                )
            finally:
                release.set()

    @pytest.mark.asyncio
    async def test_cleared_failed_start_content_reports_the_recorded_failure_without_another_request(
        self, http_stream, mock_api_client, cleanup_stream_tasks
    ):
        failed = asyncio.Event()
        initial = OSError("Startup failed")

        async def send(conversation_id, activity):
            if create.await_count == 8:
                failed.set()
            raise initial

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.emit("Discarded response")
            await asyncio.wait_for(failed.wait(), timeout=1)
            http_stream.clear_text()
            with pytest.raises(OSError) as caught:
                await asyncio.wait_for(http_stream.close(), timeout=1)
        assert caught.value is initial
        assert create.await_count == 8
        mock_api_client.conversations.update_activity.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_replays_the_latest_pending_update(self, http_stream, mock_api_client, cleanup_stream_tasks):
        requests = []
        failed = asyncio.Event()

        async def send(conversation_id, activity):
            requests.append(activity.model_dump(by_alias=True, exclude_none=True))
            if len(requests) <= 8:
                if len(requests) == 8:
                    failed.set()
                raise OSError("Startup failed")
            return SentActivity(id="answer-id", activity_params=activity)

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.update("Earlier status", "markdown")
            http_stream.update("Latest status", "extendedmarkdown")
            http_stream.emit("Answer")
            await asyncio.wait_for(failed.wait(), timeout=1)
            result = await asyncio.wait_for(http_stream.close(), timeout=1)
        assert requests[8]["text"] == "Latest status", "Recovery must replay the latest drained status"
        assert requests[8]["textFormat"] == "extendedmarkdown"
        assert requests[9]["text"] == "Answer"
        assert result is not None and result.activity_params.text == "Answer"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [{"error": None}, {"error": {"message": 123}}],
    )
    async def test_close_classifies_malformed_403_bodies_without_retry(
        self, http_stream, mock_api_client, cleanup_stream_tasks, body
    ):
        response = Response(403, content=json.dumps(body).encode())
        error = HTTPStatusError("Forbidden", request=Request("POST", "https://sample.invalid"), response=response)
        create = AsyncMock(side_effect=error)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.emit("Answer")
            with pytest.raises(TerminalStreamError) as caught:
                await asyncio.wait_for(http_stream.close(), timeout=1)
        assert caught.value.__cause__ is error
        assert create.await_count == 1, "A malformed 403 body must not turn a rejection into a retryable parser error"
        assert await http_stream.close() is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("start", ["emit", "update", "mixed"])
    async def test_close_recovers_drained_start_payload_and_preserves_final_content(self, http_stream, start):
        payloads = []
        chunks = MagicMock()
        closed = MagicMock()
        http_stream.on_chunk(chunks)
        http_stream.on_close(closed)

        async def send(conversation_id, activity):
            payloads.append(activity.model_dump(by_alias=True, exclude_none=True))
            if len(payloads) == 1 and start == "mixed":
                http_stream.emit(
                    MessageActivityInput(text=" continued", text_format="extendedmarkdown")
                    .add_card(AdaptiveCard(body=[TextBlock(text="Final card")]))
                    .with_channel_data(ChannelData.model_validate({"tenant": {"id": "retained-tenant"}}))
                )
            if len(payloads) <= 8:
                raise OSError("Unavailable")
            return SentActivity(id="recovered", activity_params=activity)

        http_stream._client.conversations.create_activity = AsyncMock(side_effect=send)
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            if start == "emit":
                http_stream.emit("Answer")
            else:
                http_stream.update("Thinking", "markdown")
                if start == "mixed":
                    http_stream.emit("Answer")
            await http_stream._pending
            result = await asyncio.wait_for(http_stream.close(), timeout=1)

        assert payloads[8]["text"] == ("Answer" if start == "emit" else "Thinking")
        assert len([entity for entity in payloads[8]["entities"] if entity["type"] == "streaminfo"]) == 1
        if start == "update":
            assert result is None
            assert len(payloads) == 9
            assert payloads[8]["textFormat"] == "markdown"
            assert payloads[8]["channelData"]["streamType"] == "informative"
            closed.assert_not_called()
        else:
            assert result is not None
            assert result.id == "recovered"
            assert result.activity_params.text == ("Answer continued" if start == "mixed" else "Answer")
            assert len(payloads) == (11 if start == "mixed" else 10)
            if start == "mixed":
                assert result.activity_params.attachments
                assert result.activity_params.text_format == "extendedmarkdown"
                assert result.activity_params.channel_data.tenant.id == "retained-tenant"
            closed.assert_called_once_with(result)
        assert chunks.call_count == (2 if start == "mixed" else 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deadline_expires", [False, True])
    async def test_close_observes_active_recovery_before_the_recorded_error(
        self, http_stream, mock_api_client, cleanup_stream_tasks, deadline_expires, caplog
    ):
        failed = asyncio.Event()
        started = asyncio.Event()
        release = asyncio.Event()
        requests = []
        recovery = []
        initial = OSError("Unavailable")

        async def send(conversation_id, activity):
            requests.append(activity.model_dump())
            if len(requests) <= 8:
                if len(requests) == 8:
                    failed.set()
                raise initial
            if len(requests) == 9:
                task = asyncio.current_task()
                assert task is not None
                recovery.append(task)
                started.set()
                await release.wait()
            return SentActivity(id="recovered", activity_params=activity)

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.emit("Before outage")
            await asyncio.wait_for(failed.wait(), timeout=1)
            http_stream.emit(" recovered")
            await asyncio.wait_for(started.wait(), timeout=1)
            if deadline_expires:
                http_stream._total_wait_timeout = 0.01
            closing = asyncio.create_task(http_stream.close())
            try:
                if deadline_expires:
                    with pytest.raises(OSError) as caught:
                        await asyncio.wait_for(closing, timeout=1)
                    assert caught.value is initial
                    assert sum("Timeout while waiting" in record.message for record in caplog.records) == 1
                    http_stream.emit("Fresh")
                    result = await asyncio.wait_for(http_stream.close(), timeout=1)
                    release.set()
                    await asyncio.wait_for(recovery[0], timeout=1)
                    assert await http_stream.close() is result
                else:
                    done, _ = await asyncio.wait({closing}, timeout=0.01)
                    assert not done, "Close must wait for active recovery, not raise the earlier failure"
                    assert len(requests) == 9
                    release.set()
                    result = await asyncio.wait_for(closing, timeout=1)
            finally:
                release.set()
        assert result is not None
        assert result.activity_params.text == ("Fresh" if deadline_expires else "Before outage recovered")
        assert len(requests) == (11 if deadline_expires else 10)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("closers", [1, 2])
    async def test_close_finalizes_a_recovered_start_when_a_later_chunk_fails(
        self, http_stream, mock_api_client, cleanup_stream_tasks, closers
    ):
        failed = asyncio.Event()
        initial = OSError("Startup unavailable")
        latest = OSError("Content send failed")

        async def send(conversation_id, activity):
            if create.await_count <= 8:
                if create.await_count == 8:
                    failed.set()
                raise initial
            if create.await_count == 9 or isinstance(activity, MessageActivityInput):
                return SentActivity(id="recovered", activity_params=activity)
            raise latest

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.update("Thinking")
            http_stream.emit("Answer")
            await asyncio.wait_for(failed.wait(), timeout=1)
            results = await asyncio.wait_for(
                asyncio.gather(*(http_stream.close() for _ in range(closers)), return_exceptions=True), timeout=1
            )

        assert not any(isinstance(result, BaseException) for result in results)
        finals = [call.args[1] for call in create.await_args_list if isinstance(call.args[1], MessageActivityInput)]
        assert len(finals) == 1
        assert finals[0].id == "recovered" and finals[0].text == "Answer"
        assert results[0] is not None and results[0].activity_params.text == "Answer"
        assert all(result is results[0] for result in results)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("recover", ["emit", "close"])
    async def test_recognized_timeout_during_start_recovery_clears_the_previous_error(self, http_stream, recover):
        timeout = HTTPStatusError(
            "Timed out",
            request=Request("POST", "https://example.com"),
            response=Response(403, json={"error": {"message": "exceeded streaming time"}}),
        )
        create = AsyncMock(side_effect=[OSError("Outage")] * 8 + [timeout])
        http_stream._client.conversations.create_activity = create
        http_stream._total_wait_timeout = 0.05
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.emit("Answer")
            await http_stream._pending
            if recover == "emit":
                http_stream.emit(" continued")
                await http_stream._pending
            assert await asyncio.wait_for(http_stream.close(), timeout=1) is None
        assert http_stream.timed_out
        assert create.await_count == 9

    async def test_overlapping_closes_share_one_final_message(self, http_stream, mock_api_client):
        http_stream.emit("Answer")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity

        async def send(conversation_id, activity):
            await asyncio.sleep(0)
            return await original(conversation_id, activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        first, second = await asyncio.gather(http_stream.close(), http_stream.close())
        assert create.await_count == 1
        assert first is second and first.id == "activity-1"

    async def test_cancelling_a_waiter_keeps_the_final_send_alive(self, http_stream, mock_api_client):
        http_stream.emit("Answer")
        await http_stream._pending
        sending = asyncio.Event()
        release = asyncio.Event()

        async def send(conversation_id, activity):
            sending.set()
            await release.wait()
            return SentActivity(id="stream", activity_params=activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        waiter = asyncio.create_task(http_stream.close())
        await asyncio.wait_for(sending.wait(), timeout=1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        result = await asyncio.wait_for(http_stream.close(), timeout=1)
        assert result is not None
        assert result.id == "activity-1"
        assert create.await_count == 1

    async def test_failed_chunk_flushes_queued_text(self, http_stream, mock_api_client, caplog):
        http_stream.emit("First")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity

        async def send(conversation_id, activity):
            if activity.text == "First second":
                if create.await_count == 1:
                    http_stream.emit(" queued")
                raise ConnectionError("chunk failed")
            return await original(conversation_id, activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.emit(" second")
            result = await asyncio.wait_for(http_stream.close(), timeout=2)
        assert result.activity_params.text == "First second queued"
        assert "Stream chunk failed" in caplog.text
        assert create.await_count == 10

    @pytest.mark.parametrize("throttled", [True, False])
    async def test_completed_message_only_succeeds_on_final_retry(self, conversation_reference, throttled):
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return Response(201, json={"id": "stream-1"})
            if len(requests) == 2 and throttled:
                return Response(429, headers={"Retry-After": "10"})
            return Response(
                403,
                json={"error": {"message": "Content stream is not allowed on an already completed streamed message"}},
            )

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:

            async def check_status(response):
                response.raise_for_status()

            http.event_hooks["response"].append(check_status)
            stream = HttpStream(
                ApiClient(conversation_reference.service_url, Client(_http=http)), conversation_reference
            )
            stream.emit("Answer")
            await stream._pending
            with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock) as delay:
                if throttled:
                    result = await stream.close()
                    assert result.id == "stream-1"
                    assert result.activity_params.text == "Answer"
                    delay.assert_awaited_once_with(10)
                    assert len(requests) == 3
                    assert requests[1] == requests[2]
                    assert requests[1]["id"] == "stream-1"
                else:
                    with pytest.raises(TerminalStreamError):
                        await stream.close()
                    delay.assert_not_awaited()
                    assert len(requests) == 2

    @pytest.mark.parametrize("change", [None, "payload", "cycle"])
    async def test_completed_final_retry_survives_close_after_retry_after(self, http_stream, mock_api_client, change):
        http_stream.emit("Answer")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity
        throttle = _http_error(429)
        throttle.response.headers["Retry-After"] = "60"
        completed = HTTPStatusError(
            "Forbidden",
            request=Request("POST", "https://example.com"),
            response=Response(
                403,
                json={"error": {"message": "Content stream is not allowed on an already completed streamed message"}},
            ),
        )
        finals = []
        stream_info_counts = []

        async def send(conversation_id, activity):
            if getattr(activity.channel_data, "stream_type", None) == "final":
                finals.append(activity.text)
                stream_info_counts.append(sum(e.type == "streaminfo" for e in activity.entities or []))
                if len(finals) == 1:
                    raise throttle
                raise completed
            return await original(conversation_id, activity)

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        with pytest.raises(HTTPStatusError) as caught:
            await http_stream.close()
        assert caught.value is throttle
        assert http_stream._final_send is None

        if change == "payload":
            http_stream._throttle = None
            http_stream.emit(" more")
            await http_stream._pending
        elif change == "cycle":
            http_stream._reset_stream_for_next_stream()
            http_stream.emit("Answer")
            await http_stream._pending
        else:
            # The later close is allowed to send once Retry-After is no longer blocking.
            http_stream._throttle = None

        if change is None:
            result = await http_stream.close()
            assert result is not None
            assert result.activity_params.text == "Answer"
            assert finals == ["Answer", "Answer"]
            assert stream_info_counts == [1, 1]
        else:
            with pytest.raises(TerminalStreamError):
                await http_stream.close()
            assert finals[-1] == ("Answer more" if change == "payload" else "Answer")

    @pytest.mark.parametrize("change", ["text_format", "attachment_layout", "reply_to_id", "card"])
    async def test_changed_final_payload_does_not_reuse_retry_history(self, http_stream, mock_api_client, change):
        card = AdaptiveCard(body=[TextBlock(text="Original card")])
        http_stream.emit(MessageActivityInput(text="Answer").add_card(card))
        await http_stream._pending
        original = mock_api_client.conversations.create_activity
        throttle = _http_error(429)
        throttle.response.headers["Retry-After"] = "60"
        completed = HTTPStatusError(
            "Forbidden",
            request=Request("POST", "https://example.com"),
            response=Response(
                403,
                json={"error": {"message": "Content stream is not allowed on an already completed streamed message"}},
            ),
        )
        finals = 0

        async def send(conversation_id, activity):
            nonlocal finals
            if getattr(activity.channel_data, "stream_type", None) == "final":
                finals += 1
                if finals == 1:
                    raise throttle
                raise completed
            return await original(conversation_id, activity)

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        with pytest.raises(HTTPStatusError) as caught:
            await http_stream.close()
        assert caught.value is throttle
        http_stream._throttle = None

        final_activity = http_stream._final_activity
        assert final_activity is not None
        if change == "text_format":
            final_activity.text_format = "plain"
        elif change == "attachment_layout":
            final_activity.attachment_layout = "carousel"
        elif change == "reply_to_id":
            final_activity.reply_to_id = "other-activity"
        else:
            card.body[0].text = "Mutated card"

        with pytest.raises(TerminalStreamError):
            await http_stream.close()
        assert finals == 2

    async def test_final_retry_keeps_card_sent_before_backoff(self, http_stream, mock_api_client):
        card = AdaptiveCard(body=[TextBlock(text="Original card")])
        http_stream.emit(MessageActivityInput(text="Answer").add_card(card))
        await http_stream._pending
        throttle = _http_error(429)
        throttle.response.headers["Retry-After"] = "1"
        completed = HTTPStatusError(
            "Forbidden",
            request=Request("POST", "https://example.com"),
            response=Response(
                403,
                json={"error": {"message": "Content stream is not allowed on an already completed streamed message"}},
            ),
        )
        attempts = []

        async def send(conversation_id, activity):
            attempts.append(activity.model_dump(mode="json"))
            if len(attempts) == 1:
                raise throttle
            raise completed

        async def edit_card(delay):
            card.body[0].text = "Changed during backoff"

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", side_effect=edit_card):
            result = await http_stream.close()

        assert card.body[0].text == "Changed during backoff"
        assert len(attempts) == 2
        assert attempts[0] == attempts[1]
        assert result is not None
        assert result.activity_params.model_dump(mode="json") == attempts[0]

    async def test_initial_completed_final_still_raises(self, http_stream, mock_api_client):
        http_stream.emit("Answer")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity
        completed = HTTPStatusError(
            "Forbidden",
            request=Request("POST", "https://example.com"),
            response=Response(
                403,
                json={"error": {"message": "Content stream is not allowed on an already completed streamed message"}},
            ),
        )

        async def send(conversation_id, activity):
            if getattr(activity.channel_data, "stream_type", None) == "final":
                raise completed
            return await original(conversation_id, activity)

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        with pytest.raises(TerminalStreamError):
            await http_stream.close()
        with pytest.raises(TerminalStreamError):
            await http_stream.close()

    @pytest.mark.parametrize("final", [False, True])
    async def test_retry_after_exceeding_stream_budget(self, http_stream, mock_api_client, final):
        http_stream.emit("Answer")
        await http_stream._pending
        error = _http_error(429)
        error.response.headers["Retry-After"] = "60"
        create = AsyncMock(side_effect=error)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock) as delay:
            with pytest.raises(HTTPStatusError) as caught:
                if final:
                    await http_stream.close()
                else:
                    http_stream.emit(" more")
                    await http_stream._pending
            assert caught.value is error
            delay.assert_not_awaited()
            create.assert_awaited_once()

    @pytest.mark.parametrize("queued", [False, True])
    async def test_throttled_chunk_blocks_followup_until_retry_after(self, http_stream, mock_api_client, queued):
        http_stream.emit("First")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity
        error = _http_error(429)
        error.response.headers["Retry-After"] = "60"

        async def send(conversation_id, activity):
            if create.await_count == 1:
                if queued:
                    http_stream.emit(" queued")
                raise error
            return await original(conversation_id, activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        http_stream.emit(" second")
        with pytest.raises(HTTPStatusError):
            await http_stream._pending
        try:
            depths = []
            for _ in range(3):
                with pytest.raises(HTTPStatusError) as caught:
                    await asyncio.wait_for(http_stream.close(), timeout=2)
                assert caught.value is error
                depths.append(len(traceback.extract_tb(error.__traceback__)))
            assert len(set(depths)) == 1, depths
            create.assert_awaited_once()
            if queued:
                assert http_stream._timeout.when() > asyncio.get_running_loop().time() + 55
        finally:
            if http_stream._timeout:
                http_stream._timeout.cancel()

    @pytest.mark.parametrize("queued", [False, True])
    async def test_throttle_wait_can_fit_later_close(self, http_stream, mock_api_client, queued):
        http_stream.emit("First")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity
        error = _http_error(429)
        error.response.headers["Retry-After"] = "1"
        calls = []

        async def send(conversation_id, activity):
            calls.append(asyncio.get_running_loop().time())
            if len(calls) == 1:
                if queued:
                    http_stream.emit(" queued")
                raise error
            return await original(conversation_id, activity)

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        with patch("microsoft_teams.apps.http_stream._STREAM_TIMEOUT", 0.1):
            http_stream.emit(" second")
            with pytest.raises(HTTPStatusError):
                await http_stream._pending
        result = await asyncio.wait_for(http_stream.close(), timeout=3)
        assert result.activity_params.text == ("First second queued" if queued else "First second")
        assert calls[1] - calls[0] >= 1

    async def test_cleared_retry_timer_allows_later_card(self, http_stream, mock_api_client):
        http_stream.emit("Initial")
        await http_stream._pending
        loop = asyncio.get_running_loop()
        http_stream._throttle = (loop.time() + 1, _http_error(429))
        http_stream.emit("Discard me")
        http_stream.clear_text()

        # Run the deferred flush after its queue has been cleared.
        http_stream._timeout.cancel()
        http_stream._throttle = None
        await http_stream._schedule_flush()

        http_stream.emit(MessageActivityInput().add_card(AdaptiveCard(body=[TextBlock(text="Final")])))
        assert http_stream._pending is not None
        await http_stream._pending
        await asyncio.wait_for(http_stream.close(), timeout=2)
        assert mock_api_client.sent_activities[-1].attachments

    async def test_emit_after_throttled_chunk_resumes_without_close(self, http_stream, mock_api_client):
        http_stream.emit("First")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity
        error = _http_error(429)
        error.response.headers["Retry-After"] = "1"
        resumed = asyncio.Event()
        calls = []

        async def send(conversation_id, activity):
            calls.append(asyncio.get_running_loop().time())
            if len(calls) == 1:
                raise error
            result = await original(conversation_id, activity)
            resumed.set()
            return result

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        with patch("microsoft_teams.apps.http_stream._STREAM_TIMEOUT", 0.1):
            http_stream.emit(" second")
            with pytest.raises(HTTPStatusError):
                await http_stream._pending
            http_stream.emit(" third")
            await asyncio.wait_for(resumed.wait(), timeout=3)
        assert calls[1] - calls[0] >= 1
        final = await http_stream.close()
        assert final is not None
        assert final.activity_params.text == "First second third"

    @pytest.mark.parametrize("queued", [False, True])
    async def test_retry_after_on_503_blocks_followup_until_delay(self, http_stream, mock_api_client, queued):
        http_stream.emit("First")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity
        error = _http_error(503)
        error.response.headers["Retry-After"] = "60"

        async def send(conversation_id, activity):
            if create.await_count == 1:
                if queued:
                    http_stream.emit(" queued")
                raise error
            return await original(conversation_id, activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        http_stream.emit(" second")
        with pytest.raises(HTTPStatusError):
            await http_stream._pending
        try:
            assert http_stream._throttle is not None
            assert http_stream._throttle[1] is error
            with pytest.raises(HTTPStatusError) as caught:
                await asyncio.wait_for(http_stream.close(), timeout=2)
            assert caught.value is error
            create.assert_awaited_once()
            if queued:
                assert http_stream._timeout.when() > asyncio.get_running_loop().time() + 55
        finally:
            if http_stream._timeout:
                http_stream._timeout.cancel()

    async def test_plan_conflict_does_not_preserve_retry_after(self, http_stream, mock_api_client):
        http_stream.emit("Answer")
        await http_stream._pending
        original = mock_api_client.conversations.create_activity
        error = HTTPStatusError(
            "Conflict",
            request=Request("POST", "https://example.com"),
            response=Response(409, json={"error": {"code": "PlanConflict"}}, headers={"Retry-After": "60"}),
        )

        async def send(conversation_id, activity):
            if getattr(activity.channel_data, "stream_type", None) == "final":
                raise error
            return await original(conversation_id, activity)

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with pytest.raises(PlanConflictStreamError):
            await http_stream.close()
        assert http_stream._throttle is None
        create.assert_awaited()

    async def test_cancelled_waiter_logs_failed_final(self, http_stream, mock_api_client, caplog):
        http_stream.emit("Answer")
        await http_stream._pending
        sending = asyncio.Event()
        release = asyncio.Event()
        error = _http_error(400)

        async def send(conversation_id, activity):
            sending.set()
            await release.wait()
            raise error

        mock_api_client.conversations.create_activity = AsyncMock(side_effect=send)
        waiter = asyncio.create_task(http_stream.close())
        await asyncio.wait_for(sending.wait(), timeout=1)
        final = http_stream._final_send
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await asyncio.wait_for(asyncio.wait([final]), timeout=1)
        assert any(record.exc_info and record.exc_info[1] is error for record in caplog.records)

    async def test_card_delivery_note_on_start_timeout(self, http_stream, mock_api_client):
        error = ConnectionError("offline")
        create = AsyncMock(side_effect=error)
        mock_api_client.conversations.create_activity = create
        http_stream.update("Working")
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            await http_stream._pending
        release = asyncio.Event()

        async def replay(conversation_id, activity):
            await release.wait()
            return SentActivity(id="stream", activity_params=activity)

        create.side_effect = replay
        http_stream._total_wait_timeout = 0.05
        http_stream.emit(MessageActivityInput().add_card(AdaptiveCard(body=[TextBlock(text="Final")])))
        try:
            with pytest.raises(ConnectionError) as caught:
                await http_stream.close()
            assert caught.value is error
            assert "card was not delivered" in " ".join(caught.value.__notes__)
        finally:
            release.set()
            await asyncio.gather(*http_stream._flush_tasks)

    async def test_bad_request_final_is_not_retried(self, http_stream, mock_api_client):
        http_stream.emit("Answer")
        await http_stream._pending
        error = _http_error(400)
        create = AsyncMock(side_effect=error)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(HTTPStatusError) as caught:
                await http_stream.close()
        assert caught.value is error
        assert create.await_count == 1

    async def test_card_after_failed_start_reports_non_delivery(self, http_stream, mock_api_client):
        mock_api_client.conversations.create_activity = AsyncMock(side_effect=ConnectionError("offline"))
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.emit("Answer")
            await http_stream._pending
            http_stream.clear_text()
            http_stream.emit(MessageActivityInput().add_card(AdaptiveCard(body=[TextBlock(text="Final")])))
            with pytest.raises(ConnectionError) as caught:
                await http_stream.close()
        assert "card was not delivered" in " ".join(caught.value.__notes__)

    @pytest.mark.asyncio
    async def test_400_after_the_stream_starts_is_not_retried(self, http_stream, mock_api_client, cleanup_stream_tasks):
        initial_sent = asyncio.Event()
        chunk_started = asyncio.Event()
        sending = []
        error = _http_error(400)

        async def send(conversation_id, activity):
            if create.await_count == 1:
                initial_sent.set()
                return SentActivity(id="started-id", activity_params=activity)
            assert activity.id == "started-id"
            task = asyncio.current_task()
            assert task is not None
            sending.append(task)
            chunk_started.set()
            raise error

        create = AsyncMock(side_effect=send)
        mock_api_client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
            http_stream.emit("First")
            await asyncio.wait_for(initial_sent.wait(), timeout=1)
            http_stream.emit(" second")
            await asyncio.wait_for(chunk_started.wait(), timeout=1)
            with pytest.raises(HTTPStatusError) as caught:
                await asyncio.wait_for(sending[0], timeout=1)
            assert caught.value is error
            assert create.await_count == 2, "Send the start and one rejected chunk"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [b"", b"not-json", b'{"error": null}'])
    async def test_400_is_terminal_without_losing_the_original_http_error(self, http_stream, body):
        error = HTTPStatusError(
            "Bad request", request=Request("POST", "https://example.com"), response=Response(400, content=body)
        )
        create = AsyncMock(side_effect=error)
        http_stream._client.conversations.create_activity = create
        with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock) as sleep:
            http_stream.emit("Answer")
            await http_stream._pending
            with pytest.raises(TerminalStreamError) as caught:
                await http_stream.close()
        assert caught.value.__cause__ is error
        assert str(caught.value) == "Bad request"
        create.assert_awaited_once()
        sleep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recognized_first_timeout_keeps_existing_empty_close(self, http_stream):
        error = HTTPStatusError(
            "Forbidden",
            request=Request("POST", "https://example.com"),
            response=Response(
                403, json={"error": {"message": "Content stream finished due to exceeded streaming time."}}
            ),
        )
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(conversation_id, activity):
            started.set()
            await release.wait()
            raise error

        create = AsyncMock(side_effect=send)
        http_stream._client.conversations.create_activity = create
        http_stream._total_wait_timeout = 0.2
        http_stream.emit("Answer")
        await asyncio.wait_for(started.wait(), timeout=1)
        closing = asyncio.create_task(http_stream.close())
        await asyncio.sleep(0)
        release.set()
        done, _ = await asyncio.wait({closing}, timeout=0.05)
        assert not done, "Close must keep its deadline after a first-request streaming timeout"
        assert await asyncio.wait_for(closing, timeout=1) is None
        assert http_stream.timed_out
        create.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["terminal", "network"])
    async def test_classified_failure_after_id_keeps_existing_task_and_final_behavior(
        self, http_stream, kind, monkeypatch
    ):
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        http_stream.emit("First")
        await http_stream._pending
        create = http_stream._client.conversations.create_activity
        error = TerminalStreamError("Later failure") if kind == "terminal" else OSError("Later failure")
        rejected = AsyncMock(side_effect=error)
        http_stream._client.conversations.create_activity = rejected
        http_stream.emit(" second")
        with pytest.raises(type(error)) as caught:
            await http_stream._pending
        assert caught.value is error
        assert rejected.await_count == (1 if kind == "terminal" else 8)

        http_stream._client.conversations.create_activity = create
        result = await asyncio.wait_for(http_stream.close(), timeout=1)
        assert result is not None
        assert result.id == "activity-1"
        assert result.activity_params.text == "First second"

    @pytest.mark.asyncio
    async def test_stream_update_status_sends_typing_activity(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)
            stream.update("Thinking...")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            assert len(mock_api_client.sent_activities) > 0
            activity = mock_api_client.sent_activities[0]
            assert isinstance(activity, TypingActivityInput)
            assert activity.text == "Thinking..."
            assert activity.channel_data is not None
            assert activity.channel_data.stream_type == "informative"
            assert stream.sequence >= 2

    @pytest.mark.asyncio
    async def test_stream_sequence_of_update_and_emit(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)
            stream.update("Preparing response...")
            stream.emit("Final response message")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            assert len(mock_api_client.sent_activities) >= 2
            typing_activity = mock_api_client.sent_activities[0]
            message_activity = mock_api_client.sent_activities[1]

            assert isinstance(typing_activity, TypingActivityInput)
            assert typing_activity.text == "Preparing response..."
            assert message_activity.text == "Final response message"
            assert stream.sequence >= 3

    @pytest.mark.asyncio
    async def test_stream_concurrent_emits_do_not_flush_simultaneously(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        concurrent_entries = 0
        max_concurrent_entries = 0
        lock = asyncio.Lock()
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)

        async def mock_send(conversation_id, activity):
            nonlocal concurrent_entries, max_concurrent_entries
            async with lock:
                concurrent_entries += 1
                max_concurrent_entries = max(max_concurrent_entries, concurrent_entries)
            await asyncio.sleep(0)
            async with lock:
                concurrent_entries -= 1
            return activity

        mock_api_client.conversations.create_activity = mock_send

        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)

            async def emit_task():
                stream.emit("Concurrent message")

            tasks = [asyncio.create_task(emit_task()) for _ in range(10)]
            await asyncio.gather(*tasks)
            await self._run_scheduled_flushes(scheduled)

            assert max_concurrent_entries == 1

    @pytest.mark.asyncio
    async def test_flush_schedules_queued_content_after_500_ms(self, http_stream):
        create = AsyncMock()

        async def send(conversation_id, activity):
            if create.await_count == 1:
                http_stream.emit(" second")
            return SentActivity(id="stream-1", activity_params=activity)

        create.side_effect = send
        http_stream._client.conversations.create_activity = create
        with patch.object(asyncio.get_running_loop(), "call_later") as call_later:
            http_stream.emit("first")
            await http_stream._pending

            call_later.assert_called_once()
            delay, callback = call_later.call_args.args
            assert delay == 0.5
            assert http_stream.count == 1
            assert create.await_count == 1

            await callback()
            assert http_stream.count == 0
            assert create.await_count == 2
            assert create.await_args is not None
            assert create.await_args.args[1].text == "first second"

        result = await http_stream.close()
        assert result is not None
        assert result.activity_params.text == "first second"

    @pytest.mark.asyncio
    async def test_flush_propagates_task_cancellation(self, http_stream):
        started = asyncio.Event()
        blocked = asyncio.Event()

        async def send(conversation_id, activity):
            started.set()
            await blocked.wait()

        create = AsyncMock(side_effect=send)
        http_stream._client.conversations.create_activity = create
        http_stream.emit("first")
        pending = http_stream._pending
        await asyncio.wait_for(started.wait(), timeout=1)
        pending.cancel()

        with pytest.raises(asyncio.CancelledError):
            await pending

        create.assert_awaited_once()
        assert http_stream._pending is None
        assert not http_stream._lock.locked()
        assert http_stream._state_changed.is_set()
        assert not http_stream.timed_out

    @pytest.mark.parametrize(
        "message, expected",
        [
            ("Content stream finished due to exceeded streaming time.", StreamTimedOutError),
            ("Content stream is not allowed", StreamNotAllowedError),
            ("Content stream is not allowed on an already completed streamed message", TerminalStreamError),
            ("Message size too large", TerminalStreamError),
            ("Request streamed content should contain the previously streamed content", TerminalStreamError),
            ("Unexpected service failure", TerminalStreamError),
            ("Content stream was canceled by user.", TerminalStreamError),
        ],
    )
    @pytest.mark.asyncio
    async def test_send_maps_403_message_to_error(self, mock_api_client, conversation_reference, message, expected):
        error = HTTPStatusError(
            "Forbidden",
            request=Request("POST", "https://example.com"),
            response=Response(403, json={"error": {"message": message}}),
        )
        mock_api_client.conversations.create_activity = AsyncMock(side_effect=error)
        stream = HttpStream(mock_api_client, conversation_reference)

        with pytest.raises(expected) as exc_info:
            await stream._send_with_retry(TypingActivityInput(text="hi"), cycle=stream._cycle_id)

        assert type(exc_info.value) is expected
        assert exc_info.value.__cause__ is error
        assert stream.timed_out is (expected is StreamTimedOutError)
        with pytest.warns(DeprecationWarning, match="Teams no longer supports stopping a stream"):
            assert stream.canceled is False
        mock_api_client.conversations.create_activity.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_send_403_with_empty_body_raises_stream_error(self, mock_api_client, conversation_reference):
        """A 403 with an empty/non-JSON body is treated as an unknown stream error instead of crashing."""

        async def mock_send_403(conversation_id, activity):
            raise HTTPStatusError(
                "Forbidden",
                request=Request("POST", "https://example.com"),
                response=Response(403),
            )

        mock_api_client.conversations.create_activity = mock_send_403
        stream = HttpStream(mock_api_client, conversation_reference)

        with pytest.raises(TerminalStreamError):
            await stream._send(TypingActivityInput(text="hi"), cycle=stream._cycle_id)

    @pytest.mark.asyncio
    async def test_final_send_timeout_updates_original_message_in_place(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """If the *final* streamed send trips the ten-minute limit, the buffered content updates the
        original streamed message in place (reuses id -> update path) instead of erroring."""
        create_calls = 0
        updates: list[dict] = []
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:

            async def mock_create(conversation_id, activity):
                nonlocal create_calls
                create_calls += 1
                if create_calls == 2:
                    # The final streamed send (carries streamInfo) is the first to time out.
                    raise HTTPStatusError(
                        "Forbidden",
                        request=Request("POST", "https://example.com"),
                        response=Response(
                            403,
                            json={"error": {"message": "Content stream finished due to exceeded streaming time."}},
                        ),
                    )
                return SentActivity(id="stream-1", activity_params=activity)

            async def mock_update(conversation_id, activity_id, activity):
                updates.append(
                    {
                        "id": activity_id,
                        "text": activity.text,
                        "has_streaminfo": any(
                            getattr(e, "type", None) == "streaminfo" for e in (activity.entities or [])
                        ),
                        "channel_data": activity.channel_data,
                    }
                )
                return SentActivity(id=activity_id, activity_params=activity)

            mock_api_client.conversations.create_activity = mock_create
            mock_api_client.conversations.update_activity = mock_update
            stream = HttpStream(mock_api_client, conversation_reference)

            stream.emit("Final answer")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            result = await stream.close()

            # After the timeout, close() updates the original message in place rather than
            # posting a duplicate: exactly one update, reusing the id, with no stream markers.
            assert stream._timed_out is True
            assert len(updates) == 1
            assert updates[0]["id"] == "stream-1"
            assert updates[0]["text"] == "Final answer"
            assert updates[0]["has_streaminfo"] is False
            assert updates[0]["channel_data"] is None
            assert result is not None

    @pytest.mark.asyncio
    async def test_stream_timeout_during_streaming_updates_in_place(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """If a chunk send times out mid-stream, close() updates the original message in place."""
        create_calls = 0
        updates: list[dict] = []
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:

            async def mock_create(conversation_id, activity):
                nonlocal create_calls
                create_calls += 1
                if create_calls == 2:
                    raise HTTPStatusError(
                        "Forbidden",
                        request=Request("POST", "https://example.com"),
                        response=Response(
                            403,
                            json={"error": {"message": "Content stream finished due to exceeded streaming time."}},
                        ),
                    )
                return SentActivity(id="stream-1", activity_params=activity)

            async def mock_update(conversation_id, activity_id, activity):
                updates.append(
                    {
                        "id": activity_id,
                        "text": activity.text,
                        "has_streaminfo": any(
                            getattr(e, "type", None) == "streaminfo" for e in (activity.entities or [])
                        ),
                    }
                )
                return SentActivity(id=activity_id, activity_params=activity)

            mock_api_client.conversations.create_activity = mock_create
            mock_api_client.conversations.update_activity = mock_update
            stream = HttpStream(mock_api_client, conversation_reference)

            # First chunk streams fine (create #1 -> id assigned).
            stream.emit("chunk 1 ")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            # Second chunk send times out (create #2 -> 403), swallowed, _timed_out set.
            stream.emit("chunk 2")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            assert stream._timed_out is True

            result = await stream.close()

            # close() takes the timed-out branch and updates the original message in place.
            assert len(updates) == 1
            assert updates[0]["id"] == "stream-1"
            assert updates[0]["text"] == "chunk 1 chunk 2"
            assert updates[0]["has_streaminfo"] is False
            assert result is not None

    @pytest.mark.asyncio
    async def test_close_returns_stream_id_when_final_response_has_placeholder(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """The final streaming response is empty, so close() must retain the first chunk's id."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        close_activities: list[SentActivity] = []
        close_event = asyncio.Event()

        async def handle_close(activity: SentActivity) -> None:
            close_activities.append(activity)
            close_event.set()

        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)
            stream.on_close(handle_close)

            stream.emit("Streamed content")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            result = await stream.close()

        assert result is not None
        assert result.id == "activity-1"
        await asyncio.wait_for(close_event.wait(), timeout=1)
        assert close_activities == [result]
        assert close_activities[0].id == "activity-1"

    @pytest.mark.asyncio
    async def test_final_activity_last_wins(self, mock_api_client, conversation_reference, patch_loop_call_later):
        """When multiple MessageActivityInputs are emitted, the last one's non-text fields are used."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)

        update_call_count = 0
        original_create = mock_api_client.conversations.create_activity

        async def mock_send(*args):
            activity = args[-1]
            nonlocal update_call_count
            if (
                hasattr(activity, "id")
                and activity.id
                and not any(e.type == "streaminfo" for e in (activity.entities or []))
            ):
                update_call_count += 1
                return SentActivity(id=activity.id, activity_params=activity)
            return await original_create(*args)

        mock_api_client.conversations.create_activity = mock_send
        mock_api_client.conversations.update_activity = mock_send

        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)

            early_actions = SuggestedActions(
                to=[],
                actions=[CardAction(type=CardActionType.IM_BACK, title="Early", value="early")],
            )
            late_actions = SuggestedActions(
                to=[],
                actions=[CardAction(type=CardActionType.IM_BACK, title="Late", value="late")],
            )

            stream.emit("Hello ")
            stream.emit(MessageActivityInput(text="world").with_suggested_actions(early_actions))
            stream.emit(MessageActivityInput().add_ai_generated().with_suggested_actions(late_actions))
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            result = await stream.close()
            assert result is not None
            # The final activity should use the last emitted MessageActivityInput's suggested actions
            assert result.activity_params.suggested_actions == late_actions
            # Text should be accumulated from all emits
            assert result.activity_params.text == "Hello world"

    @pytest.mark.asyncio
    async def test_suggested_actions_on_final_message(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """Suggested actions emitted mid-stream appear on the final close() message."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)

        update_call_count = 0
        original_create = mock_api_client.conversations.create_activity

        async def mock_send(*args):
            activity = args[-1]
            nonlocal update_call_count
            if (
                hasattr(activity, "id")
                and activity.id
                and not any(e.type == "streaminfo" for e in (activity.entities or []))
            ):
                update_call_count += 1
                return SentActivity(id=activity.id, activity_params=activity)
            return await original_create(*args)

        mock_api_client.conversations.create_activity = mock_send
        mock_api_client.conversations.update_activity = mock_send

        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)

            actions = SuggestedActions(
                to=[],
                actions=[
                    CardAction(type=CardActionType.IM_BACK, title="Option A", value="a"),
                    CardAction(type=CardActionType.IM_BACK, title="Option B", value="b"),
                ],
            )

            stream.emit("Streaming content...")
            stream.emit(MessageActivityInput().with_suggested_actions(actions))
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            result = await stream.close()
            assert result is not None
            assert result.activity_params.suggested_actions is not None
            assert len(result.activity_params.suggested_actions.actions) == 2
            assert result.activity_params.suggested_actions.actions[0].title == "Option A"

    @pytest.mark.asyncio
    async def test_sensitivity_label_on_final_message(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """Keeps a sensitivity label from the last emitted message on the final message."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)

        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)

            stream.emit("Streaming content...")
            stream.emit(MessageActivityInput().add_sensitivity_label(SensitivityUsageInfo(at_id="label-id")))
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            result = await stream.close()
            assert result is not None
            entities = result.activity_params.model_dump(by_alias=True, exclude_none=True)["entities"]
            roots = [e for e in entities if e.get("type") == "https://schema.org/Message"]
            assert len(roots) == 1
            assert roots[0]["usageInfo"] == {"@type": "CreativeWork", "@id": "label-id"}

    @pytest.mark.asyncio
    async def test_text_format_retained_on_intermediate_chunks_and_final_message(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """Last emitted message's text_format applies to intermediate typing chunks and the
        final message (matches the attachments/entities/suggested_actions last-wins behavior)."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)

            # First message carries no text_format.
            stream.emit(MessageActivityInput(text="hello "))
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            # A later message sets text_format; last-message-wins semantics apply.
            stream.emit(MessageActivityInput(text="world").with_text_format("extendedmarkdown"))
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            result = await stream.close()

            sent = mock_api_client.sent_activities
            # First intermediate chunk (sent before text_format was ever emitted) has none.
            assert sent[0].type == "typing"
            assert sent[0].text_format is None

            # Second intermediate chunk, sent after the text_format-carrying message, retains it.
            assert sent[1].type == "typing"
            assert sent[1].text_format == "extendedmarkdown"

            # Final message also carries the last emitted text_format.
            assert result is not None
            assert result.activity_params.type == "message"
            assert result.activity_params.text_format == "extendedmarkdown"
            assert result.activity_params.text == "hello world"

    @pytest.mark.asyncio
    async def test_informative_update_sources_its_own_text_format(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """An informative update keeps its own text_format and is NOT overwritten by the
        last emitted message's format (the previous behavior incorrectly applied
        _final_activity.text_format to informative updates)."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)

            # Informative update with its own text_format, plus a message carrying a DIFFERENT
            # format in the same flush cycle. The informative chunk must keep its own value.
            stream.emit(
                TypingActivityInput()
                .with_text("Checking the release status...")
                .with_channel_data(ChannelData(stream_type="informative"))
                .with_text_format("extendedmarkdown")
            )
            stream.emit(MessageActivityInput(text="body").with_text_format("markdown"))
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            sent = mock_api_client.sent_activities
            informative = [a for a in sent if getattr(a.channel_data, "stream_type", None) == "informative"]
            assert len(informative) == 1
            assert informative[0].type == "typing"
            assert informative[0].text == "Checking the release status..."
            assert informative[0].text_format == "extendedmarkdown"

    @pytest.mark.asyncio
    async def test_update_with_text_format_sends_informative_chunk_with_that_format(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """update(text, text_format) sends an informative typing chunk carrying that format."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)
            stream.update("Thinking...", "extendedmarkdown")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            sent = mock_api_client.sent_activities
            assert sent[0].type == "typing"
            assert sent[0].channel_data is not None
            assert sent[0].channel_data.stream_type == "informative"
            assert sent[0].text_format == "extendedmarkdown"

    @pytest.mark.asyncio
    async def test_update_without_text_format_omits_it(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """update(text) and update(text, None) omit text_format (Teams default: markdown)."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)
            stream.update("no format")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)
            stream.update("explicit none", None)
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            sent = mock_api_client.sent_activities
            assert sent[0].type == "typing"
            assert sent[0].text_format is None
            assert sent[1].text_format is None

    @pytest.mark.asyncio
    async def test_final_send_timeout_retains_text_format(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """The timeout fallback (sendFinal-equivalent) still carries the last emitted text_format
        since it reuses the same buffered final activity."""
        create_calls = 0
        updates: list[dict] = []
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:

            async def mock_create(conversation_id, activity):
                nonlocal create_calls
                create_calls += 1
                if create_calls == 2:
                    raise HTTPStatusError(
                        "Forbidden",
                        request=Request("POST", "https://example.com"),
                        response=Response(
                            403,
                            json={"error": {"message": "Content stream finished due to exceeded streaming time."}},
                        ),
                    )
                return SentActivity(id="stream-1", activity_params=activity)

            async def mock_update(conversation_id, activity_id, activity):
                updates.append({"id": activity_id, "text": activity.text, "text_format": activity.text_format})
                return SentActivity(id=activity_id, activity_params=activity)

            mock_api_client.conversations.create_activity = mock_create
            mock_api_client.conversations.update_activity = mock_update
            stream = HttpStream(mock_api_client, conversation_reference)

            stream.emit(MessageActivityInput(text="Final answer").with_text_format("extendedmarkdown"))
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            result = await stream.close()

            assert stream._timed_out is True
            assert len(updates) == 1
            assert updates[0]["text"] == "Final answer"
            assert updates[0]["text_format"] == "extendedmarkdown"
            assert result is not None

    @pytest.mark.asyncio
    async def test_close_waits_for_flush_to_complete(self, mock_api_client, conversation_reference):
        """close() must not send the final message while a flush is still mid-await."""
        stream = HttpStream(mock_api_client, conversation_reference)

        # Simulate a flush in progress: lock held, _id assigned, text accumulated.
        # This mirrors the window after the inner queue drain but before SendActivity awaits resolve.
        await stream._lock.acquire()
        stream._id = "activity-1"
        stream._text = "Response text"

        close_task = asyncio.create_task(stream.close())

        # Give close() a chance to enter its wait loop, then confirm it has not sent the final message yet.
        await asyncio.sleep(0.05)
        assert mock_api_client.send_call_count == 0
        assert not close_task.done()

        # Release the lock and signal — close() should now proceed.
        stream._lock.release()
        stream._state_changed.set()

        result = await close_task
        assert result is not None
        assert result.id == "activity-1"
        assert mock_api_client.send_call_count == 1
        assert mock_api_client.sent_activities[0].text == "Response text"

    @pytest.mark.asyncio
    async def test_emit_after_close_reopens_stream_for_next_message(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        close_results: list[SentActivity] = []
        close_event = asyncio.Event()

        async def handle_close(activity: SentActivity) -> None:
            close_results.append(activity)
            close_event.set()

        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)
            stream.on_close(handle_close)

            stream.emit("First streamed message")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            first_result = await stream.close()
            await asyncio.wait_for(close_event.wait(), timeout=1)
            close_event.clear()
            assert first_result is not None
            assert stream.closed is True

            repeated_result = await stream.close()
            assert repeated_result is first_result
            assert stream.closed is True

            stream.emit("Second streamed message")
            assert stream.closed is False
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            second_result = await stream.close()
            await asyncio.wait_for(close_event.wait(), timeout=1)
            assert second_result is not None
            assert stream.closed is True

            assert first_result.id != second_result.id
            assert first_result.activity_params.text == "First streamed message"
            assert second_result.activity_params.text == "Second streamed message"
            assert [result.id for result in close_results] == [first_result.id, second_result.id]

    @pytest.mark.asyncio
    async def test_reply_to_id_threads_all_streamed_sends(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """Every streamed send (informative, streaming, final) is threaded under the inbound
        activity via reply_to_id so the response replies within the original message thread."""
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:
            stream = HttpStream(mock_api_client, conversation_reference)

            stream.update("Thinking...")  # informative update
            stream.emit("hello ")  # streaming chunk
            stream.emit("world")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            result = await stream.close()  # final message

            assert len(mock_api_client.sent_activities) > 0
            # Informative, streaming, and final sends are all threaded to the inbound message.
            assert all(a.reply_to_id == "test-activity" for a in mock_api_client.sent_activities)

            # And specifically the final message.
            final_activities = [
                a
                for a in mock_api_client.sent_activities
                if a.channel_data is not None and a.channel_data.stream_type == "final"
            ]
            assert len(final_activities) == 1
            assert final_activities[0].reply_to_id == "test-activity"
            assert result is not None
            assert result.activity_params.reply_to_id == "test-activity"

    @pytest.mark.asyncio
    async def test_reply_to_id_set_on_timeout_in_place_update(
        self, mock_api_client, conversation_reference, patch_loop_call_later
    ):
        """The in-place update taken after a streaming timeout is also threaded under the
        inbound activity via reply_to_id."""
        create_calls = 0
        updated_activities: list = []
        loop = asyncio.get_running_loop()
        patcher, scheduled = patch_loop_call_later(loop)
        with patcher:

            async def mock_create(conversation_id, activity):
                nonlocal create_calls
                create_calls += 1
                if create_calls == 2:
                    # The final streamed send (carries streamInfo) trips the ten-minute limit,
                    # forcing the in-place update path.
                    raise HTTPStatusError(
                        "Forbidden",
                        request=Request("POST", "https://example.com"),
                        response=Response(
                            403,
                            json={"error": {"message": "Content stream finished due to exceeded streaming time."}},
                        ),
                    )
                return SentActivity(id="stream-1", activity_params=activity)

            async def mock_update(conversation_id, activity_id, activity):
                updated_activities.append(activity)
                return SentActivity(id=activity_id, activity_params=activity)

            mock_api_client.conversations.create_activity = mock_create
            mock_api_client.conversations.update_activity = mock_update
            stream = HttpStream(mock_api_client, conversation_reference)

            stream.emit("Final answer")
            await asyncio.sleep(0)
            await self._run_scheduled_flushes(scheduled)

            await stream.close()

            assert stream._timed_out is True
            assert len(updated_activities) == 1
            assert updated_activities[0].reply_to_id == "test-activity"


def _http_error(status_code: int) -> HTTPStatusError:
    return HTTPStatusError(
        "error",
        request=Request("POST", "https://example.com"),
        response=Response(status_code),
    )


class TestHttpStreamReplyChain:
    @pytest.fixture
    def api_client(self):
        client = MagicMock(spec=ApiClient)
        client.from_service_url.return_value = client
        client.conversations = MagicMock()
        client.conversations._create_reply_chain_activity = AsyncMock(
            side_effect=lambda conversation_id, activity_id, activity: SentActivity(
                id="stream-1", activity_params=activity
            )
        )
        client.conversations.create_activity = AsyncMock(
            side_effect=lambda conversation_id, activity: SentActivity(id="created-1", activity_params=activity)
        )
        client.conversations.update_activity = AsyncMock(
            side_effect=lambda conversation_id, activity_id, activity: SentActivity(
                id=activity_id, activity_params=activity
            )
        )
        return client

    @pytest.fixture
    def ref(self):
        return ConversationReference(
            service_url="https://smba.trafficmanager.net/teams/",
            bot=Account(id="test-bot", name="Test Bot"),
            conversation=ConversationAccount(id="conversation-id", conversation_type="personal"),
            activity_id="test-activity",
            channel_id="msteams",
        )

    @pytest.fixture
    def reply_chain(self):
        return StreamReplyChain(chat_or_channel_id="chat-id", reply_chain_id="root-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("start", ["emit", "update"])
    async def test_close_deadline_bounds_a_never_settling_recovery_request(self, ref, start, caplog):
        requests = []
        failures = []
        failed = asyncio.Event()
        recovery_started = asyncio.Event()
        recovery_cancelled = asyncio.Event()
        recovery = []
        never = asyncio.Event()

        async def handle(request):
            requests.append(json.loads(request.content))
            if len(requests) <= 8:
                return Response(503)
            task = asyncio.current_task()
            assert task is not None
            recovery.append(task)
            recovery_started.set()
            try:
                await never.wait()
            except asyncio.CancelledError:
                recovery_cancelled.set()
                raise
            return Response(201, json={"id": "unreachable"})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle), timeout=None) as http:

            async def record_response(response):
                try:
                    response.raise_for_status()
                except HTTPStatusError as error:
                    failures.append(error)
                    if len(failures) == 8:
                        failed.set()
                    raise

            stream = HttpStream(
                ApiClient(ref.service_url, Client(_http=http)), ref, StreamOptions(StreamReplyChain("chat/id", "100"))
            )
            http.event_hooks["response"].append(record_response)
            with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock):
                getattr(stream, start)("Pending response")
                await asyncio.wait_for(failed.wait(), timeout=1)
                initial = failures[-1]
                stream._total_wait_timeout = 0.01
                closing = asyncio.create_task(stream.close())
                try:
                    await asyncio.wait_for(recovery_started.wait(), timeout=1)
                    done, _ = await asyncio.wait({closing}, timeout=0.25)
                    assert closing in done, "Close deadline must bound the never-settling recovery request"
                    with pytest.raises(HTTPStatusError) as caught:
                        closing.result()
                    assert caught.value is initial
                    assert not recovery[0].done()
                    assert not stream.closed and stream.count == 0
                    assert not recovery_cancelled.is_set()
                    assert len(requests) == 9
                    assert requests[-1]["text"] == "Pending response"
                    assert sum("Timeout while waiting" in record.message for record in caplog.records) == 1
                finally:
                    tasks = [closing, *recovery]
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("conversation_type", ["personal", "groupChat", "meeting"])
    async def test_keeps_every_chat_stream_request_in_the_reply_chain(
        self, api_client, ref, reply_chain, conversation_type
    ):
        ref.conversation.conversation_type = conversation_type
        stream = HttpStream(api_client, ref, StreamOptions(reply_chain))

        stream.emit("one")
        await asyncio.sleep(0)
        stream.emit("two")
        await asyncio.sleep(0)
        await stream.close()

        calls = api_client.conversations._create_reply_chain_activity.call_args_list
        assert len(calls) == 3
        assert all(call.args[:2] == ("chat-id", "root-1") for call in calls)
        args = calls[0].args
        assert args[:2] == ("chat-id", "root-1")
        assert isinstance(args[2], TypingActivityInput)
        assert args[2].id is None
        assert args[2].reply_to_id == "test-activity"
        assert args[2].conversation == ref.conversation
        assert all(call.args[2].id == "stream-1" for call in calls[1:])
        assert calls[-1].args[2].text == "onetwo"
        api_client.conversations.create_activity.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("conversation_type", [None, "", "channel"])
    async def test_sends_only_the_first_request_to_the_reply_chain_without_a_chat_type(
        self, api_client, ref, reply_chain, conversation_type
    ):
        ref.conversation.conversation_type = conversation_type
        stream = HttpStream(api_client, ref, StreamOptions(reply_chain))

        stream.emit("one")
        await asyncio.sleep(0)
        stream.emit("two")
        await asyncio.sleep(0)
        await stream.close()

        chain_calls = api_client.conversations._create_reply_chain_activity.call_args_list
        assert len(chain_calls) == 1
        assert chain_calls[0].args[:2] == ("chat-id", "root-1")
        assert isinstance(chain_calls[0].args[2], TypingActivityInput)
        assert chain_calls[0].args[2].text == "one"
        later = api_client.conversations.create_activity.call_args_list
        assert len(later) == 2
        assert all(call.args[0] == "conversation-id" and call.args[1].id == "stream-1" for call in later)
        assert later[-1].args[1].text == "onetwo"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "groupChat", "channel", "channel-fallback", "unplaced"])
    @pytest.mark.parametrize("start", ["emit", "update"])
    async def test_stream_wire_routes_preserve_payloads_and_ids(self, ref, scope, start):
        requests = []
        fallback = scope == "channel-fallback"
        ref.conversation.conversation_type = "channel" if scope.startswith("channel") else "personal"
        if scope == "groupChat":
            ref.conversation.conversation_type = "groupChat"
        chain_path = "/teams/v3/conversations/chat%2Fid/replyChains/100"
        activities_path = "/teams/v3/conversations/conversation-id/activities"

        def handle(request):
            requests.append((request.method, request.url.raw_path.decode(), json.loads(request.content)))
            if fallback and len(requests) == 1:
                return Response(404)
            if len(requests) == (2 if fallback else 1):
                return Response(201, json={"id": "stream-1"})
            return Response(202)

        card = AdaptiveCard(body=[TextBlock(text="Final card")])
        completion = MessageActivityInput(text="two", entities=[PlanInfoEntity(plan_type="complete")]).add_card(card)
        chunks = MagicMock()
        closed = MagicMock()
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
            options = None if scope == "unplaced" else StreamOptions(StreamReplyChain("chat/id", "100"))
            stream = HttpStream(ApiClient(ref.service_url, Client(_http=http)), ref, options)
            stream.on_chunk(chunks)
            stream.on_close(closed)
            if start == "update":
                stream.update("one")
            else:
                stream.emit("one")
            await stream._pending
            stream.emit(completion)
            await stream._pending
            result = await stream.close()

        expected_paths = (
            [activities_path] * 3
            if scope == "unplaced" or fallback
            else [chain_path, activities_path, activities_path]
            if scope == "channel"
            else [chain_path] * 3
        )
        if fallback:
            expected_paths.insert(0, chain_path)
        assert [path for _, path, _ in requests] == expected_paths
        assert all(method == "POST" for method, _, _ in requests)
        payloads = [payload for _, _, payload in requests[int(fallback) :]]
        first, content, final = payloads
        assert [payload["type"] for payload in payloads] == ["typing", "typing", "message"]
        assert "id" not in first
        assert [content["id"], final["id"]] == ["stream-1", "stream-1"]
        assert first["text"] == "one"
        expected_text = "two" if start == "update" else "onetwo"
        assert content["text"] == final["text"] == expected_text
        assert first["entities"] == [
            {
                "type": "streaminfo",
                "streamType": "informative" if start == "update" else "streaming",
                "streamSequence": 1,
            }
        ]
        assert content["entities"] == [
            {"type": "streaminfo", "streamType": "streaming", "streamSequence": 2, "streamId": "stream-1"}
        ]
        assert final["attachments"] == completion.model_dump(by_alias=True, exclude_none=True)["attachments"]
        assert {"type": "planInfo", "planType": "complete"} in final["entities"]
        assert {"type": "streaminfo", "streamType": "final", "streamId": "stream-1"} in final["entities"]
        assert final["channelData"] == {"streamId": "stream-1", "streamType": "final"}
        assert all(payload["replyToId"] == ref.activity_id for payload in payloads)
        assert result is not None
        assert result.id == "stream-1"
        assert result.activity_params.text == expected_text
        assert [call.args[0].id for call in chunks.call_args_list] == ["stream-1", "stream-1"]
        closed.assert_called_once_with(result)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("timeout_during_chunk", [False, True])
    async def test_placed_chat_timeout_preserves_plain_update_wire_route(self, ref, timeout_during_chunk):
        requests = []
        chain_path = "/teams/v3/conversations/chat%2Fid/replyChains/100"
        update_path = "/teams/v3/conversations/conversation-id/activities/stream-1"

        def handle(request):
            requests.append((request.method, request.url.raw_path.decode(), json.loads(request.content)))
            if len(requests) == 1:
                return Response(201, json={"id": "stream-1"})
            if len(requests) == 2:
                return Response(403, json={"error": {"message": "exceeded streaming time"}})
            return Response(200, json={"id": "stream-1"})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
            stream = HttpStream(
                ApiClient(ref.service_url, Client(_http=http)), ref, StreamOptions(StreamReplyChain("chat/id", "100"))
            )
            stream.emit("Answer")
            await stream._pending
            if timeout_during_chunk:
                stream.emit(" continued")
                await stream._pending
            result = await stream.close()

        assert [(method, path) for method, path, _ in requests] == [
            ("POST", chain_path),
            ("POST", chain_path),
            ("PUT", update_path),
        ]
        final = requests[-1][2]
        assert final["id"] == "stream-1"
        assert final["text"] == ("Answer continued" if timeout_during_chunk else "Answer")
        assert all(entity["type"] != "streaminfo" for entity in final.get("entities", []))
        assert "channelData" not in final
        assert result is not None
        assert result.id == "stream-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 404, 403])
    async def test_rejected_chat_final_stays_on_reply_chain_without_fallback(self, ref, status):
        requests = []
        failures = []
        responses = []
        chain_path = "/teams/v3/conversations/chat%2Fid/replyChains/100"

        def handle(request):
            requests.append((request.method, request.url.raw_path.decode(), json.loads(request.content)))
            response = (
                Response(201, json={"id": "stream-1"})
                if len(requests) == 1
                else Response(status, json={"error": {"message": "Final request rejected"}})
            )
            responses.append(response)
            return response

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:

            async def record_response(response):
                try:
                    response.raise_for_status()
                except HTTPStatusError as error:
                    failures.append(error)
                    raise

            stream = HttpStream(
                ApiClient(ref.service_url, Client(_http=http)), ref, StreamOptions(StreamReplyChain("chat/id", "100"))
            )
            http.event_hooks["response"].append(record_response)
            on_close = MagicMock()
            stream.on_close(on_close)
            stream.emit("Answer")
            await stream._pending
            with patch("microsoft_teams.apps.utils.retry.asyncio.sleep", new_callable=AsyncMock) as sleep:
                with pytest.raises(TerminalStreamError if status == 403 else HTTPStatusError) as caught:
                    await stream.close()

        attempts = 1 if status in (400, 403) else 5
        assert len(requests) == 1 + attempts
        assert [(method, path) for method, path, _ in requests] == [("POST", chain_path)] * (1 + attempts)
        assert all(payload["id"] == "stream-1" and payload["type"] == "message" for _, _, payload in requests[1:])
        assert sleep.await_count == attempts - 1
        if status == 403:
            assert caught.value.__cause__ is failures[-1]
        else:
            assert caught.value is failures[-1]
        assert failures[-1].response is responses[-1]
        on_close.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_first_chunk_in_the_reply_chain_does_not_emit_the_preview_warning(self, ref, reply_chain):
        conversations = ConversationClient("https://service.example", Client(ClientOptions()))
        activities = MagicMock()
        activities.create_reply_chain = AsyncMock(
            side_effect=lambda conversation_id, activity_id, activity, **kwargs: SentActivity(
                id="stream-1", activity_params=activity
            )
        )
        activities.create = AsyncMock(
            side_effect=lambda conversation_id, activity, **kwargs: SentActivity(
                id="created-1", activity_params=activity
            )
        )
        conversations._activities_client = activities  # pyright: ignore[reportPrivateUsage]
        client = MagicMock(spec=ApiClient)
        client.from_service_url.return_value = client
        client.conversations = conversations
        stream = HttpStream(client, ref, StreamOptions(reply_chain))

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            stream.emit("one")
            await asyncio.sleep(0)
            await stream.close()

        assert activities.create_reply_chain.await_count == 2
        assert [w for w in caught if issubclass(w.category, ExperimentalWarning)] == []

    @pytest.mark.asyncio
    async def test_creates_in_the_conversation_when_there_is_no_reply_chain(self, api_client, ref):
        stream = HttpStream(api_client, ref)

        stream.emit("one")
        await asyncio.sleep(0)
        await stream.close()

        api_client.conversations._create_reply_chain_activity.assert_not_called()
        assert api_client.conversations.create_activity.call_args_list[0].args[0] == "conversation-id"

    @pytest.fixture
    def channel_ref(self, ref):
        return ref.model_copy(
            update={
                "conversation": ConversationAccount(
                    id="19:channel@thread.tacv2;messageid=100", conversation_type="channel"
                )
            }
        )

    @pytest.fixture
    def channel_reply_chain(self):
        return StreamReplyChain(chat_or_channel_id="19:channel@thread.tacv2", reply_chain_id="100")

    @pytest.mark.asyncio
    async def test_creates_the_first_chunk_in_the_conversation_when_a_channel_answers_404(
        self, api_client, channel_ref, channel_reply_chain
    ):
        api_client.conversations._create_reply_chain_activity = AsyncMock(side_effect=_http_error(404))
        stream = HttpStream(api_client, channel_ref, StreamOptions(channel_reply_chain))

        stream.emit("one")
        await asyncio.sleep(0)
        stream.emit("two")
        await asyncio.sleep(0)
        await stream.close()

        api_client.conversations._create_reply_chain_activity.assert_called_once()
        calls = api_client.conversations.create_activity.call_args_list
        assert len(calls) == 3
        assert all(call.args[0] == "19:channel@thread.tacv2;messageid=100" for call in calls)
        first = calls[0].args[1]
        assert first.id is None
        assert first.reply_to_id == "test-activity"
        assert isinstance(first, TypingActivityInput)

    @pytest.mark.asyncio
    async def test_later_chunks_follow_the_message_created_by_the_fallback(
        self, api_client, channel_ref, channel_reply_chain
    ):
        api_client.conversations._create_reply_chain_activity = AsyncMock(side_effect=_http_error(404))
        stream = HttpStream(api_client, channel_ref, StreamOptions(channel_reply_chain))

        stream.emit("one")
        await asyncio.sleep(0)
        stream.emit("two")
        await asyncio.sleep(0)
        result = await stream.close()

        calls = api_client.conversations.create_activity.call_args_list
        assert [call.args[1].id for call in calls[1:]] == ["created-1", "created-1"]
        assert result is not None
        assert result.id == "created-1"
        api_client.conversations._create_reply_chain_activity.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply_chain_id", ["root-1", "0", "000", "", "١٢٣"], ids=["text", "zero", "all-zeros", "empty", "non-ascii"]
    )
    async def test_does_not_fall_back_in_a_channel_when_the_reply_chain_id_is_not_a_plain_number(
        self, api_client, channel_ref, reply_chain_id
    ):
        api_client.conversations._create_reply_chain_activity = AsyncMock(side_effect=_http_error(404))
        reply_chain = StreamReplyChain(chat_or_channel_id="19:channel@thread.tacv2", reply_chain_id=reply_chain_id)
        stream = HttpStream(api_client, channel_ref, StreamOptions(reply_chain))

        with pytest.raises(HTTPStatusError):
            await stream._send(TypingActivityInput(text="one").add_stream_update(1), cycle=stream._cycle_id)

        api_client.conversations.create_activity.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("conversation_type", ["personal", "groupChat"])
    async def test_does_not_fall_back_in_a_chat_when_the_reply_chain_id_is_a_plain_number(
        self, api_client, ref, conversation_type
    ):
        api_client.conversations._create_reply_chain_activity = AsyncMock(side_effect=_http_error(404))
        reply_chain = StreamReplyChain(chat_or_channel_id="chat-id", reply_chain_id="100")
        chat_ref = ref.model_copy(
            update={"conversation": ConversationAccount(id="conversation-id", conversation_type=conversation_type)}
        )
        stream = HttpStream(api_client, chat_ref, StreamOptions(reply_chain))

        with pytest.raises(HTTPStatusError):
            await stream._send(TypingActivityInput(text="one").add_stream_update(1), cycle=stream._cycle_id)

        api_client.conversations.create_activity.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [400, 403, 500])
    async def test_does_not_fall_back_in_a_channel_for_other_statuses(
        self, api_client, channel_ref, channel_reply_chain, status_code
    ):
        api_client.conversations._create_reply_chain_activity = AsyncMock(side_effect=_http_error(status_code))
        stream = HttpStream(api_client, channel_ref, StreamOptions(channel_reply_chain))

        with pytest.raises((HTTPStatusError, TerminalStreamError)):
            await stream._send(TypingActivityInput(text="one").add_stream_update(1), cycle=stream._cycle_id)

        api_client.conversations._create_reply_chain_activity.assert_called_once()
        api_client.conversations.create_activity.assert_not_called()

    @pytest.mark.asyncio
    async def test_raises_the_error_of_the_fallback(self, api_client, channel_ref, channel_reply_chain):
        api_client.conversations._create_reply_chain_activity = AsyncMock(side_effect=_http_error(404))
        api_client.conversations.create_activity = AsyncMock(side_effect=_http_error(500))
        stream = HttpStream(api_client, channel_ref, StreamOptions(channel_reply_chain))

        with pytest.raises(HTTPStatusError):
            await stream._send(TypingActivityInput(text="one").add_stream_update(1), cycle=stream._cycle_id)

        api_client.conversations._create_reply_chain_activity.assert_called_once()
        api_client.conversations.create_activity.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [400, 404, 500])
    async def test_does_not_fall_back_when_the_reply_chain_call_fails(self, api_client, ref, reply_chain, status_code):
        api_client.conversations._create_reply_chain_activity = AsyncMock(side_effect=_http_error(status_code))
        stream = HttpStream(api_client, ref, StreamOptions(reply_chain))

        with pytest.raises(TerminalStreamError if status_code == 400 else HTTPStatusError):
            await stream._send(TypingActivityInput(text="one").add_stream_update(1), cycle=stream._cycle_id)

        api_client.conversations.create_activity.assert_not_called()
