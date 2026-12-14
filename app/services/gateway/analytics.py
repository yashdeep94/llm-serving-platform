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
The transport is SNS -> SQS, and it is the same transport locally: compose
points boto3 at localstack, AWS leaves the endpoint unset. One code path, so
the shape that runs in production is the shape that gets tested.

    SnsSink     -> an SNS topic. The Observer seam: a second subscriber is a
                   subscription, not a change to the gateway.
    SQS         -> durable, 14-day retention, and a dead-letter queue after
                   maxReceiveCount so a poison message stops blocking.
    worker      -> long-polls the queue, batches, writes whole objects
    the lake    -> S3 as newline-delimited JSON, queryable with Athena

This REPLACED a Redis Stream with a consumer group on 2026-12-14. That was a
reasonable trade while the cache was the only durable-ish thing in the stack, but
the replication group has no snapshots and the stream was capped at MAXLEN,
so it dropped the oldest history under exactly the backlog it existed to
survive. See design/13 section 5 for the full comparison.

The code under test is the same shape either way: the request path publishes
an event and moves on, and something else is responsible for durability.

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

import tracing

ANALYTICS_MODE = os.environ.get("ANALYTICS_MODE", "log").strip().lower()
# SNS. Set on AWS by the CDK stack; set to a localstack ARN by compose.
USAGE_TOPIC_ARN = os.environ.get("USAGE_TOPIC_ARN", "").strip()
# Only ever set locally, to point boto3 at localstack. Unset on AWS so the
# SDK resolves the real endpoint -- the same single code path either way.
AWS_ENDPOINT_URL = os.environ.get("AWS_ENDPOINT_URL", "").strip()
# Read the same way main.py reads it, rather than imported from main --
# analytics must not depend on the module that depends on analytics.
SERVED_MODEL_NAME = os.environ.get("SERVED_MODEL_NAME", "qwen3-14b-awq")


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


class SnsSink(AnalyticsSink):
    """Publish to an SNS topic; SNS fans out to SQS; a worker drains SQS.

    WHY SNS AND NOT SQS DIRECTLY. Publishing straight to a queue works and is
    one resource fewer, but it binds the producer to exactly one consumer. The
    topic is the Observer seam: a second subscriber -- a billing queue, a
    Firehose, an alerting Lambda -- is a subscription, not a gateway change
    and not a redeploy of the request path. That is the entire reason this is
    a topic, and it is worth saying out loud rather than drawing a box.

    WHAT THIS BUYS OVER THE REDIS STREAM IT REPLACED, concretely:

      durability  the stream lived in a replication group with no snapshots,
                  so a teardown took it with it. SQS persists independently
                  of anything this project deploys.
      retention   the stream was capped at MAXLEN ~100k and dropped the
                  OLDEST events under sustained worker downtime -- i.e. it
                  shed exactly the history the lake exists to keep. SQS holds
                  14 days.
      poison      a message that always fails parsing used to retry forever.
                  SQS moves it to the dead-letter queue after
                  maxReceiveCount, where it can be read without blocking the
                  queue behind it.

    FIRE AND FORGET IS UNCHANGED, and so is the reason for it. `emit`
    schedules the publish and returns; the request path pays a task creation
    and nothing else. boto3 is synchronous, so the publish itself goes
    through `asyncio.to_thread` for the same reason artifact_store.py does --
    a blocking SDK call on the event loop stalls every other response in the
    process, which the bake-off measured at +123% p50.

    Still at-MOST-once from the producer's side: an event emitted as the
    process dies may never be published. Durable from the topic onward. A
    billing record would need to be written inside the request's own
    transaction and the request would have to fail when it could not be --
    see the outbox note in design/13 section 5. Usage analytics is not that.
    """

    name = "sns"

    def __init__(self, topic_arn: str = USAGE_TOPIC_ARN,
                 endpoint_url: str = AWS_ENDPOINT_URL):
        self.topic_arn = topic_arn
        self._endpoint_url = endpoint_url
        self._client = None
        self._pending: set = set()

    def _client_or_none(self):
        if self._client is not None:
            return self._client
        try:
            import boto3
        except ImportError:
            return None
        kwargs = {}
        if self._endpoint_url:
            kwargs["endpoint_url"] = self._endpoint_url
        # Region comes from the ARN, not from the environment.
        #
        # An ARN is arn:aws:sns:<region>:<account>:<name> -- it already
        # carries the region, so reading AWS_DEFAULT_REGION as well would be
        # a second source of truth that can disagree with the first. It also
        # fixes a real failure: locally there is no instance metadata and no
        # region in the environment, so boto3 raised NoRegionError and every
        # event was silently lost.
        parts = self.topic_arn.split(":")
        if len(parts) > 3 and parts[3]:
            kwargs.setdefault("region_name", parts[3])
        self._client = boto3.client("sns", **kwargs)
        return self._client

    def emit(self, event: dict) -> None:
        if not self.topic_arn:
            type(self).dropped += 1
            return
        try:
            task = asyncio.create_task(self._publish(event))
        except RuntimeError:
            # No running loop -- emitted from a thread or during shutdown.
            type(self).dropped += 1
            return
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _publish(self, event: dict) -> None:
        # Client construction is INSIDE the try, deliberately. It was outside
        # until a local run proved why that is wrong: boto3.client() raises
        # NoRegionError when it cannot resolve a region, the exception escaped
        # this coroutine entirely, and the result was a traceback per request
        # plus a dropped counter that still read zero. A sink whose failure
        # path does not increment `dropped` is a sink that lies on /debug.
        try:
            client = self._client_or_none()
            if client is None:
                type(self).dropped += 1
                return
            await asyncio.to_thread(
                client.publish,
                TopicArn=self.topic_arn,
                Message=json.dumps(event),
            )
        except Exception:
            # Swallowed and counted, like every other sink. An analytics row
            # is worth strictly less than the response it describes.
            type(self).dropped += 1

    async def close(self) -> None:
        if self._pending:
            await asyncio.wait(set(self._pending), timeout=2.0)


