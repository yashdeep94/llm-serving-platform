"""Shared-state rate limiting and admission control.

ADDED in this project. The class stack shipped a `RateLimiter` hook whose only
implementation returned None (allow everything) and no admission control at
all, so an unbounded queue formed in front of the model and the ALB turned it
into 504s at 60 seconds.

Two features live here, and they exist for different reasons:

  TokenBucket        protects the system from ONE noisy client.
                     Charged in TOKENS, not requests -- one request can cost
                     50 tokens or 5,000, so counting requests prices the wrong
                     thing.

  AdmissionLease     protects every client from the system being oversubscribed.
                     Bounds how many requests may be in flight at once so that
                     an accepted request still finishes inside the ALB's idle
                     timeout. Beyond the bound: 429 with Retry-After.

The distinction matters when reading the metrics. A 429 from the bucket means
"you, specifically, are asking for too much." A 429 from admission means "the
system is full." Only the second one is the capacity story.

WHY SHARED STATE IS NOT OPTIONAL
--------------------------------
Both are correctness bugs the moment the gateway runs more than one task, which
autoscaling guarantees:

    in-process token bucket   -> N tasks enforce N x the intended limit
    in-process admission count -> N tasks admit N x the intended depth

So the counters live in Redis (ElastiCache Valkey), not in the process.

AND WHY NOT A BARE INCR/DECR
----------------------------
If a gateway task dies between INCR and DECR, the counter never comes back
down and capacity disappears permanently -- a leak that looks exactly like
degrading hardware. AdmissionLease is therefore a sorted set of LEASES scored
by expiry: a lease from a dead task simply ages out. Correctness does not
depend on anyone remembering to release.

FAILURE POLICY: FAIL OPEN
-------------------------
If Redis is unreachable, both limiters allow the request and emit a metric.
Deliberate: Redis is a protective layer, and a protective layer that takes the
whole service down with it when it fails has made things worse, not better.
The alternative (fail closed) turns a cache outage into a total outage.
"""
import json
import os
import secrets
import time
import uuid
from typing import Optional, Tuple

try:  # redis is optional so the module still imports for local/unit runs
    import redis.asyncio as aioredis
except ImportError:  # pragma: no cover
    aioredis = None


# ----------------------------------------------------------------------------
# Configuration -- every value is a `-c` knob so it can be moved for a demo
# without a code change. Defaults are derived in design/13_final-design.md §4.
# ----------------------------------------------------------------------------
REDIS_URL = os.environ.get("REDIS_URL", "")

# Anonymous (unauthenticated) callers, bucketed by source IP.
# 300 tok/s is 3x what the published collapse test demands (30 requests x 200
# max_tokens over 60 s = 100 tok/s), so CAPACITY binds before the limiter does
# and the load test measures the GPU rather than this file.
#
# BURST HAS A FLOOR, and it is not a matter of taste: it must be at least the
# cost of ONE maximal request (MAX_INPUT_TOKENS + MAX_OUTPUT_TOKENS, 6144 by
# default). A bucket smaller than that is not a budget, it is a wall -- the
# largest legal request can never be afforded no matter how long the caller
# waits, because refill stops at `burst`. 6000 was below that floor and made
# a full-sized conversation permanently un-sendable while /v1/quota cheerfully
# reported a full bucket.
ANON_REFILL_TPS = float(os.environ.get("ANON_REFILL_TPS", "300"))
ANON_BURST_TOKENS = float(os.environ.get("ANON_BURST_TOKENS", "8000"))

# Signed-in callers, bucketed by verified Cognito `sub`. Higher, because the
# identity is not forgeable and the cost is attributable to a real account.
USER_REFILL_TPS = float(os.environ.get("USER_REFILL_TPS", "1000"))
USER_BURST_TOKENS = float(os.environ.get("USER_BURST_TOKENS", "20000"))

# Admission. See §4: queue_depth_max is derived from the ALB idle timeout, not
# picked. ADMISSION_MAX_INFLIGHT is the running batch plus the queue we are
# willing to let form behind it.
QUEUE_DEPTH_MAX = int(os.environ.get("QUEUE_DEPTH_MAX", "30"))
RETRY_AFTER_S = int(os.environ.get("RETRY_AFTER_S", "10"))

RATE_LIMIT_ENABLED = os.environ.get("RATE_LIMIT_ENABLED", "true").lower() == "true"
ADMISSION_ENABLED = os.environ.get("ADMISSION_ENABLED", "true").lower() == "true"


