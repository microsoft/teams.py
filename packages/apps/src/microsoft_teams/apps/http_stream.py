"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable, NamedTuple, Optional, Union

from httpx2 import HTTPStatusError
from microsoft_teams.api import (
    ApiClient,
    ChannelData,
    ConversationReference,
    MessageActivityInput,
    PlanInfoEntity,
    SentActivity,
    TextFormat,
    TypingActivityInput,
)
from microsoft_teams.common import EventEmitter
from typing_extensions import deprecated

from .plugins.streamer import (
    PlanConflictStreamError,
    StreamerEvent,
    StreamerProtocol,
    StreamNotAllowedError,
    StreamTimedOutError,
    TerminalStreamError,
)
from .utils import RetryOptions, retry
from .utils.retry import retry_after_seconds

logger = logging.getLogger(__name__)
_STREAM_TIMEOUT = 30.0


class _StopRetry(Exception):
    """Stop retrying while preserving the original exception for the caller."""

    def __init__(self, failure: Exception) -> None:
        super().__init__("stream cycle ended")
        self.failure = failure


class StreamReplyChain(NamedTuple):
    """Where stream requests are sent in a reply chain (thread).

    This API is in preview and may change in the future.
    Diagnostic: ExperimentalTeamsThreading
    """

    chat_or_channel_id: str
    """The id of the chat or channel the reply chain is in, from `channel_data.chat.id` or `channel_data.channel.id`.

    Every chat-thread streamed request is sent here; channels, or a reference without a conversation type,
    use this only for the first request.
    The stream's conversation reference must be for the same conversation.
    Later channel requests and ordinary timeout recovery use the reference conversation.
    """

    reply_chain_id: str
    """The id of the message at the root of the reply chain, from `channel_data.reply_chain.id`."""


@dataclass(frozen=True)
class StreamOptions:
    """Options for creating a stream.

    This API is in preview and may change in the future.
    Diagnostic: ExperimentalTeamsThreading
    """

    reply_chain: Optional[StreamReplyChain] = None
    """When set, chat streams use this reply chain for every streamed request.

    Channel streams, or a reference without a conversation type, use it only for the first request.
    """