def make_sink(mode: str) -> AnalyticsSink:
    """Simple Factory, matching make_verifier and make_rate_limiter.

    Took a Redis handle until 2026-12-14, when the transport moved from a
    Redis Stream to SNS -> SQS and the last caller of it went away.
    """
    mode = (mode or "log").strip().lower()
    if mode == "off":
        return NoopSink()
    if mode == "sns":
        # A missing topic is a reason to log, not a reason to refuse to boot.
        # Analytics is never worth failing a deploy over.
        return SnsSink() if USAGE_TOPIC_ARN else LogSink()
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
    ctx = stats.get("ctx")
    # Everything below is READ FROM THE CHAIN, not recomputed. input_charged
    # is what the prompt actually cost at the bucket, inflight is how busy the
    # system was at the moment this request was let in, and admitted_at is
    # when it was let in. All three were already measured and then thrown
    # away here, which is the cheapest kind of gap to close.
    admitted_at = getattr(ctx, "admitted_at", None) if ctx is not None else None
    arrived = getattr(ctx, "arrived", None) if ctx is not None else None
    admission_wait_ms = (
        round((admitted_at - arrived) * 1000, 1)
        if admitted_at is not None and arrived is not None else None
    )
    charged = getattr(ctx, "input_charged", 0) if ctx is not None else 0
    input_tokens = charged or None
    return {
        "event": "usage",
        "ts": round(time.time(), 3),
        # The FULL trace root, which is what the ALB access log and the
        # X-Amzn-Trace-Id response header carry, so a row joins to both by
        # equality. The gateway's own log lines carry only the last 12 hex
        # digits (tracing.log_fields keeps the column narrow), so joining a
        # row to those is a suffix match, not an equality one.
        # It is also the nearest thing to a primary key: the tail is
        # at-least-once, so a duplicate row is possible, and without this
        # there is no way to collapse one after the fact.
        "trace_id": (tracing.current() or {}).get("root"),
        # Constant today, and that is the point: the moment a second lane or
        # a model upgrade exists, every historical row still says which model
        # produced it. Adding this field later cannot retrofit the old rows.
        "model": SERVED_MODEL_NAME,
        "outcome": outcome,
        # "chat" or "agent". Without it the latency columns below are a
        # bimodal mix of two endpoints that do deliberately different work,
        # and a percentile over the mix describes neither.
        "endpoint": getattr(ctx, "endpoint", "chat") if ctx is not None else "chat",
        "authenticated": bool(stats.get("authenticated")),
        # Enough to group by, not enough to reverse into an IP or an account
        # id -- and STABLE, which the previous implementation was not.
        "owner_hash": owner_pseudonym(owner),
        # PREFILL, which the lake could not see before. Without it a row
        # reports what a turn produced and not what it cost, and the whole
        # capacity argument for this system is prefill against decode.
        # NULL, not 0, when the chain refused before RateLimit ever priced
        # the prompt. A 0 there is indistinguishable from an empty prompt,
        # which is exactly the constant-posing-as-a-measurement this schema
        # was widened to stop.
        "input_tokens": input_tokens,
        "output_tokens": stats.get("output_tokens", 0),
        "thinking_tokens": stats.get("thinking_tokens", 0),
        "ttft_ms": stats.get("ttft_ms"),
        "total_ms": stats.get("total_ms"),
        "tokens_per_second": stats.get("tokens_per_second"),
        # Arrival to the moment this request took a GPU slot. ttft_ms
        # includes the queued wait inside the engine; this does not.
        # GROUP BY endpoint before taking a percentile of it: on /v1/chat it
        # is the admission chain's own cost, on /v1/agent it also spans the
        # router call and the web search, because that path deliberately
        # does not hold a slot across them. See pipeline.Context.admitted_at.
        "admission_wait_ms": admission_wait_ms,
        # Concurrency as this request saw it. -1 means admission never ran.
        "inflight_at_admission": getattr(ctx, "inflight", -1) if ctx is not None else -1,
        "wants_file": bool(stats.get("wants_file")),
        **(extra or {}),
    }
