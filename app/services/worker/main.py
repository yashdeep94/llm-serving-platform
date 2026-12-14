"""The analytics consumer: drains the usage stream into the lake.

The lake is S3: newline-delimited JSON, batched by time and size, written
under hour partitions. Firehose would do this batching for you; it is written
out here so the behaviour being relied on is visible rather than bought, and
so the pricing argument below can be made against something real.

There is ONE destination, not a local mode and a cloud mode. Locally
S3_ENDPOINT_URL points at localstack and in AWS it is unset -- the same
single code path either way, because the shape that only runs in production
is the shape that is never actually tested.

TRANSPORT: SNS -> SQS, NOT A REDIS STREAM
-----------------------------------------
This used to drain a Redis Stream with XREADGROUP/XACK. The consumer group
gave at-least-once, parallelism and replay -- the three properties people buy
Kinesis for -- using a Redis instance the limiter already needed. That was a
defensible trade and it is now a worse one than SQS, for three reasons that
are specific rather than architectural taste:

  durability  the stream lived in a replication group with NO snapshots, so a
              teardown took the backlog with it.
  retention   the stream was capped at MAXLEN ~100k and dropped the OLDEST
              entries first, which is precisely the history a lake exists to
              keep. SQS holds 14 days.
  poison      a row that always failed to parse was acked and counted, or in
              the worst shape retried forever. SQS redrives to a DLQ after
              maxReceiveCount and the queue behind it keeps moving.

SQS's receive/delete pair is the same contract XREADGROUP/XACK was: a message
becomes invisible while this worker holds it, and reappears for another
consumer if the worker dies before deleting it. Nothing about the at-least-
once reasoning below changed -- only who guarantees it.

WHY THE PRODUCER PUBLISHES TO A TOPIC AND NOT TO THIS QUEUE
-----------------------------------------------------------
SNS in front of SQS costs one resource and buys the Observer seam: a second
subscriber is a subscription, not a change to the gateway. Publishing
directly to the queue would hard-wire the producer to this one consumer.

CRASH SAFETY
------------
A batch goes to S3 as a single whole-object PUT, so the object appears entire
or not at all and a reader never sees a half-written file. That is the same
reason Firehose delivers to S3 this way rather than appending, and it is what
a local temp-file-and-rename used to buy before the lake was S3-only.
"""
import json
import os
import signal
import sys
import time

import asyncio


# The queue SNS fans out to. Set by the CDK stack on AWS, by compose locally.
USAGE_QUEUE_URL = os.environ.get("USAGE_QUEUE_URL", "").strip()
# Only ever set locally, to point boto3 at localstack.
AWS_ENDPOINT_URL = os.environ.get("AWS_ENDPOINT_URL", "").strip()
CONSUMER = os.environ.get("HOSTNAME", "worker-1")
# CHANGED: the lake is S3, always. It used to be a local directory, with S3
# described in a comment as "what production would do" -- which meant the
# deployed shape was the one shape never executed. An ECS task's filesystem is
# ephemeral anyway, so a worker writing to /lake in Fargate would have drained
# the stream into something that disappears on the next deployment.
#
# ONE PATH. Locally S3_ENDPOINT_URL points at localstack; in AWS it is unset
# and boto3 talks to the real thing. Same client, same batching, same hour
# partitions, same whole-object PUT. This is the pattern artifact_store.py
# already uses for the blob store -- see its BlobStore.__init__.
LAKE_BUCKET = os.environ.get("LAKE_BUCKET", "").strip()
LAKE_PREFIX = os.environ.get("LAKE_PREFIX", "usage").strip().strip("/")
S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL", "").strip()
# Firehose's own defaults are 1-15 minutes and 1-128 MB. These are the same
# idea at a scale you can watch happen during a demo.
BATCH_MAX = int(os.environ.get("BATCH_MAX", "200"))
BATCH_SECONDS = float(os.environ.get("BATCH_SECONDS", "10"))
# Long poll. 20 s is the SQS maximum and the only setting that matters for
# cost here: short polling bills a request per empty poll, and this worker is
# idle most of the time. One receive every 20 s instead of one every 2 s is
# the difference between ~130k and ~13k API calls a day for the same data.
WAIT_SECONDS = int(os.environ.get("SQS_WAIT_SECONDS", "20"))
# SQS caps a single receive at 10 regardless of what is asked for.
RECEIVE_MAX = 10

running = True


def stop(*_):
    global running
    running = False


def log(**fields):
    fields["component"] = "worker"
    fields["ts"] = round(time.time(), 3)
    print(json.dumps(fields), flush=True)


# The lake. One implementation, because there is one destination -- see the
# LAKE_BUCKET comment above. The partitioning and the batching live here
# rather than in a strategy because they are the behaviour being demonstrated,
# and they must not quietly differ between a laptop and the deployed stack.


def _key(now) -> str:
    """LAKE_PREFIX/dt=YYYY-MM-DD/hh=HH/usage-HHMMSS-pid.jsonl

    Partitioning is not tidiness: it is what lets Athena skip whole days
    instead of scanning the lake, and scanning is what Athena charges for.
    """
    obj = "usage-%s-%s.jsonl" % (time.strftime("%H%M%S", now), os.getpid())
    return "/".join(p for p in (LAKE_PREFIX,
                                time.strftime("dt=%Y-%m-%d", now),
                                time.strftime("hh=%H", now),
                                obj) if p)


