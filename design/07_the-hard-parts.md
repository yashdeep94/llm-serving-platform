# 07 — The Five Features That Look Trivial and Are Not

Most of the class will draw a box labelled "chat" and move on. These five are where the design
either holds together or does not, and four of the five are **data-model decisions that are
expensive to change later** — which is why they are settled before Tuesday.

---

## 1. A conversation is a DAG, not a list

**Open the real Claude UI and the list model dies immediately.** Edit any message and the old
replies do not vanish — a `< 2/3 >` selector appears. Hit regenerate and the same thing happens.

So the model is:

```
messages(id, conversation_id, parent_id, role, content, created_at)
conversations(id, owner_id, title, current_leaf_id, ...)
```

- a **tree** (each message has one parent; the whole conversation is a DAG rooted at the first
  message)
- **`current_leaf_id` on the conversation** is what the UI shows — the active branch is the path
  from the root to that leaf
- edit = **insert a sibling** under the same parent, then move `current_leaf_id`
- regenerate = **insert a sibling assistant message** under the same user message
- nothing is ever updated in place, and nothing is deleted

**Why this is decided now:** retro-fitting a tree onto a list is a data migration plus a rewrite of
every read path. It is the single most expensive thing to get wrong.

**Nice consequences, worth mentioning in the report:**
- the message table is **append-only**, so it is an immutable log — the same shape as week 8's
  "the log is immutable and the inbox is derived" (note 43)
- **context assembly is `root → current_leaf`**, which is one indexed walk, not a scan
- branches make the audit story trivial: nothing is mutated, so nothing is lost

**The cost:** reads are a path walk, not a range scan. Mitigation: cache the materialised path per
leaf (invalidated whenever `current_leaf_id` moves), which is week 6's cache-aside (note 27) applied
to a derived value rather than a row.

---

## 2. Generation must outlive the HTTP connection

**The naive design:** browser opens an SSE connection, the server generates into it, done. **This
breaks on a laptop lid closing, a tunnel entering a dead zone, or any deploy** — and the user loses
a response that may have cost thirty seconds of GPU time.

**The fix: the generation is a server-side job writing to a durable, ordered channel. The HTTP
connection is just one reader of it.**

- every emitted chunk carries a **monotonic sequence number**
- the client reattaches with the last sequence number it saw, and the server replays from `seq + 1`
- generation **keeps running regardless** of whether anyone is attached
- if the client never returns, the completed message is still in the database on reload

> ### ❌ Correction — `Last-Event-ID` does not cover the case we care about
> An earlier version of this file said the client reconnects with the **SSE `Last-Event-ID`
> header**. Per the spec the last-event-id belongs to the **`EventSource` object**, and is sent
> only on that object's *automatic* reconnect. **A full page reload destroys the object, and the
> new one sends no `Last-Event-ID`.**
>
> It covers a dropped connection. **It does not cover a reload — which is the case users actually
> hit.** The fix is a **server-generated stream id returned at POST time**, held in `localStorage`
> or the URL, or looked up as *"the active stream for this conversation."*

The channel can be a Redis stream — but it does not have to be. `research/state-and-storage.md` §4
shows a DynamoDB buffer (`pk="stream#id"`, `sk=seq`, TTL 1 h) at **$0.225 for the whole demo**,
with a better property: **the partial answer survives the task dying**, which the Redis design
does not.

**This also covers `research/serving-mechanics` §3's preemption:** a server-side preemption looks to the client exactly like
a brief gap in a stream it is already prepared to resume.

**The rule to state:** *the HTTP connection is a view onto a generation; it never owns one.*

---

## 3. Context-window policy is a Strategy, and every option is a lie of some kind

The conversation eventually exceeds the window. Something must be dropped, and **every policy
loses information** — the honest framing is *which loss is acceptable*, not *which policy is
correct*.

| Policy | Keeps | Loses | Cost |
|---|---|---|---|
| **truncate oldest** | recency | the beginning — often where the task was defined | free |
| **sliding window + pinned system prompt** | recency and instructions | the middle | free |
| **summarise the dropped prefix** | the gist of everything | detail, and it can hallucinate | an extra inference call |
| **retrieve relevant turns (RAG over the conversation)** | whatever matched | whatever did not | an index, and retrieval latency |

This is week 1's **Strategy** pattern (note 3) in its purest form: interchangeable algorithms behind
one interface, selected at runtime, swappable per plan tier.

**The interaction with prefix caching, which almost nobody will notice:** truncating the *oldest*
turns changes the prompt **prefix**, which **invalidates the prefix cache** and forces a full
re-prefill. A policy that keeps a stable prefix and drops from the middle preserves the cache. **The
cheap-looking policy is the expensive one**, and that sentence alone is worth saying out loud in the
interview.

---

## 4. Share links are capability URLs

"Share this conversation" produces a long unguessable URL that works without logging in. That is a
**capability URL**: possession of the string is the authorisation.

Decisions that follow:
- **snapshot or live?** A snapshot — the link freezes the branch as it was at share time. A live link
  leaks every subsequent message the owner sends, which is a privacy bug waiting to happen.
- **revocation must exist**, which means the token is a row with a state, not a signed blob.
  A self-contained JWT (week 10, note 57) **cannot be revoked**, which disqualifies it here — a good
  example of correctly *rejecting* a course technique.
- **`Referer` leakage**: a capability URL in the address bar leaks to any site linked from the
  page. Mitigate with `Referrer-Policy: no-referrer` (week 7 header work, note 35).
- **no CDN caching of shared content** without the token in the cache key — week 7's note 37
  lesson, where too little in the key is *silent*, and here it would silently serve one user's
  private conversation to another.

---

## 5. Everything after the answer is a fan-out

When a message completes, several things must happen and **the user is not waiting for any of them**:
generate a title if it is the first exchange, meter usage, index for search, run moderation, emit
analytics.

One `message.completed` event, several independent subscribers — week 5's fan-out (note 22),
with each subscriber owning its DLQ and its idempotency.

**The one that is not like the others:** usage metering. If quota enforcement reads an eventually
consistent counter, a user can exceed quota during the lag window. So **quota is decremented
synchronously on the chat path** (an atomic counter — week 6's note 26 atomic-write patterns), and
the event stream does **billing reconciliation** only. Calling that distinction out is the
difference between citing eventual consistency and understanding it.

**Title generation has a nice property**: it is itself an inference call, but a low-priority one, so
it goes in the *same* queue at the *lowest* tier. Background work consuming leftover inference
capacity is exactly what the tiered queue in `archive/04_design-axes` is for.
