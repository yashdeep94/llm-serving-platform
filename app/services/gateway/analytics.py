"""Usage analytics: the event-driven variant of the bake-off, and the local
stand-in for the production pipeline.

TWO QUESTIONS THAT LOOK LIKE ONE
--------------------------------
"How is the system doing right now?" and "what happened last month?" get
answered by different machinery, and conflating them is how people end up
paying OpenSearch prices for data nobody queries.

  OPERATIONAL   p50, p95, shed rate, KV cache occupancy. Low cardinality,
                needed within seconds, alarmed on. That is CloudWatch, and it
                already exists in main.py -- emit_metrics, not this file.

  ANALYTICAL    who used what, which prompts cost the most, how often the
                limiter fires per account, what a cohort did over six weeks.
                High cardinality, historical, queried occasionally, never
                alarmed on. That is this file.

Routing the second kind into CloudWatch metrics would need a dimension per
user and cost more than the GPU. Routing the first kind into an S3 lake would
mean finding out about an outage at the next Athena query. So: two paths.

WHAT THIS MAPS TO IN PRODUCTION
-------------------------------
Locally the transport is a Redis Stream, because Valkey is already here and a
stream is the one Redis structure with consumer groups, acknowledgement and
replay -- the same three properties the managed services are bought for.

    StreamSink  -> EventBridge (fire and forget, at-least-once, no ordering)
                   or Kinesis Data Streams (ordered, replayable, sharded)
    worker      -> a Firehose delivery stream, or a Lambda on the bus
    the lake    -> S3 in Parquet, queried with Athena

The code under test is the same shape either way: the request path appends an
event and moves on, and something else is responsible for durability.

WHY THE REQUEST PATH MUST NOT CARE
----------------------------------
An analytics event is worth strictly less than the response it describes.
Every sink here therefore has the same two rules:

  1. Never block the response. Emission is scheduled, not awaited.
  2. Never fail the response. Every error is swallowed and counted.

A dropped event costs a row in a report. A blocked event costs a user their
answer. That asymmetry is the whole design, and it is why `emit` returns None
and has no error path a caller could accidentally handle.
"""
import asyncio
import hashlib
import hmac
import json
import os
import time
from typing import Optional

ANALYTICS_MODE = os.environ.get("ANALYTICS_MODE", "log").strip().lower()
ANALYTICS_STREAM = os.environ.get("ANALYTICS_STREAM", "events:usage")
# Trim on every Nth append rather than every one. MAXLEN with `approximate`
# is cheap, but it is not free, and the stream only has to be bounded, not
# bounded to the exact byte.
ANALYTICS_MAXLEN = int(os.environ.get("ANALYTICS_MAXLEN", "100000"))


class AnalyticsSink:
    """Strategy. Where usage events go, if anywhere."""

    name = "base"
    #: Events the sink accepted but could not deliver. Exposed on /debug so a
    #: silent pipeline is visible rather than merely quiet.
    dropped = 0

    def emit(self, event: dict) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        return None


class NoopSink(AnalyticsSink):
    """Null Object. ANALYTICS_MODE=off.

    Not a special case anywhere else: main.py holds a sink and calls emit on
    it unconditionally, so turning analytics off is a different object rather
    than an `if` at every call site."""

    name = "off"

    def emit(self, event: dict) -> None:
        return None


class LogSink(AnalyticsSink):
    """Structured JSON on stdout, which in production means CloudWatch Logs.

    The honest baseline, and genuinely sufficient at low volume: the container
    already writes logs, Logs Insights can query them, and there is no new
    infrastructure to own or pay for.

    It stops being sufficient on price. CloudWatch Logs ingest is $0.50/GB
    against Firehose's $0.029/GB -- about seventeen times -- so this is the
    right answer until the event volume makes it the wrong one, and the
    crossover is a number you can compute rather than a matter of taste.
    """

    name = "log"

    def emit(self, event: dict) -> None:
        try:
            print(json.dumps({**event, "component": "analytics"}), flush=True)
        except Exception:
            type(self).dropped += 1