class S3Lake:
    """Batches of newline-delimited JSON, written whole.

    put_object is a complete-object PUT -- the object appears entire or not
    at all -- which is the atomicity a local temp-file-and-rename used to
    buy, and the same reason Firehose delivers to S3 this way rather than
    appending.

    A failed PUT RAISES, deliberately. main() only deletes from SQS after
    write() returns, so a raise leaves the messages to become visible again
    at the end of their visibility timeout and be redelivered. Swallowing the
    error here would turn the at-least-once this whole design exists to
    demonstrate into at-most-once, silently.
    """

    name = "s3"

    def __init__(self, bucket: str, endpoint_url: str = ""):
        import boto3                      # not needed to import this module
        self.bucket = bucket
        self.s3 = boto3.client("s3", endpoint_url=endpoint_url or None)

    def write(self, rows) -> int:
        body = "".join(json.dumps(row) + "\n" for row in rows)
        self.s3.put_object(Bucket=self.bucket, Key=_key(time.gmtime()),
                           Body=body.encode("utf-8"),
                           ContentType="application/x-ndjson")
        return len(rows)


lake = S3Lake(LAKE_BUCKET, S3_ENDPOINT_URL) if LAKE_BUCKET else None


def flush(batch) -> int:
    """Write one batch to the lake. Returns how many rows landed."""
    if not batch:
        return 0
    if lake is None:
        # No bucket configured. Raise rather than drop: main() will not ack,
        # so the events wait in the pending list until the worker is given
        # somewhere to put them.
        raise RuntimeError("LAKE_BUCKET is not set; nowhere to write")
    return lake.write(batch)


class UsageQueue:
    """SQS receive/delete, with the delete deferred until the lake write wins.

    Deliberately NOT abstracted behind a strategy. There is one transport and
    one destination; a seam here would be a seam that only ever has one
    implementation, which is the kind of flexibility that costs a reader time
    and buys nothing.
    """

    def __init__(self, queue_url: str, endpoint_url: str = ""):
        import boto3
        self.queue_url = queue_url
        self.sqs = boto3.client("sqs", endpoint_url=endpoint_url or None)

    def receive(self):
        """Long-polled batch. Returns [(receipt_handle, body_str), ...]."""
        resp = self.sqs.receive_message(
            QueueUrl=self.queue_url,
            MaxNumberOfMessages=RECEIVE_MAX,
            WaitTimeSeconds=WAIT_SECONDS,
        )
        return [(m["ReceiptHandle"], m.get("Body", ""))
                for m in resp.get("Messages", [])]

    def delete(self, handles) -> None:
        """Delete in batches of ten, which is the API limit."""
        for i in range(0, len(handles), 10):
            chunk = handles[i:i + 10]
            self.sqs.delete_message_batch(
                QueueUrl=self.queue_url,
                Entries=[{"Id": str(n), "ReceiptHandle": h}
                         for n, h in enumerate(chunk)],
            )


async def main() -> int:
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    if not USAGE_QUEUE_URL:
        log(event="worker_misconfigured",
            error="USAGE_QUEUE_URL is not set; nothing to consume")
        return 1

    queue = UsageQueue(USAGE_QUEUE_URL, AWS_ENDPOINT_URL)

    batch, handles = [], []
    last_flush = time.time()
    total = 0
    # Set when a flush fails, cleared when one lands. While it is set the loop
    # stops pulling NEW messages -- see the receive below for why.
    retrying = False
    log(event="worker_start", queue=USAGE_QUEUE_URL, consumer=CONSUMER,
        bucket=LAKE_BUCKET or "(unset)", prefix=LAKE_PREFIX,
        endpoint=S3_ENDPOINT_URL or "aws")

    while running:
        if retrying:
            # DO NOT RECEIVE MORE. A flush has failed, so `batch` still holds
            # rows whose messages were never deleted. Receiving on would grow
            # this process's memory for as long as S3 is unreachable -- an
            # outage would end as an OOM kill, losing the very batch the retry
            # was protecting.
            #
            # Not receiving costs nothing: the undeleted messages are safe in
            # SQS, they become visible again when their visibility timeout
            # expires, and another worker can take new arrivals meanwhile.
            await asyncio.sleep(min(BATCH_SECONDS, 5.0))
        else:
            try:
                received = await asyncio.to_thread(queue.receive)
            except Exception as exc:
                log(event="receive_failed", error=type(exc).__name__)
                await asyncio.sleep(1.0)
                continue
            for handle, body in received:
                try:
                    batch.append(json.loads(body))
                    handles.append(handle)
                except Exception:
                    # A body we cannot parse must NOT be deleted. Leaving it
                    # alone lets SQS redeliver it until maxReceiveCount, after
                    # which the redrive policy moves it to the DLQ -- where it
                    # can be read without blocking anything behind it. This is
                    # the case the Redis stream had no answer for.
                    log(event="unparseable", bytes=len(body))

        due = (retrying
               or len(batch) >= BATCH_MAX
               or (batch and time.time() - last_flush >= BATCH_SECONDS))
        if due:
            try:
                wrote = flush(batch)
                # DELETE ONLY AFTER THE WRITE LANDED. Deleting first would
                # turn a crash between the two into silent data loss, which is
                # the single most common way an at-least-once pipeline quietly
                # becomes at-most-once.
                if handles:
                    await asyncio.to_thread(queue.delete, handles)
                total += wrote
                log(event="flushed", rows=wrote, total=total)
            except Exception as exc:
                retrying = True
                log(event="flush_failed", error=str(exc), held=len(batch))
            else:
                retrying = False
                batch, handles = [], []
            last_flush = time.time()

    if batch:
        try:
            wrote = flush(batch)
            if handles:
                await asyncio.to_thread(queue.delete, handles)
            log(event="flushed_on_exit", rows=wrote)
        except Exception as exc:
            log(event="final_flush_failed", error=str(exc))
    log(event="worker_stop", total=total)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
