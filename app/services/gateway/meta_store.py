"""Where a generated file's METADATA lives -- and therefore whether it exists.

WHY THIS IS SEPARATE FROM artifact_store.py
-------------------------------------------
Moving the bytes to S3 fixed the eviction path, but it left something worse
behind, and it took a question to notice it: *"so the artifact is still
stored under S3, we are just caching it in the cache, right?"*

No. And that was the problem. After the byte split, Redis held the ONLY copy
of the metadata -- including `blob`, the pointer to the object. S3 held bytes
that nothing could address. So Redis was not a cache of anything; it was the
authoritative index, in a store whose own documentation says durability is
not supported, with a 24-hour TTL in front of a 30-day lifecycle.

Two consequences, both real:

  * Lose Redis and every artifact becomes unreachable, while the bytes stay
    in the bucket, billed, forever.
  * From hour 24 the metadata expires and the bytes do not. 29 days of
    objects nobody can reach and everybody pays for.

The fix is not a cleverer TTL. It is that **one retention number has to drive
both stores**, and a store that holds the authoritative index has to be
durable. ARTIFACT_RETENTION_DAYS is that number: it sets the DynamoDB item's
`ttl` and the S3 lifecycle rule, and dev/provision.py and the CDK stack both
read it so they cannot drift.

Once metadata is durable, Redis becomes what it was wrongly assumed to be
already -- a cache. Losing it costs a slower read, not a lost file.

THE PATTERN
-----------
Strategy + Simple Factory, same as every other swappable thing here.

    ARTIFACT_TABLE unset -> None, i.e. stay in Redis (unchanged, 24 h, not durable)
    ARTIFACT_TABLE set   -> DynamoMetaStore (ARTIFACT_RETENTION_DAYS, durable)

THE KEY DESIGN
--------------
    pk = "OWNER#<owner>"      sk = "ART#<artifact_id>"

Every access pattern this service has is "for this one owner", so everything
is a Query on a single partition and nothing is ever a Scan:

    list my artifacts        Query pk, begins_with(sk, "ART#")
    fetch one + authorise    GetItem(pk, sk) -- one read, and a miss is a 404
    delete everything I own  Query pk -> BatchWriteItem

There is deliberately NO global secondary index. "Which artifacts were made
on Tuesday" and "how many people produced a .pptx" are analytical questions
and they belong in the usage lake the worker already writes, not in the
operational table. Naming the index that was not created is a better answer
than listing ones that were.
"""

import asyncio
import json
import os
import time
from typing import List, Optional

try:
    import boto3
    from botocore.config import Config as BotoConfig
except Exception:                                        # pragma: no cover
    boto3 = None
    BotoConfig = None

ARTIFACT_TABLE = os.environ.get("ARTIFACT_TABLE", "")
DDB_ENDPOINT_URL = os.environ.get("DDB_ENDPOINT_URL", "")

# THE one retention number. dev/provision.py reads it for the S3 lifecycle
# rule and app/cdk/stack.py must read it for the real bucket, so the bytes
# and the index can never again disagree about how long a file lives.
ARTIFACT_RETENTION_DAYS = int(os.environ.get("ARTIFACT_RETENTION_DAYS", "30"))


class MetaStore:
    """The index. If a record is not here, the artifact does not exist."""

    name = "none"
    durable = False

    async def put(self, owner: str, record: dict) -> None:
        raise NotImplementedError

    async def get(self, owner: str, artifact_id: str) -> Optional[dict]:
        raise NotImplementedError

    async def list(self, owner: str, limit: int = 200) -> List[dict]:
        raise NotImplementedError

    async def delete(self, owner: str, artifact_id: str) -> None:
        raise NotImplementedError


