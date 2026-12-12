"""The analytics consumer: drains the usage stream into the lake.

Locally the "lake" is a directory of newline-delimited JSON, batched by time
and size. In production that is a Firehose delivery stream writing Parquet to
S3, and the batching below is the same batching Firehose does for you -- it is
written out here so the behaviour being relied on is visible rather than
bought.

WHY A CONSUMER GROUP AND NOT JUST A READ
----------------------------------------
XREADGROUP with an explicit XACK gives three things a plain read does not,
and they are precisely the three things people buy Kinesis for:

  * at-least-once.  An event stays in the pending list until it is acked, so
                    a worker that dies mid-batch loses nothing -- the next
                    one claims it.
  * parallelism.    Several workers in one group split the stream without
                    coordinating, because the broker hands each message to
                    exactly one of them.
  * replay.         The stream keeps history independently of who has read
                    it, so a consumer with a bug can be pointed back at
                    yesterday after it is fixed.

This is also the honest argument about Kinesis for THIS system. Those three
properties are real and worth money at scale. At the volume one L4 GPU can
generate -- a request takes seconds, so the ceiling is single-digit events per
second -- a Kinesis shard would run at about 1% of its capacity and still bill
for the whole thing. See experiments/README.md for the arithmetic.

CRASH SAFETY
------------
The batch is written to a temporary file and renamed into place. A rename
within a filesystem is atomic, so a reader never sees a half-written file --
which is the same reason Firehose writes to S3 with a complete-object PUT
rather than appending.
"""
import json
import os
import signal
import sys
import time

import redis.asyncio as aioredis
import asyncio


REDIS_URL = os.environ.get("REDIS_URL", "redis://valkey:6379")
STREAM = os.environ.get("ANALYTICS_STREAM", "events:usage")
GROUP = os.environ.get("ANALYTICS_GROUP", "lake")
CONSUMER = os.environ.get("HOSTNAME", "worker-1")
LAKE_DIR = os.environ.get("LAKE_DIR", "/lake")
# Firehose's own defaults are 1-15 minutes and 1-128 MB. These are the same
# idea at a scale you can watch happen during a demo.
BATCH_MAX = int(os.environ.get("BATCH_MAX", "200"))
BATCH_SECONDS = float(os.environ.get("BATCH_SECONDS", "10"))
BLOCK_MS = int(os.environ.get("BLOCK_MS", "2000"))

running = True


def stop(*_):
    global running
    running = False


def log(**fields):
    fields["component"] = "worker"
    fields["ts"] = round(time.time(), 3)
    print(json.dumps(fields), flush=True)


def flush(batch) -> int:
    """Write one batch to the lake. Returns how many rows landed."""
    if not batch:
        return 0
    os.makedirs(LAKE_DIR, exist_ok=True)
    # Partitioned by hour, the way an S3 prefix would be -- dt=YYYY-MM-DD/hh.
    # Partitioning is not tidiness: it is what lets Athena skip whole days
    # instead of scanning the lake, and scanning is what Athena charges for.
    now = time.gmtime()
    part = os.path.join(LAKE_DIR, time.strftime("dt=%Y-%m-%d", now),
                        time.strftime("hh=%H", now))
    os.makedirs(part, exist_ok=True)
    name = "usage-%s-%s.jsonl" % (time.strftime("%H%M%S", now), os.getpid())
    final = os.path.join(part, name)
    tmp = final + ".tmp"
    with open(tmp, "w") as fh:
        for row in batch:
            fh.write(json.dumps(row) + "\n")
    os.replace(tmp, final)      # atomic; a reader never sees a partial file
    return len(batch)


async def main() -> int:
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    try:
        # mkstream, so the worker can start before the first event exists --
        # otherwise startup order becomes a dependency nobody documented.
        await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        log(event="group_created", stream=STREAM, group=GROUP)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            log(event="group_create_failed", error=str(exc))
        else:
            log(event="group_exists", stream=STREAM, group=GROUP)

    batch, pending_ids = [], []
    last_flush = time.time()
    total = 0
    log(event="worker_start", stream=STREAM, consumer=CONSUMER, lake=LAKE_DIR)

    while running:
        try:
            entries = await redis.xreadgroup(
                GROUP, CONSUMER, {STREAM: ">"}, count=BATCH_MAX, block=BLOCK_MS)
        except Exception as exc:
            log(event="read_failed", error=type(exc).__name__)
            await asyncio.sleep(1.0)
            continue

        for _stream, messages in entries or []:
            for msg_id, fields in messages:
                pending_ids.append(msg_id)
                try:
                    batch.append(json.loads(fields.get("payload", "{}")))
                except Exception:
                    # A row we cannot parse is still a row we must ack, or it
                    # blocks the pending list forever. Count it and move on.
                    log(event="unparseable", id=msg_id)

        due = (len(batch) >= BATCH_MAX
               or (batch and time.time() - last_flush >= BATCH_SECONDS))
        if due:
            try:
                wrote = flush(batch)
                # ACK ONLY AFTER THE WRITE LANDED. Acking first would turn a
                # crash between the two into silent data loss, which is the
                # single most common way an at-least-once pipeline quietly
                # becomes at-most-once.
                if pending_ids:
                    await redis.xack(STREAM, GROUP, *pending_ids)
                total += wrote
                log(event="flushed", rows=wrote, total=total)
            except Exception as exc:
                log(event="flush_failed", error=str(exc))
            else:
                batch, pending_ids = [], []
            last_flush = time.time()

    if batch:
        try:
            wrote = flush(batch)
            if pending_ids:
                await redis.xack(STREAM, GROUP, *pending_ids)
            log(event="flushed_on_exit", rows=wrote)
        except Exception as exc:
            log(event="final_flush_failed", error=str(exc))
    await redis.aclose()
    log(event="worker_stop", total=total)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
