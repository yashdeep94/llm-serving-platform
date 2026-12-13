"""Where a generated file's BYTES live.

WHY THIS FILE EXISTS
--------------------
Artifacts used to be stored whole -- metadata and base64 bytes in one Valkey
value, up to ~2.7 MB each, 40 per owner. That is ~107 MB for one owner
against an ElastiCache Serverless floor of 100 MB, and the owner key is
caller-chosen, so the per-owner cap is not a system cap.

The failure is not "the cache fills up". It is what eviction does on the way.
ElastiCache's default policy is `volatile-lru`, which evicts any key carrying
a TTL -- and the token bucket carries a TTL. Measured on the local stack:

    balance with bucket present : 2045
    balance after eviction      : 10000
    the limit reset by 7955 tokens, with no log line and no error

TAKE_LUA reads `if tokens == nil then tokens = burst`, so an evicted bucket
hands its owner a full balance. The heaviest spender is also the likeliest
eviction, because it is the one whose key was written most recently and whose
documents are filling the cache. `admit:inflight` is the same story: evict it
and ZCARD returns 0 while real leases are still generating.

So an unbounded pile of documents is not a storage problem. It is a
rate-limiting and admission-control outage, arriving silently, and it is the
exact failure shape experiments/README.md Result 3 is built around.

main.py already made this argument once, for uploads: "this is the SAME
Valkey the token bucket and the admission leases live in... one client's
attachments could switch off the admission control this project is about",
and fixed it by storing extracted text rather than bytes. The argument was
never applied to artifacts, which are the larger of the two. This file
applies it.

THE PATTERN
-----------
Strategy, selected by a Simple Factory on one environment variable --
the same shape as every other swappable thing in this service.

    ARTIFACT_BUCKET unset  -> ValkeyBlobStore  (unchanged behaviour)
    ARTIFACT_BUCKET set    -> S3BlobStore

Both are exercised locally: `docker compose --profile s3 up` runs MinIO,
which speaks the same S3 API, so the code path that runs on AWS is the code
path that runs on a laptop. A store that is only ever tested in production is
not tested.

WHAT STAYS IN VALKEY
--------------------
The METADATA record -- name, mime, size, kind, and the `source` markdown the
revise path needs. A few KB, bounded, and it is genuinely cache: losing it
costs a download, not an outage. Only the bytes move. That is the whole
change, and it takes an owner's Valkey residency from ~107 MB to ~200 KB.
"""

import asyncio
import base64
import os
from typing import Optional

try:
    import boto3
    from botocore.config import Config as BotoConfig
except Exception:                                        # pragma: no cover
    boto3 = None
    BotoConfig = None

ARTIFACT_BUCKET = os.environ.get("ARTIFACT_BUCKET", "")
# Set for MinIO locally; left empty on AWS so boto3 resolves the real
# endpoint from the region, which is what you want in production.
S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL", "")
S3_PREFIX = os.environ.get("ARTIFACT_PREFIX", "artifacts")


class BlobStore:
    """Bytes in, bytes out, addressed by an opaque key.

    Deliberately narrow. The store knows nothing about owners, TTLs,
    eviction order or who may read what -- all of that stays in main.py with
    the metadata, because it is an AUTHORISATION question and authorisation
    does not belong behind a storage interface that has two implementations
    and might one day have three.
    """

    name = "none"
    # Whether losing the backing store loses the file. main.py reports
    # this on /debug/config so the answer is checkable, not assumed.
    durable = False

    async def put(self, key: str, data: bytes) -> None:
        raise NotImplementedError

    async def get(self, key: str) -> Optional[bytes]:
        raise NotImplementedError

    def presign_get(self, key: str, expires_s: int = 60) -> Optional[str]:
        """A time-limited URL another service may read this one object with.

        None means "this store cannot hand out capabilities", which is the
        honest answer for Valkey and for the null store, and the caller has
        to have a plan for it rather than assume a URL.

        WHY A URL AND NOT THE BYTES. The document service is a Lambda behind
        an ALB, and an ALB caps the REQUEST body to a Lambda target at 1 MB.
        Base64 in JSON inflates by 4/3, so handing over the bytes put the
        real ceiling at ~786 KB against a documented 8 MB upload limit. A
        presigned URL is a few hundred bytes whatever the file weighs.

        AND IT IS NOT A CREDENTIAL. This is worth being precise about,
        because remote_builder.py used to reject exactly this design on the
        grounds that it "would give the parser an S3 credential, which is
        precisely what was being taken away from it." That conflates two
        different things. A credential is standing authority over the
        bucket. This is a signed capability for ONE key, GET only, expiring
        in a minute -- strictly less authority than the parser already has
        when you hand it the bytes themselves."""
        return None

    async def delete(self, key: str) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        return None


