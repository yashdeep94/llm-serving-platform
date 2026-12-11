# Research — State: Cache, Budget, Queue, History, Stream Buffer, Metering

Prices us-east-1, pulled **2026-12-09** from the **AWS Price List bulk API** and the
calculator metered-unit maps — machine-readable, not rendered pricing pages. Doc claims cite
official docs. **[unverified]** marks blog or memory-only claims.

⚠️ *Cost basis corrected 2026-12-09: the real sustainable rate is **~0.07-0.15 req/s**, not 2
(`../05_what-to-build.md` §3e), so a 30-minute window is **~130-270 requests**, not 3,600. Every
conclusion in this file gets **stronger** — the storage tier is ~20x cheaper than modelled and was
already effectively free. The figures below are left as a deliberate worst case.*

Cost basis: 30-minute window at 2 req/s = **3,600 requests**; 14,400 writes + 7,200 reads of
control plane; a stream buffer at ~100 chunk flushes per request = **360,000 writes**.

---

## 1. ⭐ The headline: one DynamoDB table does all five jobs

A single on-demand table with a `pk` prefix convention covers **cache, token budget, history,
stream buffer and metering**.

> **$0 idle · nothing to pause or destroy · survives task restarts · conditional writes give
> quota correctness · and the DynamoDB VPC gateway endpoint is free** — AWS: *"There is no
> additional charge for using gateway endpoints."* S3 and DynamoDB are the two free ones.
>
> **Everything else on this axis is a *second* store that has to justify itself.**

| Store | idle (alive) | 30-min demo | latency | survives restart |
|---|---|---|---|---|
| **DynamoDB on-demand** | ~$0 (storage $0.25/GB-mo) | **$0.010** control plane · +$0.225 as stream buffer | single-digit ms *(official)* | **yes** |
| Aurora Serverless v2, min 0 ACU | storage only, ~$0.10–0.50/mo | ~$0.03–0.06 | 1–5 ms warm **[est]**; **15 s resume** | yes |
| RDS Postgres db.t4g.micro | **$14/mo** | $0.0096 | 1–5 ms **[est]** | yes |
| ElastiCache Serverless Valkey | **$6.13/mo** (100 MB floor) | ~$0.007 | sub-ms to low-ms in-VPC **[est]** | **no** — docs say *"Durability: Not supported"* |
| MemoryDB t4g.small Valkey | **$24.53/mo** | $0.0168 | µs read / single-digit ms write *(official)* | yes |
| S3 | ~$0 | $0.018 metering · **$1.80** as stream buffer | 20–60 ms **[est]** | yes |
| EFS | $0.30/GB-mo, One Zone $0.16 | <$0.01 | sub-ms read *(official)* | yes |
| in-process dict | $0 | $0 | sub-µs | **no** |

Verified rates: DynamoDB write $0.625/M, read $0.125/M, Streams reads $0.20/M · ElastiCache
Serverless **Valkey $0.084/GB-hr + $0.0023/M ECPU** vs **Redis OSS/Memcached $0.125/GB-hr with a
1 GB floor** · RDS db.t4g.micro **$0.016/hr** + gp3 $0.115/GB-mo, 20 GiB minimum · MemoryDB
t4g.small Valkey **$0.0336/hr** · S3 PUT $5.00/M, GET $0.40/M · EFS Standard $0.30, One Zone
$0.16/GB-mo · **SQS $0.40/M, 1M/mo free; fair queues $0.10/M**.

> ⚠ **Two pricing conflicts resolved.** The MemoryDB page contradicts itself (r6g.xlarge at both
> $0.432 and $0.617) — those are the **Valkey rate vs the Redis rate** for the same node; don't
> quote the page's examples. And the calculator's *"Aurora PostgreSQL Serverless $0.06/ACU-hr"*
> is **v1**, not the v2 $0.12 in our cost model. Don't let the two collide.

## 2. ❌ Two correctness traps I would have written into the report

### Trap 1 — DynamoDB TTL does not expire a cache

AWS: *"DynamoDB automatically deletes expired items **within a few days** of their expiration
time"* and items *"might be deleted by the system at any time."*

> **An expired cache entry is still returned by `GetItem`/`Query`.** TTL is a **storage-cost
> mechanism, not a cache-eviction mechanism.** You must compare the expiry attribute in the
> application; AWS says so explicitly — *"use filter expressions to remove expired items from
> Scan and Query results."*
>
> **If the report says "TTL expires the cache," a reviewer will catch it.** The upside: TTL
> deletes **consume no write capacity**.

### Trap 2 — `Last-Event-ID` does not survive a page reload

Per the SSE spec, the last-event-id belongs to the **`EventSource` object**, and is sent only on
that object's *automatic* reconnect. **A full page reload destroys the object; the new one sends
no `Last-Event-ID` header.**

> This folder cited `Last-Event-ID` as the resume mechanism. **It covers a dropped connection, not
> a reload** — and the reload is the case users actually hit. The fix is a **server-generated
> stream id returned at POST time**, kept in `localStorage`/the URL, or looked up as "the active
> stream for this conversation."