class DynamoMetaStore(MetaStore):
    """Durable, and the reason the two retentions can agree.

    OFF THE EVENT LOOP, for the same reason as S3BlobStore: boto3 is
    synchronous, this runs inside the SSE path, and botocore releases the GIL
    on socket I/O so the threads actually overlap.

    The whole record is stored as one JSON string attribute rather than
    mapped onto DynamoDB types. That is a deliberate trade and worth stating:
    it costs the ability to query or filter on individual fields, which this
    service never does -- every read is "give me this owner's artifacts" or
    "give me this one by id". In exchange, adding a field to an artifact
    record never needs a migration, and the shape stays identical to what the
    Redis store holds, so the two implementations cannot drift apart in what
    they return.
    """

    name = "dynamodb"
    durable = True

    def __init__(self, table: str, endpoint_url: str = "",
                 retention_days: int = 30):
        if boto3 is None:
            raise RuntimeError("ARTIFACT_TABLE is set but boto3 is not installed")
        self.table = table
        self.retention_s = retention_days * 86400
        self._c = boto3.client(
            "dynamodb", endpoint_url=endpoint_url or None,
            config=BotoConfig(retries={"max_attempts": 2, "mode": "standard"},
                              connect_timeout=2, read_timeout=5))

    @staticmethod
    def _pk(owner: str) -> str:
        return "OWNER#{}".format(owner)

    @staticmethod
    def _sk(artifact_id: str) -> str:
        return "ART#{}".format(artifact_id)

    async def put(self, owner: str, record: dict) -> None:
        item = {
            "pk": {"S": self._pk(owner)},
            "sk": {"S": self._sk(record["artifact_id"])},
            "doc": {"S": json.dumps(record)},
            # DynamoDB TTL deletes within up to 48 h of this time rather than
            # at it, so the read path ALSO checks expires_at. A store's
            # cleanup schedule must never be what a user's access decision
            # depends on.
            "ttl": {"N": str(int(time.time()) + self.retention_s)},
        }
        await asyncio.to_thread(self._c.put_item, TableName=self.table, Item=item)

    async def get(self, owner: str, artifact_id: str) -> Optional[dict]:
        def _get():
            resp = self._c.get_item(
                TableName=self.table,
                Key={"pk": {"S": self._pk(owner)},
                     "sk": {"S": self._sk(artifact_id)}})
            item = resp.get("Item")
            if not item:
                return None
            if int(item.get("ttl", {}).get("N", "0")) < time.time():
                # Expired but not yet swept. Treat as absent, or a user sees
                # a file they were told was gone.
                return None
            return json.loads(item["doc"]["S"])
        return await asyncio.to_thread(_get)

    async def list(self, owner: str, limit: int = 200) -> List[dict]:
        def _q():
            resp = self._c.query(
                TableName=self.table,
                KeyConditionExpression="pk = :p AND begins_with(sk, :s)",
                ExpressionAttributeValues={":p": {"S": self._pk(owner)},
                                           ":s": {"S": "ART#"}},
                Limit=limit)
            now = time.time()
            out = []
            for item in resp.get("Items", []):
                if int(item.get("ttl", {}).get("N", "0")) < now:
                    continue
                out.append(json.loads(item["doc"]["S"]))
            # Newest first, to match what the sidebar showed when this was a
            # Redis sorted set. The sort key is the id, not a timestamp, so
            # ordering has to come from the record.
            out.sort(key=lambda r: r.get("created_at", 0), reverse=True)
            return out
        return await asyncio.to_thread(_q)

    async def delete(self, owner: str, artifact_id: str) -> None:
        await asyncio.to_thread(
            self._c.delete_item, TableName=self.table,
            Key={"pk": {"S": self._pk(owner)}, "sk": {"S": self._sk(artifact_id)}})


def make_meta_store(retention_days: int = ARTIFACT_RETENTION_DAYS
                    ) -> Optional[MetaStore]:
    """Simple Factory. None means "stay on Redis", which is the default.

    Returning None rather than a Null Object is deliberate and matches
    make_builder_client: the two paths differ in more than behaviour -- the
    Redis path maintains a sorted-set index and an eviction cap that
    DynamoDB does not need, so main.py genuinely has to branch. A no-op that
    quietly did nothing would lose files without an error.
    """
    if ARTIFACT_TABLE:
        return DynamoMetaStore(ARTIFACT_TABLE, DDB_ENDPOINT_URL, retention_days)
    return None