class HttpStream(StreamerProtocol):
    """
    HTTP-based streaming implementation for Microsoft Teams activities.

    Flow:
    1. emit() adds activities to a queue
    2. _flush() drains the entire queue under a lock.
    3. Informative typing updates are sent immediately if no message started.
    4. Message text are combined into a typing chunk.
    5. Another flush is scheduled if more items remain.
    6. close() waits for queue to empty, then sends final message with stream_type='stream_final'

    The timeout cancellation ensures only one flush operation is scheduled at a time.
    The delays between flushes is to ensure we dont hit API rate limits with Microsoft Teams.
    """

    def __init__(self, client: ApiClient, ref: ConversationReference, options: Optional[StreamOptions] = None):
        """
        Initialize a new HttpStream instance.

        Args:
            client (ApiClient): The API client used to send activities to Microsoft Teams.
            ref (ConversationReference): Reference to the Teams conversation.
            options (Optional[StreamOptions]): Options for the stream.
                When `options.reply_chain` is set, every chat-thread streamed request uses that reply chain (thread).
                Channel streams use the reply chain only for the first request.
                So does a reference without a conversation type.
                Later channel requests and ordinary timeout recovery use the conversation of `ref`.
        """
        super().__init__()
        self._ref = ref
        self._reply_chain = options.reply_chain if options else None
        self._client = client.from_service_url(ref.service_url)
        self._events = EventEmitter[StreamerEvent]()

        self._cycle_id = 0
        self._flush_tasks: set[asyncio.Task[None]] = set()
        self._result: Optional[SentActivity] = None
        self._lock = asyncio.Lock()
        self._timeout: Optional[asyncio.TimerHandle] = None
        self._pending: Optional[asyncio.Task[None]] = None
        self._total_wait_timeout: float = _STREAM_TIMEOUT
        self._state_changed = asyncio.Event()

        self._timed_out = False
        self._reset_current_stream()

    def _start_next_cycle(self) -> None:
        self._cycle_id += 1
        self._throttle: Optional[tuple[float, HTTPStatusError]] = None
        self._final_retry: Optional[tuple[tuple[int, dict[str, object]], Exception]] = None
        self._lock = asyncio.Lock()
        self._pending = None
        self._final_send: Optional[asyncio.Task[Optional[SentActivity]]] = None
        if self._timeout is not None:
            self._timeout.cancel()
        self._timeout = None
        self._queue: deque[Union[MessageActivityInput, TypingActivityInput, str]] = deque()
        self._state_changed.set()

    def _reset_current_stream(self) -> None:
        """Reset per-message state for the current stream cycle."""
        self._start_next_cycle()
        self._first_request_failure: Optional[Exception] = None
        self._pending_start: Optional[TypingActivityInput] = None
        self._close_start_attempted = False
        self._retired = False
        self._index = 1
        self._id: Optional[str] = None
        self._text: str = ""
        self._channel_data: ChannelData = ChannelData()
        self._final_activity: Optional[MessageActivityInput] = None

    def _schedule_flush(self, retry_start: bool = False) -> asyncio.Task[None]:
        pending = asyncio.create_task(self._flush(retry_start=retry_start, cycle=self._cycle_id))
        self._pending = pending
        self._flush_tasks.add(pending)
        pending.add_done_callback(self._flush_done)
        return pending

    def _flush_done(self, task: asyncio.Task[None]) -> None:
        self._flush_tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Stream chunk failed", exc_info=error)

    def _reset_stream_for_next_stream(self) -> None:
        """Prepare the stream instance to start a new stream cycle."""
        self._reset_current_stream()
        self._result = None
        self._timed_out = False

    def _has_terminal_start_failure(self) -> bool:
        return isinstance(self._first_request_failure, (TerminalStreamError, PlanConflictStreamError))

    @property
    @deprecated("canceled is deprecated. Teams no longer supports stopping a stream.")
    def canceled(self) -> bool:
        """Always return False; the SDK no longer sets this deprecated cancellation flag."""
        return False

    @property
    def timed_out(self) -> bool:
        """
        Whether the stream has timed out.
        Teams enforces a ten-minute limit from the first informative or content chunk.
        """
        return self._timed_out

    @property
    def closed(self) -> bool:
        """Whether the current streamed message has been finalized."""
        return self._result is not None

    @property
    def count(self) -> int:
        """The total number of chunks queued to be sent."""
        return len(self._queue)

    @property
    def sequence(self) -> int:
        """The sequence number, representing the number of stream activities sent."""
        return self._index

    def on_chunk(self, handler: Callable[[SentActivity], Awaitable[None]]):
        self._events.on("chunk", handler)

    def on_close(self, handler: Callable[[SentActivity], Awaitable[None]]):
        self._events.on("close", handler)

    def emit(self, activity: Union[MessageActivityInput, TypingActivityInput, str]) -> None:
        """
        Emit a new activity to the stream.

        An explicit reply_to_id on the final message is preserved. Otherwise,
        the conversation reference's activity ID is used.

        Args:
            activity: The activity to emit.
        """

        if self.closed or self._retired:
            logger.debug("starting a new streamed message")
            self._reset_stream_for_next_stream()

        if isinstance(activity, str):
            activity = MessageActivityInput(text=activity, type="message")
        self._queue.append(activity)

        if not self._pending and not self._timeout:
            # Keep late arrivals queued until Retry-After expires, just like text emitted mid-send.
            loop = asyncio.get_running_loop()
            if self._throttle and self._throttle[0] > loop.time():
                self._timeout = loop.call_at(self._throttle[0], self._schedule_flush)
            else:
                self._schedule_flush()

    def update(self, text: str, text_format: Optional[TextFormat] = None) -> None:
        """
        Send informative updates before emitting (ex. "Thinking...").

        Args:
            text: The status text to send.
            text_format: Format of ``text`` (ex. ``'extendedmarkdown'``). Omit or pass
                ``None`` to use the Teams default (``'markdown'``).
        """
        typing_update = TypingActivityInput().with_text(text).with_channel_data(ChannelData(stream_type="informative"))
        if text_format is not None:
            typing_update.with_text_format(text_format)
        self.emit(typing_update)

    def clear_text(self) -> None:
        """
        Discard everything accumulated so far so the caller can emit a fresh
        card-only final activity.

        Clears the text buffer, drops queued message items so the next flush
        doesn't repopulate it, and discards the promoted final activity so any
        previously-flushed attachments/suggested actions aren't sent if the
        caller never emits a replacement. The stream id and channel data are
        kept intact so the new final activity still updates the stream in place.
        """
        # Safe without the lock: no await points here, so this runs atomically
        # w.r.t. the event loop and can't interleave with _flush's critical
        # section (_flush drains the queue before it ever awaits).
        self._text = ""
        self._queue = deque(item for item in self._queue if not isinstance(item, MessageActivityInput))
        self._final_activity = None

    async def _wait_for_id_and_queue(self, deadline: float, cycle: int):
        """Wait until _id is set, the queue is empty, and no flush is in progress, with a total timeout."""

        async def _poll():
            while True:
                if self._retired or cycle != self._cycle_id:
                    return
                if self._id and self._throttle and self._throttle[0] >= deadline:
                    # Repeated close calls must not retain every earlier caller on the cached error.
                    raise self._throttle[1].with_traceback(None)
                if not self._queue and self._id and not self._lock.locked():
                    return
                if not self._lock.locked() and self._pending is None:
                    if self._first_request_failure is not None:
                        return
                await self._state_changed.wait()
                self._state_changed.clear()

        try:
            await asyncio.wait_for(_poll(), timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
            if cycle != self._cycle_id or self._retired:
                return False
            return True
        except asyncio.TimeoutError:
            if cycle != self._cycle_id or self._retired:
                return False
            logger.warning(
                "Timeout while waiting for _id to be set, queue to be empty, and flush to complete, cannot close stream"
            )
            error = self._first_request_failure
            if error is None:
                return False
            self._retire_failed_start(error)
        raise error

    def _retire_failed_start(self, error: Exception) -> None:
        if not self._text and (
            (self._final_activity and self._final_activity.attachments)
            or any(isinstance(item, MessageActivityInput) and item.attachments for item in self._queue)
        ):
            error.add_note("The final card was not delivered because the stream could not start.")
        self._reset_current_stream()
        self._retired = True

    async def close(self) -> Optional[SentActivity]:
        """
        Finalize the current streamed response.

        HTTP 400 or 403 rejections, or a 409 PlanConflict response, stop further start attempts.
        Recognized streaming-timeout responses retain their existing recovery behavior.
        For other failures, such as network errors or HTTP 404, 429, or 5xx responses, buffered content is kept.
        The next emit() or update() retries the buffered response.
        If a failure remains before a stream ID exists, close() makes one final start attempt using the retry policy.
        Overlapping close calls share that final start attempt and any in-flight final send.
        An HTTP 400 is never retried. A retried final that Teams reports as already completed succeeds.
        If a failed start prevents delivery of a card-only final, the raised error includes a delivery note.
        If that attempt fails, close() raises the latest error.
        At the 30-second deadline, close() raises a recorded start failure or otherwise returns None.
        If Retry-After prevents closing a started stream by the deadline, close() raises the throttle error.
        Each send has its own 30-second retry budget. Neither deadline cancels an in-flight request.
        If no failure is recorded by then, close() stops.
        A failure recorded later is retried by the next emit() or update() with the buffered response.
        Reporting a failed start discards its buffered content.
        Subsequent closes neither resend nor raise that failure.
        If the start request was still pending when close() reported its failure, a later success is not finalized.
        That message is left to the Teams service's streaming timeout.
        The next emit() or update() starts a fresh response.

        Calling close() again does nothing until the next emit() or update().
        Emitting or updating after close starts a new streamed response using the same stream instance.

        A Plan timeout or final Plan conflict raises once and retires the failed cycle.
        Further closes return None until the next emit or update.
        """
        if self.closed:
            logger.debug("stream already closed with result")
            assert self._result is not None
            return self._result

        if self._retired:
            logger.debug("failed stream cycle already retired, nothing to close")
            return None

        if self._first_request_failure is None and self._index == 1 and not self._queue and not self._lock.locked():
            logger.debug("stream has no content to send, returning None")
            return None

        # Wait until _id is set, queue is empty, and no flush is in progress
        cycle = self._cycle_id
        deadline = asyncio.get_running_loop().time() + self._total_wait_timeout
        result = await self._wait_for_id_and_queue(deadline, cycle)
        if not result:
            return None
        if self._first_request_failure is not None and not self._has_terminal_start_failure():
            if not self._close_start_attempted:
                self._close_start_attempted = True
                self._schedule_flush(retry_start=True)
            result = await self._wait_for_id_and_queue(deadline, cycle)
            if not result:
                return None
        if self._first_request_failure is not None:
            error = self._first_request_failure
            self._retire_failed_start(error)
            raise error
        has_content = (
            self._text != ""
            or (self._final_activity and self._final_activity.attachments)
            or (self._final_activity and self._final_activity.suggested_actions)
        )
        if not has_content:
            logger.warning("no text, attachments, or suggested actions to send, cannot close stream")
            return None

        # Only the final send is shared. Each caller still observes its own startup deadline.
        if self._final_send is None:
            self._final_send = asyncio.create_task(self._finish(cycle))
            self._final_send.add_done_callback(self._final_done)
        return await asyncio.shield(self._final_send)

    def _final_done(self, task: asyncio.Task[Optional[SentActivity]]) -> None:
        if self._final_send is task:
            self._final_send = None
        # The only waiter may have been cancelled.
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Stream final send failed", exc_info=error)

    async def _finish(self, cycle: int) -> Optional[SentActivity]:
        if cycle != self._cycle_id:
            return None
        # Build final message from the last emitted MessageActivityInput (last wins)
        if self._timed_out:
            res = await self._send_final(cycle=cycle)
        else:
            # Keep all attempts of this close independent of caller edits during backoff.
            activity = self._final_activity.model_copy(deep=True) if self._final_activity else MessageActivityInput()
            activity.with_text(self._text).with_channel_data(self._channel_data)
            activity.id = self._id
            # A previous close may have added stream metadata before the send failed.
            activity.entities = [entity for entity in activity.entities or [] if entity.type != "streaminfo"]
            activity.add_stream_final()
            try:
                res = await self._send_with_retry(activity, cycle=cycle)
            except PlanConflictStreamError:
                if cycle == self._cycle_id and any(
                    isinstance(entity, PlanInfoEntity) for entity in activity.entities or []
                ):
                    self._reset_current_stream()
                    self._retired = True
                raise
            except StreamTimedOutError:
                if cycle != self._cycle_id:
                    raise
                # The final streamed send tripped the ten-minute limit. Update the original
                # message in place with the buffered content: reuse the id and drop the
                # streamInfo entity + stream channel data so this routes to update, not create.
                res = await self._send_final(cycle=cycle)

        if cycle != self._cycle_id:
            return res
        # Emit close event
        self._events.emit("close", res)

        # Reset buffered message state; keep event handlers and terminal status.
        self._reset_current_stream()
        self._result = res
        logger.debug("stream closed with result: %s", res)

        return res

    def _final_retry_snapshot(self, activity: MessageActivityInput) -> dict[str, object]:
        snapshot = activity.model_copy(deep=True)
        snapshot.from_ = self._ref.bot
        snapshot.conversation = self._ref.conversation
        if snapshot.reply_to_id is None:
            snapshot.reply_to_id = self._ref.activity_id
        # streaminfo is regenerated on each close, so it is not part of the payload identity.
        snapshot.entities = [entity for entity in (snapshot.entities or []) if entity.type != "streaminfo"]
        return snapshot.model_dump(mode="json")

    async def _send_with_retry(
        self,
        activity: Union[TypingActivityInput, MessageActivityInput],
        options: Optional[RetryOptions] = None,
        *,
        cycle: int,
    ) -> SentActivity:
        """Send through retry, excluding terminal stream errors and Plan conflicts."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _STREAM_TIMEOUT
        if self._throttle is not None:
            resume_at, error = self._throttle
            if resume_at >= deadline:
                raise error.with_traceback(None)
            remaining = resume_at - loop.time()
            if remaining > 0:
                await asyncio.sleep(remaining)
                if cycle != self._cycle_id or loop.time() >= deadline:
                    raise error.with_traceback(None)
            self._throttle = None

        failure: Optional[Exception] = None
        final_key: Optional[tuple[int, dict[str, object]]] = None
        if (
            isinstance(activity, MessageActivityInput)
            and activity.id
            and activity.channel_data is not None
            and activity.channel_data.stream_type == "final"
        ):
            final_key = (cycle, self._final_retry_snapshot(activity))
            if self._final_retry is not None and self._final_retry[0] == final_key:
                failure = self._final_retry[1]
            else:
                self._final_retry = None

        async def attempt() -> SentActivity:
            nonlocal failure
            # Once the request's cycle is retired or finished, stop retrying and raise the last failure.
            if failure is not None and cycle != self._cycle_id:
                raise _StopRetry(failure)
            try:
                return await self._send(activity, cycle=cycle)
            except Exception as error:
                if (
                    failure is not None
                    and cycle == self._cycle_id
                    and isinstance(activity, MessageActivityInput)
                    and activity.id
                    and activity.channel_data is not None
                    and activity.channel_data.stream_type == "final"
                    and isinstance(error, TerminalStreamError)
                    and isinstance(error.__cause__, HTTPStatusError)
                    and error.__cause__.response.status_code == 403
                    and "already completed streamed message" in str(error).lower()
                ):
                    # Teams may have applied the final before the previous attempt failed.
                    return SentActivity(id=activity.id, activity_params=activity)
                failure = error
                if (
                    final_key is not None
                    and not isinstance(error, (TerminalStreamError, PlanConflictStreamError))
                    and not (isinstance(error, HTTPStatusError) and error.response.status_code == 400)
                ):
                    self._final_retry = (final_key, error)
                if cycle != self._cycle_id or (
                    isinstance(error, HTTPStatusError) and error.response.status_code == 400
                ):
                    raise _StopRetry(error) from error
                raise

        try:
            return await retry(
                attempt,
                options=options or RetryOptions(),
                deadline=deadline,
                non_retryable=(TerminalStreamError, PlanConflictStreamError, _StopRetry),
            )
        except HTTPStatusError as error:
            # A new flush or final send must respect the same server minimum
            # even when the retry helper has exhausted this send's budget.
            if cycle == self._cycle_id and not isinstance(error, PlanConflictStreamError):
                delay = retry_after_seconds(error)
                if delay > 0:
                    self._throttle = (loop.time() + delay, error)
            raise
        except _StopRetry as ended:
            raise ended.failure from ended.failure.__cause__

    async def _send_final(self, *, cycle: int) -> SentActivity:
        """Finalize the buffered stream content as a plain message update.

        This fallback is only valid for ordinary streamed content. If the buffered final
        payload still contains a ``PlanInfoEntity``, we cannot reuse the original streamed
        message as a PUT update because Plan completion is sent through the Plan lifecycle
        flow as a POST. In that case, raise ``StreamTimedOutError`` so the caller can recover
        by completing the Plan via ``Plan.complete()`` instead of retrying the same stream
        close path.
        """
        activity = self._final_activity or MessageActivityInput()
        if any(isinstance(entity, PlanInfoEntity) for entity in activity.entities or []):
            self._reset_current_stream()
            self._retired = True
            raise StreamTimedOutError(
                "The stream timed out before the Plan could be completed. "
                "Plan completion requires a POST, so the existing streamed message "
                "cannot be finalized using the PUT update fallback."
            )
        activity.with_text(self._text)
        activity.id = self._id
        activity.entities = [e for e in (activity.entities or []) if e.type != "streaminfo"]
        activity.channel_data = None
        return await self._send_with_retry(activity, cycle=cycle)

    async def _flush(self, retry_start: bool = False, *, cycle: int) -> None:
        """
        Flush the current activity queue.

        retry_start allows a failed response start to be retried after its queued activities were drained.
        """
        if cycle != self._cycle_id:
            return
        lock = self._lock
        latest_update = None
        # If there are no items in the queue, nothing to flush
        if lock.locked():
            return

        await lock.acquire()

        try:
            # A timer can fire after clear_text() emptied the queue. Release it for later emits.
            if self._timeout is not None:
                self._timeout.cancel()
                self._timeout = None

            if self._has_terminal_start_failure() or (not self._queue and not retry_start):
                return

            informative_updates: list[TypingActivityInput] = []
            start_length = len(self._queue)

            while self._queue:
                activity = self._queue.popleft()

                if isinstance(activity, MessageActivityInput):
                    self._text += activity.text or ""
                    self._final_activity = activity
                if isinstance(activity, (MessageActivityInput, TypingActivityInput)) and activity.channel_data:
                    merged = {**self._channel_data.model_dump(), **activity.channel_data.model_dump()}
                    self._channel_data = ChannelData(**merged)
                if (
                    isinstance(activity, TypingActivityInput)
                    and getattr(activity.channel_data, "stream_type", None) == "informative"
                    and self._text == ""
                ):
                    # If `_text` is not empty then it's possible that streaming has started.
                    # And so informative updates cannot be sent.
                    informative_updates.append(activity)

            if start_length == 0 and not retry_start:
                logger.debug("No activities to flush")
                return

            if self._timed_out:
                return

            if (
                retry_start
                and self._id is None
                and not informative_updates
                and self._pending_start is not None
                and self._pending_start.channel_data is not None
                and self._pending_start.channel_data.stream_type == "informative"
            ):
                informative_updates.append(self._pending_start.model_copy(deep=True))

            if informative_updates:
                latest_update = informative_updates[-1].model_copy(deep=True)

            # Streamed text chunks use last-emitted-message-wins for text_format (same as
            # attachments/entities/etc.), so they render like the final message.
            text_format = self._final_activity.text_format if self._final_activity else None

            # Send informative updates immediately. Each carries its own text_format, so keep the update's own value.
            for typing_update in informative_updates:
                await self._send_activity(typing_update)
                if cycle != self._cycle_id:
                    return

            # Send the combined text chunk
            if self._text:
                to_send = TypingActivityInput(text=self._text)
                if text_format:
                    to_send.with_text_format(text_format)
                await self._send_activity(to_send)
                if cycle != self._cycle_id:
                    return

        except Exception as error:
            if cycle != self._cycle_id:
                logger.exception("Stream flush failed after its cycle retired")
                return
            if self._id is not None:
                raise
            self._first_request_failure = error
            if latest_update is not None:
                self._pending_start = latest_update
            logger.exception("Stream startup failed")
        finally:
            # Reset flushing flag so future emits can trigger another flush
            if cycle == self._cycle_id:
                self._pending = None
                # Text emitted during a failed chunk must still be flushed before close().
                if self._queue and not self._timeout and not self._first_request_failure:
                    loop = asyncio.get_running_loop()
                    resume_at = self._throttle[0] if self._throttle else 0
                    self._timeout = loop.call_later(max(0.5, resume_at - loop.time()), self._schedule_flush)
            lock.release()
            self._state_changed.set()

    async def _send_activity(self, to_send: TypingActivityInput):
        """
        Send an activity to the Teams conversation with the ID.

        Args:
            activity: The activity to send.
        """
        cycle = self._cycle_id
        if self._id is None:
            self._pending_start = to_send.model_copy(deep=True)
        if self._id:
            to_send = to_send.with_id(self._id)
        to_send = to_send.add_stream_update(self._index)

        try:
            res = await self._send_with_retry(
                to_send,
                RetryOptions(max_delay=4.0, jitter_type="none", max_attempts=8),
                cycle=cycle,
            )
        except StreamTimedOutError:
            if cycle == self._cycle_id:
                self._first_request_failure = None
                self._pending_start = None
            return
        if cycle != self._cycle_id:
            return
        self._first_request_failure = None
        self._pending_start = None
        self._events.emit("chunk", res)
        self._index += 1
        if self._id is None:
            self._id = res.id
            self._state_changed.set()  # Notify that _id has been set

    async def _create_in_reply_chain(
        self, reply_chain: StreamReplyChain, to_send: Union[TypingActivityInput, MessageActivityInput]
    ) -> SentActivity:
        """
        Send every stream request to the reply chain (thread) when the conversation type is present and not channel.

        In a channel, or when the conversation type is missing, only the first request is sent there.

        In a channel, when the service answers HTTP 404 and the reply chain id is a plain non-zero number,
        the message is created in the conversation of the stream instead, once.
        Any other error is raised.
        """
        try:
            return await self._client.conversations._create_reply_chain_activity(  # pyright: ignore[reportPrivateUsage]
                reply_chain.chat_or_channel_id, reply_chain.reply_chain_id, to_send
            )
        except HTTPStatusError as e:
            reply_chain_id = reply_chain.reply_chain_id
            if (
                e.response.status_code != 404
                or self._ref.conversation.conversation_type != "channel"
                or not (reply_chain_id.isascii() and reply_chain_id.isdigit())
                or all(c == "0" for c in reply_chain_id)
            ):
                raise
        return await self._client.conversations.create_activity(self._ref.conversation.id, to_send)

    async def _send(self, to_send: Union[TypingActivityInput, MessageActivityInput], *, cycle: int) -> SentActivity:
        """
        Send or update an activity to the Teams conversation.

        Args:
            activity: The activity to send.
        """
        to_send.from_ = self._ref.bot
        to_send.conversation = self._ref.conversation
        if to_send.reply_to_id is None:
            to_send.reply_to_id = self._ref.activity_id

        try:
            if to_send.id and not any(e.type == "streaminfo" for e in (to_send.entities or [])):
                res = await self._client.conversations.update_activity(self._ref.conversation.id, to_send.id, to_send)
            elif self._reply_chain and (
                not to_send.id
                or (self._ref.conversation.conversation_type and self._ref.conversation.conversation_type != "channel")
            ):
                res = await self._create_in_reply_chain(self._reply_chain, to_send)
            else:
                res = await self._client.conversations.create_activity(self._ref.conversation.id, to_send)

            if to_send.id:
                res = res.model_copy(update={"id": to_send.id})

            return SentActivity.merge(to_send, res)
        except HTTPStatusError as e:
            if e.response.status_code == 400 and not to_send.id:
                try:
                    message = e.response.json().get("error", {}).get("message")
                except (ValueError, AttributeError):
                    message = None
                if not isinstance(message, str):
                    message = str(e)
                logger.warning("Teams returned a streaming error: %s", message)
                raise TerminalStreamError(message) from e

            if e.response.status_code == 409:
                try:
                    code = e.response.json().get("error", {}).get("code")
                except (ValueError, AttributeError):
                    code = None
                if code == "PlanConflict":
                    raise PlanConflictStreamError(str(e), request=e.request, response=e.response) from e

            # Various error codes are used for streaming.
            # https://learn.microsoft.com/en-us/microsoftteams/platform/bots/streaming-ux#response-codes
            if e.response.status_code == 403:
                message = ""
                try:
                    message = e.response.json().get("error", {}).get("message", "")
                except (ValueError, AttributeError):
                    # 403 with an empty or non-JSON body: treat as an unknown stream error.
                    pass
                if not isinstance(message, str):
                    message = ""
                normalized = message.lower()

                if "exceeded streaming time" in normalized:
                    if cycle == self._cycle_id:
                        self._timed_out = True
                    logger.warning(
                        "The bot failed to complete the streaming process within the strict time limit of ten minutes."
                    )
                    raise StreamTimedOutError(message) from e
                elif "not allowed" in normalized and "completed streamed message" not in normalized:
                    logger.warning("The streaming API isn't allowed for the user or bot.")
                    raise StreamNotAllowedError(message) from e
                else:
                    logger.warning("Teams returned a streaming error: %s", message)
                    raise TerminalStreamError(message) from e
            raise