# ----------------------------------------------------------------------------
# Token bucket
# ----------------------------------------------------------------------------
# Lua, because "read, compute, write" across three round trips is a race and
# the race is exactly what a flooding client wins. Redis runs a script
# atomically, so refill-and-charge is one indivisible step.
#
# KEYS[1] bucket key
# ARGV[1] refill tokens/sec   ARGV[2] burst capacity
# ARGV[3] tokens requested    ARGV[4] now (epoch seconds, float)
# returns {allowed(0|1), remaining, retry_after_seconds}
# Returned as retry_after_s when a request costs more than the bucket can ever
# hold. A 429 + Retry-After tells a client "wait, then try again"; when the
# charge exceeds `burst` that advice is false forever, and a well-behaved
# client obeying it retries until it gives up. Callers turn this into a 413.
UNSATISFIABLE = -1

TAKE_LUA = """
local key   = KEYS[1]
local rate  = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local want  = tonumber(ARGV[3])
local now   = tonumber(ARGV[4])

local state = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts     = tonumber(state[2])
if tokens == nil then tokens = burst; ts = now end

tokens = math.min(burst, tokens + (now - ts) * rate)

local allowed = 0
local retry = 0
if tokens >= want then
  allowed = 1
  tokens = tokens - want
else
  retry = math.ceil((want - tokens) / rate)
end

redis.call('HSET', key, 'tokens', tokens, 'ts', now)
-- Idle buckets evaporate. TTL is the time to refill from empty, after which
-- the bucket is indistinguishable from a brand new one anyway.
redis.call('EXPIRE', key, math.ceil(burst / rate) + 60)
return {allowed, math.floor(tokens), retry}
"""

# Refund is separate and NOT part of TAKE: a request is charged its full
# max_tokens up front and refunded the unused remainder when it finishes.
# Charging on completion instead would make an in-flight request free, and a
# client that never finishes requests would never be charged at all.
#
# KEYS[1] bucket key
# ARGV[1] tokens to return    ARGV[2] burst capacity
GIVE_BACK_LUA = """
local key   = KEYS[1]
local give  = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local tokens = tonumber(redis.call('HGET', key, 'tokens'))
if tokens == nil then return 0 end
redis.call('HSET', key, 'tokens', math.min(burst, tokens + give))
return 1
"""


# ----------------------------------------------------------------------------
# Admission leases
# ----------------------------------------------------------------------------
# A sorted set whose members are lease ids and whose scores are expiry times.
# Every acquire first sweeps anything already expired, so a lease held by a
# task that has since been killed costs us capacity for at most its TTL.
#
# KEYS[1] lease set key
# ARGV[1] now   ARGV[2] max inflight   ARGV[3] lease id   ARGV[4] ttl seconds
# returns {granted(0|1), inflight_after}
ACQUIRE_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local cap = tonumber(ARGV[2])
local id  = ARGV[3]
local ttl = tonumber(ARGV[4])

redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
local inflight = redis.call('ZCARD', key)
if inflight >= cap then
  return {0, inflight}