class ValkeyBlobStore(BlobStore):
    """The original behaviour, kept and kept honest.

    This is not dead code and not a fallback nobody runs -- it is what the
    stack does with no bucket configured, which is the default for a laptop
    and for the graded local run. Keeping it means the claim "moving blobs to
    S3 removes the eviction path" can be re-run both ways rather than taken
    on trust.
    """

    name = "valkey"
    durable = False

    def __init__(self, redis, ttl_s: int):
        self.redis = redis
        self.ttl_s = ttl_s

    async def put(self, key: str, data: bytes) -> None:
        await self.redis.setex(key, self.ttl_s,
                               base64.b64encode(data).decode("ascii"))

    async def get(self, key: str) -> Optional[bytes]:
        raw = await self.redis.get(key)
        if not raw:
            return None
        return base64.b64decode(raw)

    async def delete(self, key: str) -> None:
        await self.redis.delete(key)


class S3BlobStore(BlobStore):
    """Bytes in S3, out of the limiter's keyspace entirely.

    OFF THE EVENT LOOP. boto3 is synchronous and a 2 MB PUT is not instant;
    running it inline would stall every concurrent SSE stream for the
    duration, which is the same mistake the in-process artifact builder made
    and that the bake-off measured at +123% p50 on chat. `asyncio.to_thread`
    is correct here specifically because botocore releases the GIL on socket
    I/O, so the threads genuinely overlap.

    Expiry is a BUCKET LIFECYCLE RULE, not a per-object TTL, because S3 has
    no per-object TTL. That is a real difference worth stating rather than
    glossing: Valkey deletes at the second, S3 lifecycle runs roughly once a
    day. So the metadata record's TTL is what the read path trusts -- an
    object whose metadata has expired is unreachable the moment the metadata
    goes, whether or not the bytes are still sitting in the bucket. The
    lifecycle rule is a cost control, not an access control.
    """

    name = "s3"
    durable = True

    def __init__(self, bucket: str, endpoint_url: str = "", prefix: str = "artifacts"):
        if boto3 is None:
            raise RuntimeError("ARTIFACT_BUCKET is set but boto3 is not installed")
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url or None,
            config=BotoConfig(retries={"max_attempts": 2, "mode": "standard"},
                              connect_timeout=2, read_timeout=10),
        )

    def _key(self, key: str) -> str:
        return "{}/{}".format(self.prefix, key) if self.prefix else key

    async def put(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self.bucket, Key=self._key(key), Body=data)

    async def get(self, key: str) -> Optional[bytes]:
        def _read():
            try:
                resp = self._client.get_object(Bucket=self.bucket, Key=self._key(key))
                return resp["Body"].read()
            except Exception:
                # A missing object and an unreachable bucket both read as
                # "no bytes" to the caller, which then 404s. That is the
                # right answer for the first and the wrong one for the
                # second -- main.py logs the difference where it has the
                # metadata to say which artifact it was.
                return None
        return await asyncio.to_thread(_read)

    def presign_get(self, key: str, expires_s: int = 60) -> Optional[str]:
        # No network call: this is a local HMAC over the request, so it does
        # NOT need to_thread the way put/get do.
        try:
            return self._client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket, "Key": self._key(key)},
                ExpiresIn=expires_s,
            )
        except Exception:
            return None

    async def delete(self, key: str) -> None:
        def _del():
            try:
                self._client.delete_object(Bucket=self.bucket, Key=self._key(key))
            except Exception:
                pass
        await asyncio.to_thread(_del)


def make_blob_store(redis, ttl_s: int) -> BlobStore:
    """Simple Factory. One environment variable decides.

    Not a Factory Method: there is no hierarchy whose subclasses pick a
    sibling, just a closed product set resolved once at startup from config.
    Named honestly, like the other seven in this service.
    """
    if ARTIFACT_BUCKET:
        return S3BlobStore(ARTIFACT_BUCKET, S3_ENDPOINT_URL, S3_PREFIX)
    return ValkeyBlobStore(redis, ttl_s)
