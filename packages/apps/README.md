# Microsoft Teams Apps Framework

<p>
    <a href="https://pypi.org/project/microsoft-teams-apps" target="_blank">
        <img src="https://img.shields.io/pypi/v/microsoft-teams-apps" />
    </a>
    <a href="https://pypi.org/project/microsoft-teams-apps" target="_blank">
        <img src="https://img.shields.io/pypi/dw/microsoft-teams-apps" />
    </a>
</p>

High-level framework for building Microsoft Teams applications.
Handles activity routing, authentication, and provides Microsoft Graph integration.

<a href="https://microsoft.github.io/teams-sdk" target="_blank">
    <img src="https://img.shields.io/badge/📖 Getting Started-blue?style=for-the-badge" />
</a>

## Features

- **Activity Routing**: Decorator-based routing for different activity types
- **OAuth Integration**: Built-in OAuth flow handling for user authentication
- **Microsoft Graph Integration**: Type-safe Graph client access via `user_graph` and `app_graph` properties
- **Plugin System**: Extensible plugin architecture for adding functionality

## Basic Usage

```python
from microsoft_teams.apps import App, ActivityContext
from microsoft_teams.api import MessageActivity

app = App()

@app.on_message
async def handle_message(ctx: ActivityContext[MessageActivity]):
    await ctx.send(f"You said: {ctx.activity.text}")

# Start the app
await app.start()
```

## Handling membership updates

`@app.on_members_added` and `@app.on_members_removed` match nonempty member
lists, even in a personal or group chat without a `channelData.eventType`.
The list can include the bot itself. To welcome only other members, compare
their IDs with the activity recipient's ID.

```python
from microsoft_teams.api import ConversationUpdateActivity
from microsoft_teams.apps import ActivityContext, App

app = App()

@app.on_members_added
async def welcome(ctx: ActivityContext[ConversationUpdateActivity]) -> None:
    members = ctx.activity.members_added or []
    if any(member.id != ctx.activity.recipient.id for member in members):
        await ctx.send("Welcome!")
    await ctx.next()
```

A single update can match multiple handlers. For example, an update with
`membersAdded` and the event type `channelMemberAdded` also matches
`@app.on_channel_member_added` and `@app.on_conversation_update`.
Handlers run in registration order. Call `await ctx.next()` to continue to
the next match. Returning without that call stops the chain, even when a
more specific handler also matches.

## Unauthenticated Requests

For local development only, JWT validation can be disabled explicitly:

```python
app = App(dangerously_allow_unauthenticated_requests=True)
```

It can also be enabled with the `DANGEROUSLY_ALLOW_UNAUTHENTICATED_REQUESTS=true` environment variable.
The previous `skip_auth` option is deprecated and remains supported for compatibility.

## OAuth and Graph Integration

```python
@app.on_message
async def handle_message(ctx: ActivityContext[MessageActivity]):
    if ctx.is_signed_in:
        try:
            # Access user's Graph data
            me = await ctx.user_graph.me.get()
            await ctx.send(f"Hello {me.display_name}!")
        except (ValueError, RuntimeError, ImportError) as e:
            await ctx.send(f"Graph access failed: {e}")
    else:
        # Prompt user to sign in
        await ctx.sign_in()
```

## Optional Graph Dependencies

Microsoft Graph functionality requires additional dependencies:

```bash
pip install microsoft-teams-apps[graph]
```

Or if using uv:

```bash
uv add microsoft-teams-apps[graph]
```

If Graph dependencies are not installed, `user_graph` and `app_graph` will raise an `ImportError` when accessed. If the user is not signed in or tokens are unavailable, they will raise `ValueError`.
