# 03 — Architecture Style: Monolith, Microservices, or Event-Driven?

**The short answer: the question is wrong, and saying why is worth marks.**

"Pick a style" assumes one style governs the whole system. The course does not support that. Week 3
built a monolith, week 4 split it, week 5 made the split asynchronous — and the lesson at each step
was that the *seam* was the real decision, not the label.

So: **derive the boundaries from where the scale and failure characteristics differ**, then name
whatever falls out.

---

## 1. The three styles, honestly assessed

### Monolith — one service, one database

| For | Against |
|---|---|
| no network between components (week 4's eight fallacies all vanish) | **one deploy unit** — shipping a prompt-template change restarts the component holding every open SSE stream |
| transactions are real transactions, no saga needed (week 11) | **one scaling unit** — can't scale title-generation separately from chat |
| week 4 measured it: monolith deploy ≈ 20 min vs microservice ≈ 107 s | an inference OOM takes the login page with it |

The deploy objection is fatal here in a way it was not in week 3, because **this system holds
long-lived connections.** A chat stream can run for minutes. A rolling restart that is merely
annoying for a request/response API drops in-flight generations.

### Full microservices — service per bounded context, database per service

| For | Against |
|---|---|
| independent scaling and deploys, real blast-radius isolation | week 4 measured the cost: two ALBs, X-Ray sidecars, more deploy bugs |
| matches week 6's polyglot persistence (Postgres for messages, Redis for sessions, OpenSearch for search) | **every read of a conversation becomes a fan-out**, and the context assembler is on the critical path for time-to-first-token |
| | distributed transactions → sagas (week 11) for something a single transaction did for free |

The context assembler must gather conversation history, system prompt and any retrieved documents
**before the first token can be produced.** Each network hop it makes is added directly to TTFT —
the headline metric. Shredding that path across services is paying the microservice tax precisely
where the user feels it.

### Event-driven — components publish, components subscribe

| For | Against |
|---|---|
| perfect for everything *after* the response: title generation, usage metering, moderation, search indexing, analytics | **a chat is request/response from the user's point of view** — they are waiting |
| the queue in front of inference is literally Command (week 5, note 19) | week 5's lesson: the failure mode is *silence*, which is terrible for a user staring at a cursor |
| each consumer scales and fails on its own | ordering is not free |

Event-driven is right for the **tail**, wrong for the **head**.

---

## 2. The derived answer — three pieces, for three different reasons

> **Nothing here was chosen from a menu. Each boundary exists because the two sides have different
> scale characteristics, different failure modes, or both.**

### Piece 1 — The chat service (synchronous, modular monolith)

Auth, conversations, messages, context assembly, stream delivery. One deployable, clean internal
module boundaries, one Postgres.

**Why monolithic here:** context assembly is on the TTFT path and must not fan out. These modules
all scale with *user count*, which is the same axis, and they share one transactional store, so
week 11's saga machinery stays unnecessary.

**Why "modular":** the module seams are where it splits later if a piece outgrows the rest — the
week-4 lesson that the seam was already there before the split.

### Piece 2 — Inference workers behind a queue (asynchronous, scales on its own axis)

**Why separate:** this is the only component whose capacity is **fixed and physical** (`02`). It
scales on *GPU memory*, an axis unrelated to user count. It has a failure mode — preemption,
OOM — that nothing else has. It needs **admission control**, which means a queue, which means it
cannot be a function call.

This is the **Bulkhead**: inference saturation must not stop a user from reading old conversations.
Week 4's measured blast radius is the evidence for why this boundary is drawn.

### Piece 3 — Async consumers off an event stream (event-driven)

Title generation, usage metering, search indexing, moderation, analytics.

**Why event-driven:** none of these are on the user's wait. Every one is week 5's fan-out —
one `message.completed` event, several independent subscribers, each with its own DLQ and
idempotency, each scaling and failing alone.

```
browser ──HTTPS──> chat service ──enqueue──> [queue] ──> inference workers
   ^                    |                                      |
   |                    |                                      v
   └───SSE stream───────┴────────── stream channel <───── token stream
                        |
                        └──publish──> [event stream] ──> title / metering /
                                                          indexing / moderation
```

---

## 3. The line to use when challenged

> *"The chat path is synchronous because the user is waiting, so it is a modular monolith to keep
> hops off the time-to-first-token path. Inference is behind a queue because its capacity is
> physically fixed and needs admission control. Everything after the response is event-driven
> because nobody is waiting for it. Three styles, three reasons, and each boundary is where the
> scaling axis changes."*

That answers "which architecture did you pick" with an argument rather than a label — and it cites
measurements from weeks 4 and 5 rather than opinion.

---

## 4. What this costs, stated honestly

- The chat service is still a single deploy unit; a bad deploy affects all chat traffic. Mitigated
  by `05`'s durable stream channel (a client reconnects and resumes rather than losing the
  generation), not eliminated.
- Three runtime topologies means three sets of operational knowledge.
- The event stream introduces eventual consistency on titles, usage counters and search
  (week 6, note 25). A title appearing a second late is acceptable; **usage metering being eventually
  consistent is not** if quota enforcement depends on it — so quota is checked against a
  synchronously-updated counter and the event stream only does billing reconciliation. That
  distinction belongs in the report.