## 3. Atomicity — who can do a race-free decrement

**DynamoDB — the clean answer.**

```
UpdateItem  Key: {pk: "budget#user123"}
  UpdateExpression:   "SET remaining = remaining - :n"
  ConditionExpression: "attribute_exists(pk) AND remaining >= :n"
  ReturnValuesOnConditionCheckFailure: ALL_OLD
```

A linearizable single-item read-modify-write: no lock, no transaction. AWS: conditional writes
*"check their conditions against the most recently updated version of the item."*

> ⚠ **The bare counter is not idempotent.** AWS says so, and warns it *"would not be appropriate
> where overcounting or undercounting can't be tolerated."* **A retry after a network timeout
> double-decrements.** The condition above fixes it (a conditional write *is* idempotent when the
> check is on the attribute being updated); `TransactWriteItems` + `ClientRequestToken` gives a
> 10-minute idempotency window.
>
> ⚠ **Never decide a quota from a `GetItem`** — the default read is eventually consistent. Decide
> from the conditional `UpdateItem` result.
>
> A *failed* conditional write still consumes write capacity, so an attacker hammering a zeroed
> budget still costs money.

**Valkey/Redis — correct, but with a hole worth naming.** `DECRBY` is atomic; Lua `EVAL` runs
atomically. ⚠ On **ElastiCache Serverless**: every script must declare ≥1 key, all keys must hash
to the **same slot** (use `{user123}:budget`), 5-second script limit, **`FUNCTION`/`FCALL`
restricted** (use `EVAL`/`EVALSHA`), `MULTI/EXEC` same-slot only, and **`WAIT` is restricted** —
so you cannot wait for a replication ack. Combine that with *"Durability: Not supported"* and
**an unlucky failover can lose recent decrements.**

> **That hole is the strongest reason to put the budget in DynamoDB rather than Valkey**, and
> naming it is exam-grade reasoning.

**Postgres — correct, one statement.** `UPDATE budgets SET remaining = remaining - $1 WHERE
user_id = $2 AND remaining >= $1 RETURNING remaining;` Under READ COMMITTED a concurrent updater
blocks on the row lock and **re-evaluates the WHERE against the updated row**; zero rows = rejected.

**S3 — yes, surprisingly.** Conditional writes via `If-None-Match` and **ETag `If-Match`** give a
correct compare-and-swap. No extra charge, but two round trips at 20–60 ms, and you pay for the 412s.

**In-process dict — atomic within one process, and completely wrong across tasks.**

> ⚠ **N gateway tasks = each user gets N× their quota.** That is precisely the exploit the design
> is meant to prevent, and **no amount of care in the Python fixes it — the state has to leave the
> process.**

## 4. The resumable stream, and what `resumable-stream` actually does

**It is pub/sub, not a durable log.** The first call for a `streamId` becomes the **producer**,
which runs to completion regardless of the reader. A later call **publishes a request** on the
stream's channel; the producer responds by **publishing its entire buffer so far**, then keeps
publishing.

> ⚠ **The buffer lives in the producer's memory, not in Redis.** Redis is the message bus.
> **So it survives a browser reload but NOT the producing task dying** — the partial answer is
> gone. Our requirement is the reload case, so it covers us; **just don't claim restart-safety.**
>
> ⚠ On ElastiCache Serverless, note the subscriber output-buffer limits — clients exceeding
> **32 MiB, or 8 MiB for 60 s, are disconnected** — and this design **republishes the whole
> backlog as one message**, exactly the shape that trips it on a long generation.
>
> ⚠ Documented incompatibility with `stop()` — the AI SDK docs say don't use `resume: true` if you
> need abort **[docs, not AWS]**. **That collides with our Stop button**, which `09_the-ui.md` §2
> calls the most important feature in the project.

**One simplification we get free from our deployment model:** Vercel's package needs Next.js
`after()`/`waitUntil` because serverless functions freeze. **On a long-lived Fargate task a plain
`asyncio.create_task` is enough.**

**Redis is not required.** A DynamoDB buffer (`pk="stream#<id>"`, `sk=seq`, flush every
100–250 ms, TTL 1 h, resume by `Query(seq > :last, ConsistentRead)` then poll at 150–300 ms) costs
**$0.225 for the whole demo** and is **durable — the partial answer survives the task dying.**
Elect a single producer race-free with `PutItem` + `attribute_not_exists(pk)`.

⚠ **DynamoDB cannot push**, and **Streams is not a substitute** — it is a shard-based change log
read via `GetRecords`, built for Lambda triggers. Do not tail it from the web tier.

> **Recommendation: in-process buffer as the fast path + DynamoDB mirror for durability + ALB
> duration-based stickiness** so a reload lands back on the owning task. No Redis, no second
> store, and a better restart story than the Vercel design.

