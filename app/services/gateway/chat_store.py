"""Conversations that follow the ACCOUNT instead of the browser.

WHAT WAS WRONG
--------------
Conversations lived in one localStorage key, `capstone.sessions.v1`, with no
identity in it. Two consequences, and the second is the serious one:

  * Sign in on a second device and your history is simply not there. The
    account is real -- it has a verified `sub`, it owns artifacts, it has its
    own token bucket -- but the one thing a user actually notices, their
    chats, was the one thing tied to a browser profile instead.

  * On a shared machine, sign out as A and in as B, and B opens the app
    looking at A's conversations -- and the first autosave writes B's edits
    over them. Nothing in the client ever asked whose chats those were.

The second is a data-leak bug, not a missing feature, and it is fixed on the
client regardless of this module: the storage key is now namespaced by
identity. This module is the other half -- the part that makes the account
mean something across devices.

WHY THE SAME TABLE
------------------
Single-table design, which is what the key schema in meta_store.py was
already set up for:

    pk = "OWNER#<owner>"   sk = "ART#<artifact_id>"      a generated file
    pk = "OWNER#<owner>"   sk = "CHAT#<session_id>"      a conversation

Both access patterns are "everything for this one owner", so a second table
would buy a second thing to provision, a second set of permissions and a
second cost line, in exchange for nothing. `begins_with` on the sort key
separates them, and loading only chats is one Query that never reads an
artifact record.

The table name still comes from ARTIFACT_TABLE. It is named for its first
use rather than its contents, which is a small untidiness -- but the stack
and dev/provision.py both already pass it, and inventing STATE_TABLE as an
alias would mean two names for one table, which is worse than one imperfect
name.

SIGNED-IN ONLY, DELIBERATELY
----------------------------
Anonymous owners are a per-browser cookie. Syncing them would cost a write
for every drive-by visitor and buy nothing a cookie does not already do --
the cookie IS the browser. So an anonymous session stays local, and the
client is told so rather than left to guess (`/v1/chats` answers
`{"enabled": false}`).

RECONCILIATION: LAST WRITER WINS, PER CHAT
------------------------------------------
Each conversation carries `updated_at` and the newer copy replaces the older
one, chat by chat rather than wholesale. The cost is honest and worth
stating: two tabs typing into the SAME conversation will lose one side's
tail, because the loser is a whole chat and not a message range.

The alternative -- appending messages and merging by id -- survives that
case, and it is the right answer for a product. It needs a per-message sort
key, a tombstone for deletes and a compaction story, which is a conversation
sync engine rather than a feature of a capstone. Naming the trade is more
useful here than half-building the larger thing.

SIZE
----
A DynamoDB item is capped at 400 KB and a conversation grows without limit,
so the cap is enforced here rather than discovered in production: the stored
copy keeps the most recent messages that fit in MAX_CHAT_BYTES and drops
older ones. The LOCAL copy is never truncated. That ordering matters -- the
browser you typed it in keeps everything, and sync degrades to "recent
history on your other devices" instead of failing outright.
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

import meta_store

# Conversations outlive files on purpose. An artifact is a derived thing the
# user can regenerate; a conversation is the thing they wrote. A year is long
# enough that nobody meets it in the life of this project, and bounded enough
# that the table cannot grow forever on abandoned accounts.
CHAT_RETENTION_DAYS = int(os.environ.get("CHAT_RETENTION_DAYS", "365"))

# Well under the 400 KB item ceiling, with room for the JSON envelope and
# the attribute names. ~60 long turns.
MAX_CHAT_BYTES = int(os.environ.get("MAX_CHAT_BYTES", "300000"))

# One owner cannot pin unbounded storage. The sidebar shows far fewer than
# this; the cap exists so an automated client cannot.
MAX_CHATS_PER_OWNER = int(os.environ.get("MAX_CHATS_PER_OWNER", "200"))


def fit(messages: List[dict], limit: int = MAX_CHAT_BYTES) -> List[dict]:
    """The newest messages that fit, oldest dropped first.

    Returns a list, never raises, and never returns more than it was given.
    Dropping from the FRONT is the only choice that keeps a conversation
    readable: a chat missing its beginning still makes sense, one missing its
    end is just lost.
    """
    kept: List[dict] = []
    used = 0
    for m in reversed(messages):
        size = len(json.dumps(m, separators=(",", ":")))
        if kept and used + size > limit:
            break
        kept.append(m)
        used += size
    kept.reverse()
    return kept


class ChatStore:
    """Where a signed-in user's conversations live."""

    name = "none"
    enabled = False

    async def put(self, owner: str, chat: dict) -> None:
        raise NotImplementedError

    async def list(self, owner: str, limit: int = MAX_CHATS_PER_OWNER) -> List[dict]:
        raise NotImplementedError

    async def delete(self, owner: str, chat_id: str) -> None:
        raise NotImplementedError


class DynamoChatStore(ChatStore):
    """Off the event loop, for the same reason as the other two stores:
    boto3 is synchronous and this runs in a process serving SSE streams."""

    name = "dynamodb"
    enabled = True

    def __init__(self, table: str, endpoint_url: str = "",
                 retention_days: int = CHAT_RETENTION_DAYS):
        if boto3 is None:
            raise RuntimeError("chat sync is configured but boto3 is not installed")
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
    def _sk(chat_id: str) -> str:
        return "CHAT#{}".format(chat_id)

    async def put(self, owner: str, chat: dict) -> None:
        record = dict(chat)
        record["messages"] = fit(record.get("messages") or [])
        item = {
            "pk": {"S": self._pk(owner)},
            "sk": {"S": self._sk(record["id"])},
            "doc": {"S": json.dumps(record, separators=(",", ":"))},
            "ttl": {"N": str(int(time.time()) + self.retention_s)},
        }
        await asyncio.to_thread(self._c.put_item, TableName=self.table, Item=item)

    async def list(self, owner: str, limit: int = MAX_CHATS_PER_OWNER) -> List[dict]:
        def _q():
            resp = self._c.query(
                TableName=self.table,
                KeyConditionExpression="pk = :p AND begins_with(sk, :s)",
                ExpressionAttributeValues={":p": {"S": self._pk(owner)},
                                           ":s": {"S": "CHAT#"}},
                Limit=limit)
            now = time.time()
            out = []
            for item in resp.get("Items", []):
                # TTL sweeps within up to 48 h rather than at the second, so
                # the read path checks too. Same rule as the artifact index.
                if int(item.get("ttl", {}).get("N", "0")) < now:
                    continue
                out.append(json.loads(item["doc"]["S"]))
            out.sort(key=lambda c: c.get("updatedAt", 0), reverse=True)
            return out
        return await asyncio.to_thread(_q)

    async def delete(self, owner: str, chat_id: str) -> None:
        await asyncio.to_thread(
            self._c.delete_item, TableName=self.table,
            Key={"pk": {"S": self._pk(owner)}, "sk": {"S": self._sk(chat_id)}})


def make_chat_store() -> Optional[ChatStore]:
    """Simple Factory. None means "the client keeps its own chats".

    None rather than a Null Object, matching make_meta_store: the client has
    to KNOW, because the difference is visible to the user. A no-op store
    would let the UI promise "your chats are on your account" and then lose
    them, which is the one failure worth refusing to hide.
    """
    if meta_store.ARTIFACT_TABLE:
        return DynamoChatStore(meta_store.ARTIFACT_TABLE,
                               meta_store.DDB_ENDPOINT_URL)
    return None