end
redis.call('ZADD', key, now + ttl, id)
redis.call('EXPIRE', key, math.ceil(ttl) + 60)
return {1, inflight + 1}
"""


class Limiter:
    """Both limiters behind one object, so main.py has one dependency.

    This class is the MECHANISM -- the Redis-backed bucket and lease store
    that both limiters share. It is not itself a Strategy and has no sibling;
    the Strategy that selects between a real limiter and a Noop one lives in
    main.py (RateLimiter / NoopRateLimiter / TokenBucketRateLimiter), and that
    is what makes `RATE_LIMIT_ENABLED=false` a deploy-time knob rather than a
    code change, and how the "before" half of a Break demo is produced.
    """

    def __init__(self, redis_url: str, max_inflight: int, lease_ttl_s: float):
        self.max_inflight = max_inflight
        self.lease_ttl_s = lease_ttl_s
        self.redis = None
        self._take = None
        self._give_back = None
        self._acquire = None
        self.degraded = False
        self._degraded_logged = False
        if redis_url and aioredis is not None:
            self.redis = aioredis.from_url(
                redis_url, decode_responses=True,
                socket_timeout=0.25, socket_connect_timeout=0.25,
            )
            self._take = self.redis.register_script(TAKE_LUA)
            self._give_back = self.redis.register_script(GIVE_BACK_LUA)
            self._acquire = self.redis.register_script(ACQUIRE_LUA)

    @property
    def backed(self) -> bool:
        return self.redis is not None

    # -- token bucket ------------------------------------------------------
    def _degrade(self, op: str) -> None:
        """Fail-open is a policy, not an accident -- but a silent one is
        indistinguishable from working. Every protection in this file can be
        switched off by a single Redis fault, so each one says so once."""
        self.degraded = True
        if not self._degraded_logged:
            self._degraded_logged = True
            print(json.dumps({"component": "gateway", "event": "limiter_degraded",
                              "op": op, "note": "failing open; limits are OFF"}),
                  flush=True)

    async def charge(self, identity: str, authenticated: bool,
                     tokens: int) -> Tuple[bool, int, int]:
        """Reserve `tokens` against `identity`.

        Returns (allowed, remaining, retry_after_s). Fails open."""
        if not RATE_LIMIT_ENABLED or self._take is None:
            return True, -1, 0
        rate = USER_REFILL_TPS if authenticated else ANON_REFILL_TPS
        burst = USER_BURST_TOKENS if authenticated else ANON_BURST_TOKENS
        # A charge larger than the bucket itself can never be paid: refill is
        # capped at `burst`, so waiting does not help and the retry_after the
        # Lua would compute assumes a balance the bucket cannot reach. Say so
        # here instead of emitting a 429 the client will honour forever.
        if tokens > burst:
            return False, int(burst), UNSATISFIABLE
        key = "bucket:{}:{}".format("user" if authenticated else "ip", identity)
        try:
            allowed, remaining, retry = await self._take(
                keys=[key], args=[rate, burst, tokens, time.time()]
            )
        except Exception:
            self._degrade("charge")
            return True, -1, 0
        return bool(int(allowed)), int(remaining), int(retry)

    def capacity(self, authenticated: bool) -> int:
        """The most any single request may cost this class of caller."""
        return int(USER_BURST_TOKENS if authenticated else ANON_BURST_TOKENS)

    async def refund(self, identity: str, authenticated: bool, tokens: int) -> None:
        """Return the tokens a request reserved but did not use."""
        if tokens <= 0 or not RATE_LIMIT_ENABLED or self._give_back is None:
            return
        burst = USER_BURST_TOKENS if authenticated else ANON_BURST_TOKENS
        key = "bucket:{}:{}".format("user" if authenticated else "ip", identity)
        try:
            await self._give_back(keys=[key], args=[tokens, burst])
        except Exception:
            self._degrade("redis")

    async def peek(self, identity: str, authenticated: bool) -> Optional[dict]:
        """Read a bucket's balance WITHOUT charging it.

        This exists so the UI can show the user their remaining budget. A rate
        limit the user can see coming is a feature; one that fires silently is
        a punishment. Refill is computed lazily here rather than stored, which
        is why there is no timer anywhere in this file."""
        if not RATE_LIMIT_ENABLED or self.redis is None:
            return None
        rate = USER_REFILL_TPS if authenticated else ANON_REFILL_TPS
        burst = USER_BURST_TOKENS if authenticated else ANON_BURST_TOKENS
        key = "bucket:{}:{}".format("user" if authenticated else "ip", identity)
        try:
            state = await self.redis.hmget(key, "tokens", "ts")
        except Exception:
            self._degrade("redis")
            return None
        tokens, ts = state[0], state[1]
        if tokens is None:
            balance = burst            # never seen: a full bucket
        else:
            elapsed = max(time.time() - float(ts or 0), 0)
            balance = min(burst, float(tokens) + elapsed * rate)
        return {
            "balance": int(balance),
            "capacity": int(burst),
            "refill_per_second": rate,
            "authenticated": authenticated,
        }

    # -- admission ---------------------------------------------------------
    async def acquire(self) -> Tuple[bool, Optional[str], int]:
        """Take an in-flight lease. Returns (granted, lease_id, inflight)."""
        if not ADMISSION_ENABLED or self._acquire is None:
            return True, None, -1
        lease_id = uuid.uuid4().hex
        try:
            granted, inflight = await self._acquire(
                keys=["admit:inflight"],
                args=[time.time(), self.max_inflight, lease_id, self.lease_ttl_s],
            )
        except Exception:
            self._degrade("redis")
            return True, None, -1
        if not int(granted):
            return False, None, int(inflight)
        return True, lease_id, int(inflight)

    async def release(self, lease_id: Optional[str]) -> None:
        if lease_id is None or self.redis is None:
            return
        try:
            await self.redis.zrem("admit:inflight", lease_id)
        except Exception:
            self._degrade("redis")

    async def inflight(self) -> int:
        """Current depth, for /debug and for the queue-position hint the UI
        shows instead of an unexplained wait."""
        if self.redis is None:
            return -1
        try:
            await self.redis.zremrangebyscore("admit:inflight", "-inf", time.time())
            return int(await self.redis.zcard("admit:inflight"))
        except Exception:
            self._degrade("redis")
            return -1

    # -- counters ----------------------------------------------------------
    # Shared, not per-process. During the demo the gateway may be running more
    # than one task, and a counter held in one process would under-report by
    # exactly the factor that matters -- the ops panel would show a third of
    # the sheds while claiming to show all of them.
    COUNTERS = ("admitted", "shed", "rate_limited")

    async def bump(self, name: str) -> None:
        if self.redis is None:
            return
        try:
            await self.redis.hincrby("counters", name, 1)
        except Exception:
            self._degrade("redis")

    async def counters(self) -> dict:
        if self.redis is None:
            return {}
        try:
            raw = await self.redis.hgetall("counters")
        except Exception:
            self._degrade("redis")
            return {}
        return {k: int(v) for k, v in (raw or {}).items() if k in self.COUNTERS}

    async def reset_counters(self) -> None:
        """So a demo run starts from zero instead of from the morning's tests."""
        if self.redis is None:
            return
        try:
            await self.redis.delete("counters")
        except Exception:
            self._degrade("redis")

    async def close(self) -> None:
        if self.redis is not None:
            await self.redis.aclose()