AWS-native push without Redis, if ever wanted: **AppSync Events** at $1.00/M operations +
$0.08/M connection-minutes, **no minimum and no idle charge** — 360,000 chunks ≈ $0.36. Or IoT
Core MQTT. Both add a protocol to the browser; not worth it for 30 minutes, but they are the
honest answer to *"is Redis required for push on AWS?"* — **it is not.**

## 5. SQS versus an in-process queue

**SQS is the wrong primary mechanism, for the reason that matters: the request must return a
streaming response to the original caller.**

1. **No return path.** One-way handoff — you would still need a second channel to get tokens back,
   i.e. rebuild the resumable-stream problem *and* add a queue.
2. **No bounded-queue semantics**, which is the entire point. SQS has no max depth and no
   "reject when full". `asyncio.Queue(maxsize=K)` gives exact instant backpressure:
   `put_nowait` raises `QueueFull` → **429 + Retry-After**. *That is admission control.*
3. ⚠ **At-least-once + visibility timeout is actively harmful.** A slow CPU generation gets
   redelivered and **you generate the same answer twice, burning the CPU you were protecting.**
4. Latency: a round trip each way, long polling up to 20 s.
5. Cost is not the argument — $0.40/M with 1M/month free.

**Where SQS is genuinely right, and worth a paragraph rather than a dismissal:**

- an **async job model** (submit → `202` + job id → client streams from the buffer) — which pairs
  naturally with the DynamoDB stream buffer, because **the buffer is the return path already built**
- **the autoscaling signal.** `ApproximateNumberOfMessagesVisible` → backlog-per-task is a real
  scaling metric; **an asyncio queue gives you nothing to scale on**
- **SQS fair queues** (July 2025, **$0.10/M**): set `MessageGroupId` on a standard queue for
  per-tenant fairness against noisy neighbours, plus an `ApproximateNumberOfNoisyGroups` metric,
  **with no consumer code change**. A citable AWS feature for a per-user fairness story.

> **Design: `asyncio.Semaphore`/`Queue(maxsize=K)` per gateway task, sized to `--parallel N`.
> Keep in-flight strictly ≤ N so llama.cpp's internal queue stays empty and *ours* is
> authoritative.** Expose llama-server's `/slots` and `/metrics` as evidence.

> ### ⚠ The unknown this depends on
> **llama-server's README documents no queue bound and no rejection path.** It does not say what
> happens when all slots are busy. Reports suggest requests **queue and hang** rather than 503
> **[unverified — the "server busy" 503 in search results is Ollama's, not llama.cpp's]**.
>
> **Working assumption: it queues silently.** If we do not bound admission at the gateway,
> requests pile up *inside* llama.cpp where we can neither see nor control them. **Ten minutes
> with `curl` against our own container settles it.**

## 6. Services not previously considered

- **EFS One Zone ($0.16/GB-mo) for the GGUF weights — ~$0.24/month.** Not one of the six jobs, but
  **the one place EFS clearly earns its keep**: a ~1.5 GB model baked into the image makes a large
  ECR image and a slow cold start on *every* task start; on EFS the task mounts it. See
  `10_cold-start.md` §2, where the published evidence was contradictory.
- **CloudWatch Logs + EMF** for metering — queryable logs *and* metrics with no dashboard code.
- **AppSync Events** / **IoT Core MQTT** — real push without Redis.
- **ALB duration-based stickiness** — free, and it is what makes an in-process stream buffer
  defensible with more than one task. It does **nothing** for the quota problem.
- **Aurora DSQL** if SQL *and* scale-to-zero are ever both required: $8/M DPU, $0.33/GiB-mo, free
  tier 100,000 DPU + 1 GiB/mo, **idle clusters incur no DPU charges** — a better idle story than
  Aurora Serverless v2 (no 15 s resume, no 5-minute pause delay). Costs: OCC retries on the
  counter, **billed for aborted transactions**. ⚠ `SELECT … FOR UPDATE` support **unverified**.
- **Not DAX** — 1-node minimum, always on, pointless at our arrival rate (~0.1 req/s; see the note at the top).

## 7. When the in-process dict is right, and when it is a bug

**Right:** exactly one gateway task *(a legitimate choice for a 30-minute demo — **state it as an
explicit trade-off**, don't let it be an accident)* · per-connection state that dies with the
connection · a small L1 in front of the shared cache.

**Wrong:** the token budget with N>1 tasks (N× quota) · anything that must outlive a restart or a
deploy · anything a *second* task must read — a reload the ALB round-robins elsewhere finds no stream.

---

## Flagged unverified

llama-server queues rather than rejects when slots are busy *(not in the README; the 503 text
circulating is Ollama's)* · EFS write latency and NFSv4 byte-range locking · CloudWatch Logs
$0.50/GB · API Gateway WebSocket rates · Aurora DSQL `SELECT FOR UPDATE` · Aurora/RDS/MemoryDB
CDK create-and-destroy durations · ALB stickiness cookie duration · all `[est]` latencies —
**nothing here was measured.**