class StreamSink(AnalyticsSink):
    """Append to a Redis Stream; a worker drains it. The event-driven variant.

    FIRE AND FORGET, DELIBERATELY. `emit` schedules the append on the event
    loop and returns immediately, so the request path pays a task creation
    and nothing else -- not the round trip, not the serialisation, not a
    retry. Awaiting the XADD would put Valkey's latency in front of every
    response in exchange for durability that an analytics row does not
    justify.

    WHAT THAT COSTS, SAID OUT LOUD: events can be lost. A task scheduled when
    the process is shutting down may never run, and a burst can be dropped by
    the bound below. This is at-MOST-once from the producer's side, and
    at-least-once only once the event has reached the stream. If an event had
    to survive -- a billing record, say -- it would have to be written inside
    the request's own transaction, and the request would have to fail when it
    could not be. Usage analytics is not that.
    """

    name = "stream"

    def __init__(self, redis, stream: str = ANALYTICS_STREAM,
                 maxlen: int = ANALYTICS_MAXLEN):
        self.redis = redis
        self.stream = stream
        self.maxlen = maxlen
        self._pending: set = set()

    def emit(self, event: dict) -> None:
        if self.redis is None:
            type(self).dropped += 1
            return
        try:
            task = asyncio.create_task(self._append(event))
        except RuntimeError:
            # No running loop -- emitted from a thread or during shutdown.
            type(self).dropped += 1
            return
        # Hold a reference. asyncio keeps only a weak one, so a task nobody
        # holds can be garbage collected mid-flight; the discard callback is
        # what makes this a bounded set rather than a leak.
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _append(self, event: dict) -> None:
        try:
            await self.redis.xadd(
                self.stream,
                {"payload": json.dumps(event)},
                maxlen=self.maxlen,
                approximate=True,
            )
        except Exception:
            type(self).dropped += 1

    async def close(self) -> None:
        # Give whatever is in flight a moment to land. Bounded, because a
        # shutdown that waits on analytics is a shutdown that hangs.
        if self._pending:
            await asyncio.wait(set(self._pending), timeout=2.0)


def make_sink(mode: str, redis) -> AnalyticsSink:
    """Simple Factory, matching make_verifier and make_rate_limiter.

    Falls back to LogSink rather than raising when `stream` is asked for
    without Valkey: analytics is not worth refusing to boot over, and the log
    path still captures the events.
    """
    mode = (mode or "log").strip().lower()
    if mode == "off":
        return NoopSink()
    if mode == "stream":
        return LogSink() if redis is None else StreamSink(redis)
    return LogSink()


# CHANGED. This used to be `"%08x" % (abs(hash(owner)) & 0xFFFFFFFF)`, which
# was wrong in a way that still produced believable rows. Python salts str
# hashing per interpreter unless PYTHONHASHSEED is set, so the SAME owner got
# a DIFFERENT pseudonym in every gateway task and after every restart. With
# two tasks behind an ALB that is two pseudonyms for one person in the same
# hour, and the one thing the field exists for -- "count sessions, compare
# them" -- is exactly what it could not do. Verified: three fresh
# interpreters gave bb0d04d3, 3ed4bc75 and 2f5b3a6e for one input.
#
# HMAC rather than a bare digest: the owner space is guessable at the edges
# (an IPv4 fallback is 2^32), and a bare SHA-256 of a small input is a lookup
# table. The salt is OPTIONAL and the default is empty, which still fixes the
# stability bug; setting it additionally makes pseudonyms unlinkable across
# deployments, which is what you want if the lake is ever shared.
PSEUDONYM_SALT = os.environ.get("PSEUDONYM_SALT", "").encode("utf-8")


def owner_pseudonym(owner: str) -> str:
    """A STABLE, non-reversible stand-in for an owner key.

    Stable across processes, restarts and deploys -- that is the whole point.
    Truncated to 16 hex digits: 64 bits, far past collision risk at this
    scale, and short enough to read in a log line.
    """
    if not owner:
        return ""
    return hmac.new(PSEUDONYM_SALT, owner.encode("utf-8"),
                    hashlib.sha256).hexdigest()[:16]


def usage_event(stats: dict, outcome: str, extra: Optional[dict] = None) -> dict:
    """One row of the usage table.

    NO PROMPT TEXT AND NO RAW IDENTITY. What a person asked the model is the
    most sensitive thing this system holds, and an analytics lake is the least
    guarded place it could end up -- read by more people, kept longer, and
    copied into dashboards. The owner key is hashed so sessions can still be
    counted and compared without the lake being able to name anyone.
    """
    owner = str(stats.get("artifact_owner") or "")
    return {
        "event": "usage",
        "ts": round(time.time(), 3),
        "outcome": outcome,
        "authenticated": bool(stats.get("authenticated")),
        # Enough to group by, not enough to reverse into an IP or an account
        # id -- and STABLE, which the previous implementation was not.
        "owner_hash": owner_pseudonym(owner),
        "output_tokens": stats.get("output_tokens", 0),
        "thinking_tokens": stats.get("thinking_tokens", 0),
        "ttft_ms": stats.get("ttft_ms"),
        "total_ms": stats.get("total_ms"),
        "tokens_per_second": stats.get("tokens_per_second"),
        "wants_file": bool(stats.get("wants_file")),
        **(extra or {}),
    }