# ---------------------------------------------------------------------------
# Identity: TWO questions, not one
# ---------------------------------------------------------------------------
# There used to be a single `client_identity` here, and both the rate limiter
# and the artifact store keyed off it. That conflated two questions that want
# OPPOSITE properties:
#
#   "who do I CHARGE?"  must be hard to change. If a caller can mint a fresh
#                       identity at will, the quota is advisory. So anonymous
#                       callers are billed by source IP -- awkward to change,
#                       which is exactly the point.
#
#   "who OWNS this?"    must be hard to COLLIDE. An IP is shared by everyone
#                       behind one NAT, so keying ownership on it put a whole
#                       office into one bucket: each of them could list and
#                       download the others' generated documents. Measured on
#                       the local stack -- a browser with cleared storage and
#                       no history showed eight files belonging to a different
#                       session on the same IP.
#
# Billing wants few identities, ownership wants many. One key cannot be both,
# so there are two. The anonymous owner key is a random id in an httpOnly
# cookie: a browser cannot read it, clearing it loses your own files rather
# than gaining anyone else's, and it NEVER touches the quota -- so the obvious
# attack (clear the cookie for a fresh allowance) buys nothing.
OWNER_COOKIE = "capstone_owner"
OWNER_COOKIE_MAX_AGE = 60 * 60 * 24 * 365


def billing_identity(request) -> Tuple[str, bool]:
    """Who is being charged, and is that identity trustworthy?

    The class stack trusted `user_id` from the request body -- free text any
    caller can set to anything, so the limit was evaded by typing a different
    name. That is the professor's "Spoofable User IDs" problem, and it is why
    the body's user_id is used for LOGGING only and never for billing.

    Anonymous callers are bucketed by source IP, taken from the LAST entry of
    X-Forwarded-For. The last entry is the one the ALB appended itself; every
    earlier entry was sent by the client and is forgeable. Reading the FIRST
    entry -- the common mistake -- hands every attacker an unlimited supply of
    identities.

    Signed-in callers are bucketed by a verified Cognito `sub`, which is not
    forgeable at all. That hook is wired in request.state by the auth
    dependency when Cognito is enabled; until then everything is anonymous.
    """
    sub = getattr(request.state, "auth_sub", None)
    if sub:
        return sub, True
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[-1].strip(), False
    return (request.client.host if request.client else "unknown"), False


def owner_identity(request) -> Tuple[str, bool]:
    """Whose files are these?

    Signed in: the verified `sub`, so the files follow the account to any
    device. Anonymous: the per-browser cookie id, minted by the middleware in
    main.py and already on request.state by the time any route runs.

    The `anon:` prefix is not decoration. Owner keys from the two tiers share
    one keyspace in Valkey, and a signed-in `sub` is also a hex string -- the
    prefix makes it impossible for a minted cookie value to ever name a real
    account's bucket.
    """
    sub = getattr(request.state, "auth_sub", None)
    if sub:
        return sub, True
    anon = getattr(request.state, "owner_id", None)
    if anon:
        return "anon:{}".format(anon), False
    # No middleware ran -- a direct ASGI call in a test, or a route mounted
    # outside the app. Fall back to the billing key rather than to a value
    # that would be shared by every such caller.
    return "anon:{}".format(billing_identity(request)[0]), False


def new_owner_id() -> str:
    """An opaque per-browser id. 128 bits, so collisions are not a thing."""
    return secrets.token_hex(16)


# The old name, kept pointing at BILLING on purpose.
#
# Ownership was the behaviour that changed, so anything still calling the old
# name should get the old semantics rather than silently acquiring new ones.
client_identity = billing_identity
