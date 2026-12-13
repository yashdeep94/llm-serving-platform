"""Where accounts live.

WHY THIS FILE EXISTS AT ALL
---------------------------
Accounts used to live in Valkey, written directly by DevVerifier. That put
them on the wrong side of a line the rest of this service is careful about:

    Valkey   -- derivable or short lived. Rate buckets, admission leases,
                the dev signing secret. Losing the node costs a reset.
    DynamoDB -- durable identity and metadata. Losing it costs data.
    S3       -- bytes.

An account is not derivable. It is the one thing a user creates that they
expect to still be there tomorrow, and the deployed ElastiCache node is a
single cache.t4g.micro with no replica and no snapshots -- chosen on purpose,
because a cache that holds nothing durable does not need to be backed up. The
moment accounts moved in, that reasoning stopped being true. This file moves
them back out rather than upgrading the cache, because the cheaper fix was
the wrong one: it would have made the cache durable infrastructure.

WHY NOT A SEPARATE TABLE PER SERVICE
------------------------------------
Database-per-service is the right default when services are genuinely
separate -- it is what stops one team's schema change from breaking another
team's deploy. It buys nothing here, because the deployed stack has exactly
one data-owning service: the gateway. Artifacts and accounts are two item
collections with different partition-key prefixes in one single-table design,
which is the ordinary DynamoDB shape, not a shortcut.

USER_TABLE exists so that stops being a one-way door. Set it and accounts
move to their own table with no code change; leave it unset and they share
the artifact table. The split is an env var, not a rewrite.

The two backends sit behind one `UserStore` interface -- the same Strategy
shape as TokenVerifier, MetaStore and BlobStore -- so auth.py never learns
which is in play.
"""
import asyncio
import json
import os
from typing import Optional

try:
    import boto3
    from botocore.config import Config as BotoConfig
except Exception:                                        # pragma: no cover
    boto3 = None
    BotoConfig = None

# Falls back to the artifact table, which is the single-table default above.
# Set USER_TABLE to give accounts their own table without touching this code.
USER_TABLE = (os.environ.get("USER_TABLE", "")
              or os.environ.get("ARTIFACT_TABLE", ""))
DDB_ENDPOINT_URL = os.environ.get("DDB_ENDPOINT_URL", "")


class UserStore:
    """The account record. If it is not here, the account does not exist."""

    name = "none"
    durable = False

    async def create(self, email: str, record: dict) -> bool:
        """Store a NEW account. False means the email was already taken.

        Must not overwrite. An implementation that did would let anyone reset
        a stranger's password by signing up with their address.
        """
        raise NotImplementedError

    async def get(self, email: str) -> dict:
        """The record, or {} if there is no such account."""
        raise NotImplementedError


class RedisUserStore(UserStore):
    """Local development. Keeps the exact Valkey layout accounts have today.

    Not durable, and that is now stated rather than assumed: `docker compose
    down -v` takes the accounts with it, which is fine for a laptop and is
    why this is not what the deployed stack uses.
    """

    name = "valkey"
    durable = False

    def __init__(self, redis):
        self.redis = redis

    @staticmethod
    def _key(email: str) -> str:
        return "user:" + email.strip().lower()

    async def create(self, email: str, record: dict) -> bool:
        key = self._key(email)
        # NX on one field, then the rest. Not atomic across both commands:
        # a crash in between leaves a record holding only `sub`, and sign-in
        # fails closed on it because the password check sees "" and returns
        # False. Acceptable for dev; the Dynamo path has no such window.
        created = await self.redis.hsetnx(key, "sub", record["sub"])
        if not created:
            return False
        await self.redis.hset(key, mapping=record)
        return True

    async def get(self, email: str) -> dict:
        return await self.redis.hgetall(self._key(email))


class DynamoUserStore(UserStore):
    """Deployed. Durable, encrypted at rest, and survives the cache node.

    OFF THE EVENT LOOP, for the same reason as DynamoMetaStore: boto3 is
    synchronous and botocore releases the GIL on socket I/O, so the threads
    actually overlap instead of stalling every concurrent stream.

    NO `ttl` ATTRIBUTE IS WRITTEN, deliberately. The shared table has TTL
    enabled for artifacts; DynamoDB only expires items that carry the
    attribute, so leaving it off is what makes an account permanent. Adding
    one here would silently delete people's accounts 30 days after signup.

    Whole record as one JSON `doc` attribute, matching DynamoMetaStore: the
    service never queries on individual fields, and keeping the shape
    identical to what the Valkey store returns is what stops the two
    implementations from drifting.
    """

    name = "dynamodb"
    durable = True

    def __init__(self, table: str, endpoint_url: str = ""):
        if boto3 is None:
            raise RuntimeError("USER_TABLE is set but boto3 is not installed")
        self.table = table
        self._c = boto3.client(
            "dynamodb", endpoint_url=endpoint_url or None,
            config=BotoConfig(retries={"max_attempts": 2, "mode": "standard"},
                              connect_timeout=2, read_timeout=5))

    @staticmethod
    def _pk(email: str) -> str:
        return "USER#{}".format(email.strip().lower())

    async def create(self, email: str, record: dict) -> bool:
        def _put():
            try:
                self._c.put_item(
                    TableName=self.table,
                    Item={"pk": {"S": self._pk(email)},
                          "sk": {"S": "ACCOUNT"},
                          "doc": {"S": json.dumps(record)}},
                    # Stronger than the Valkey version it replaces: one
                    # conditional write, atomic at the item, so two
                    # simultaneous signups for the same address cannot both
                    # win and cannot leave a half-written record behind.
                    ConditionExpression="attribute_not_exists(pk)")
                return True
            except self._c.exceptions.ConditionalCheckFailedException:
                return False
        return await asyncio.to_thread(_put)

    async def get(self, email: str) -> dict:
        def _get():
            resp = self._c.get_item(
                TableName=self.table,
                Key={"pk": {"S": self._pk(email)}, "sk": {"S": "ACCOUNT"}})
            item = resp.get("Item")
            if not item:
                return {}
            return json.loads(item["doc"]["S"])
        return await asyncio.to_thread(_get)


def make_user_store(redis) -> Optional[UserStore]:
    """Simple Factory, matching make_meta_store and make_safety_filter.

    Unlike make_meta_store this returns a real object on BOTH paths rather
    than None for the default. There is no branch for the caller to make:
    sign-up and sign-in are the same two operations either way, so a Null
    return would only push an `if` into auth.py for no gain.

    None means neither backend is available -- no table configured and no
    Valkey -- which make_verifier turns into a refusal to start.
    """
    if USER_TABLE:
        return DynamoUserStore(USER_TABLE, DDB_ENDPOINT_URL)
    if redis is not None:
        return RedisUserStore(redis)
    return None
