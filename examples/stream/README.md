# Stream Test App

A test application that demonstrates streaming functionality.

- Send any message for the normal single-stream demo with a final Adaptive Card and suggested actions.
- Send `simple-card` to send a minimal Adaptive Card outside the streaming flow.
- Send `extended-markdown` to stream a message where every chunk sets `text_format="extendedmarkdown"` — task-list checkboxes and strikethrough render as they stream, which plain markdown can't do. The leading informative update uses the new `stream.update(text, "markdown")` overload.
- Send `multi-stream` to create two independent responses in sequence: the first uses default thread placement and includes a final Adaptive Card; the second uses `match_level`. Both are explicitly closed.
- Send `concurrent-streams` to run the default stream and a created `match_level` stream together, explicitly closing both before the handler returns.

In channels, both placements stay in the inbound post's thread. In a chat, `match_level` stays at the incoming message's level.

## Running

```bash
python src/main.py
```
