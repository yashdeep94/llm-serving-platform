# `ui/` — the chat interface

React 19 + TypeScript + Vite + Tailwind v4. The gateway serves the **built**
output, so a change is not visible until `npm run build` has run.

```bash
npm install
npm run build        # also type-checks; the gateway serves dist/
npm run dev          # hot reload, expects the gateway on :8000
```

## Layout

```
src/components/   Chat        the whole conversation surface and its state
                  Composer    the message box, attachments, stop
                  Answer      markdown rendering, code blocks, copy
                  Diagram     mermaid, with pan, zoom and full screen
                  ArtifactPanel, ArtifactCard, ArtifactList   generated files
                  Ops         the operator console
                  AuthDialog, Notice, QuotaMeter, Sidebar
src/lib/          stream.ts   the SSE client
                  sessions.ts conversation persistence
                  chats.ts    multi-conversation storage
                  auth.ts     the one place a token becomes a header
                  capabilities.ts, clipboard.ts, download.ts,
                  overlay.ts, types.ts
src/index.css     design tokens, typography, motion
```

## Two decisions worth knowing before you change things

**The SSE client is hand-rolled over `fetch`.** `EventSource` is GET-only and
cannot send an `Authorization` header or be aborted cleanly, and this app needs
both. `stream.ts` reads a `ReadableStream` and parses the events itself.

**Streaming state is derived, not stored.** Whether the UI is streaming comes
from the messages themselves, and each conversation owns its own
`AbortController`. Two conversations can run at once without one stopping the
other.

More on how this fits the rest: [../../ARCHITECTURE.md](../../ARCHITECTURE.md).
