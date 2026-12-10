"""
Copyright (c) Microsoft Corporation. All rights reserved.
Licensed under the MIT License.
"""

import asyncio
import logging
from random import random

from microsoft_teams.api import CardAction, CardActionType, MessageActivity, MessageActivityInput, SuggestedActions
from microsoft_teams.apps import ActivityContext, App
from microsoft_teams.cards import AdaptiveCard, TextBlock

# Surface SDK INFO/WARNING logs (including the anonymous-mode startup warning
# emitted when CLIENT_ID / CLIENT_SECRET / TENANT_ID are not configured).
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = App()

# List of sample messages to emit
STREAM_MESSAGES = [
    "🚀 App installation detected! Starting stream...",
    "📊 Initializing data streams...",
    "✅ Connection established",
    "🔄 Processing background tasks...",
    "📈 System metrics looking good",
    "💡 Ready to assist you!",
    "🌟 All systems operational",
    "📋 Checking configurations...",
    "🔧 Optimizing performance...",
    "✨ Stream test complete!",
]

FIRST_STREAM_MESSAGES = [
    "[stream 1] Starting the first streamed response. ",
    "[stream 1] Created streams use thread placement by default. ",
    "[stream 1] The handler explicitly closes this stream before starting the next one.",
]

SECOND_STREAM_MESSAGES = [
    "[stream 2] This independent stream uses match_level placement. ",
    "[stream 2] In a chat this stays at the user's level; in a channel both streams stay in the post's thread. ",
    "[stream 2] The handler explicitly closes this stream too.",
]

PLACEMENT_STREAM_MESSAGES = [
    "first part. ",
]

STREAM_FINAL_MESSAGE = "Final part."

EXTENDED_MARKDOWN_MESSAGES = [
    "**Extended markdown stream** — rendering features plain markdown can't:\n\n",
    '- [x] Sent with `text_format="extendedmarkdown"`\n',
    "- [x] Task list items render as real checkboxes\n",
    "- [ ] ~~Under plain markdown these would be literal `[ ]` text~~\n",
    "- [x] Strikethrough renders too\n",
]


def should_run_multi_stream(text: str | None) -> bool:
    normalized = (text or "").lower().replace("-", " ")
    return "multi stream" in normalized


def should_run_extended_markdown(text: str | None) -> bool:
    normalized = (text or "").lower().replace("-", " ")
    return "extended markdown" in normalized or "extendedmarkdown" in normalized


def should_send_simple_card(text: str | None) -> bool:
    normalized = (text or "").lower().replace("-", " ")
    return "simple card" in normalized


def should_run_concurrent_streams(text: str | None) -> bool:
    normalized = (text or "").lower().replace("-", " ")
    return "concurrent streams" in normalized


def create_simple_card(title: str = "Simple Adaptive Card") -> AdaptiveCard:
    return AdaptiveCard(
        version="1.4",
        body=[
            TextBlock(text=title, weight="Bolder", size="Large", wrap=True),
            TextBlock(text="If you can see this card, basic Adaptive Card delivery is working.", wrap=True),
        ],
    )


@app.on_message
async def handle_message(ctx: ActivityContext[MessageActivity]):
    """Stream messages to the user on any message activity."""

    if should_send_simple_card(ctx.activity.text):
        sent_card = await ctx.send(
            MessageActivityInput(text="Sending a simple Adaptive Card.").add_card(create_simple_card())
        )
        logger.info("Sent simple adaptive card: %s", sent_card.id)
        return

    if should_run_concurrent_streams(ctx.activity.text):
        matching = ctx.stream.create(placement="match_level")
        ctx.stream.update("Default stream: preparing a response...")
        matching.update("Match-level child: preparing a response...")

        for message in PLACEMENT_STREAM_MESSAGES:
            await asyncio.sleep(1)
            ctx.stream.emit(f"Default stream: {message}")
            matching.emit(f"Match-level child: {message}")

        await asyncio.sleep(1)
        ctx.stream.emit(
            MessageActivityInput(text=STREAM_FINAL_MESSAGE).add_card(create_simple_card("Default stream card"))
        )
        matching.emit(
            MessageActivityInput(text=STREAM_FINAL_MESSAGE).add_card(create_simple_card("Match-level child card"))
        )
        # The default also closes automatically on normal return.
        # Created streams require explicit close.
        # Finals are spaced because the service can throttle simultaneous finalization in one conversation.
        try:
            await ctx.stream.close()
        finally:
            await asyncio.sleep(1)
            try:
                await matching.close()
            except Exception:
                logger.exception("Failed to close the match-level stream")
        return

    if should_run_multi_stream(ctx.activity.text):
        first = ctx.stream.create()
        first.update("Starting stream 1...")
        await asyncio.sleep(1)

        for message in FIRST_STREAM_MESSAGES:
            await asyncio.sleep(0.5)
            first.emit(message)

        card_message = MessageActivityInput(text="Adaptive Card emitted as part of stream 1.").add_card(
            create_simple_card()
        )
        first.emit(card_message)
        sent_message = await first.close()
        if sent_message:
            logger.info("Sent stream 1 final message with adaptive card: %s", sent_message.id)
        await asyncio.sleep(2)

        second = ctx.stream.create(placement="match_level")
        second.update("Starting stream 2...")
        await asyncio.sleep(1)

        for message in SECOND_STREAM_MESSAGES:
            await asyncio.sleep(0.5)
            second.emit(message)
        await second.close()
        return

    if should_run_extended_markdown(ctx.activity.text):
        ctx.stream.update("Starting the *extended* markdown stream...", "markdown")
        await asyncio.sleep(1)

        for message in EXTENDED_MARKDOWN_MESSAGES:
            await asyncio.sleep(0.5)
            ctx.stream.emit(MessageActivityInput(text=message).with_text_format("extendedmarkdown"))
        return

    ctx.stream.update("Stream starting...")
    await asyncio.sleep(1)

    # Stream messages with delays using ctx.stream.emit
    for message in STREAM_MESSAGES:
        await asyncio.sleep(random())
        ctx.stream.emit(message)

    # Add suggested actions to the final message
    ctx.stream.emit(
        MessageActivityInput()
        .add_card(create_simple_card())
        .with_suggested_actions(
            SuggestedActions(
                to=[ctx.activity.from_.id],
                actions=[
                    CardAction(type=CardActionType.IM_BACK, title="Run again", value="Run again"),
                    CardAction(type=CardActionType.IM_BACK, title="Show status", value="Show status"),
                    CardAction(type=CardActionType.IM_BACK, title="Help", value="Help"),
                ],
            )
        )
    )


if __name__ == "__main__":
    asyncio.run(app.start())
