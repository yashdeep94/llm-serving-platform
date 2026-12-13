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
import asyncio
import uuid
from urllib.parse import urlparse
from typing import Optional, Tuple

try:
    import tracing
except Exception:                                      # pragma: no cover
    tracing = None

# How often a CONTINUING outage may re-log. The first degraded op always
# logs; after that this floor stops a Valkey outage from writing one line per
# request, which is its own kind of unreadable.
DEGRADE_LOG_EVERY_S = float(os.environ.get("DEGRADE_LOG_EVERY_S", "30"))


def _emit(fields: dict) -> None:
    """Structured log line, carrying the trace id when there is one.

    limits.py cannot import main.py -- main.py imports limits.py -- so this
    duplicates main.log() rather than calling it. The duplication is small
    and the alternative is this file's most important lines being the only
    ones in the system a trace cannot join.
    """
    out = {"component": "gateway"}
    out.update(fields)
    if tracing is not None:
        try:
            out.update(tracing.log_fields())
        except Exception:
            pass
    out["ts"] = round(time.time(), 3)
    print(json.dumps(out), flush=True)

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
# CORRECTED 2026-12-12: the old note here said 300 tok/s is "3x what the
# published collapse test demands (30 requests x 200 max_tokens over 60 s =
# 100 tok/s)". That collapse test was retired. The current one is 150 arrivals
# over 60 s (load-test/load-test.yml), and the charge is prompt + max_tokens
# (pipeline.py), so ~213 tokens x 150 / 60 s = ~533 tok/s offered. The refill
# is 0.56x that, not 3x.
#
# CAPACITY still binds before the limiter, but by a different mechanism, and it
# is worth stating the real one: a shed request is charged at stage 3 and fully
# REFUNDED when stage 5 rejects it (RateLimit.release -> refund), so its net
# cost is zero. Once admission saturates at ~23 s the bucket refills while the
# system sheds, and the 10,000 burst absorbs the drain before that point
# (~233 tok/s of admitted work x ~23 s = ~5.4k of 10k). So the load test still
# measures the GPU rather than this file.
#
# BURST HAS A FLOOR, and it is not a matter of taste: it must be at least the
# cost of ONE maximal request. A bucket smaller than that is not a budget, it
# is a wall -- the largest legal request can never be afforded no matter how
# long the caller waits, because refill stops at `burst`. 6000 was below that
# floor and made a full-sized conversation permanently un-sendable while
# /v1/quota cheerfully reported a full bucket.
#
# CHANGED, and the floor was wrong a SECOND time. It was computed as
# MAX_INPUT_TOKENS + MAX_OUTPUT_TOKENS = 6144, which is right for /v1/chat
# and WRONG for /v1/agent. The agent path also reserves MAX_CONTEXT_TOKENS
# up front for search results and attachments it has not fetched yet, so a
# maximal agent request costs 4096 + 3500 + 2048 = 9644 against a burst of
# 8000. Measured, on the running stack: a 16,200-character conversation at
# max_tokens=512 returned
#
#     /v1/agent  413 {"requested": 8064, "capacity": 8000}
#     /v1/chat   200
#     /v1/quota  {"balance": 8000, "capacity": 8000}
#
# -- the SAME conversation, refused forever on the product endpoint the UI
# actually calls, served on the frozen one, with the meter reading full. The
# identical failure the paragraph above says was already found and fixed,
# reintroduced by a term nobody added to the sum.
#
# 10000 covers the agent's worst case with headroom. The floor is now
# ASSERTED at startup (see check_burst_floor) rather than left as a comment,
# because a comment has now failed to prevent this twice.
ANON_REFILL_TPS = float(os.environ.get("ANON_REFILL_TPS", "300"))
ANON_BURST_TOKENS = float(os.environ.get("ANON_BURST_TOKENS", "10000"))

# Signed-in callers, bucketed by verified Cognito `sub`. Higher, because the
# identity is not forgeable and the cost is attributable to a real account.
USER_REFILL_TPS = float(os.environ.get("USER_REFILL_TPS", "1000"))
USER_BURST_TOKENS = float(os.environ.get("USER_BURST_TOKENS", "20000"))


def make_store(redis_url: str = ""):
    """A Valkey handle for STORAGE, separate from the limiter's own.

    WHY THIS IS NOT `limiter.redis`. It was, at 29 call sites in main.py --
    uploads, artifacts, the dev signing secret, the analytics stream. Reaching
    through the rate limiter to get at a database is a service locator, and it
    cost two real things rather than only being untidy:

      * With LIMITER_URL set, RemoteLimiter.redis is None BY DESIGN -- it owns
        no Valkey. So the microservice shape could not store an artifact, could
        not accept an upload, and `make_verifier("dev", None)` raised outright:
        LIMITER_URL plus AUTH_MODE=dev refused to boot.

      * The limiter's handle is built with socket_timeout=0.25, which is right
        for a token bucket -- fail fast, fail open, never let a rate limiter
        delay a request. It is badly wrong for storage. A 2.7 MB artifact
        write does not reliably finish inside 250 ms under load, so storage
        inherited a timeout tuned for the opposite goal.

    Two handles to the same server, with the timeouts each job actually wants.
    They are deliberately not pooled together for that reason.
    """
    url = redis_url or REDIS_URL
    if not url or aioredis is None:
        return None
    return aioredis.from_url(
        url, decode_responses=True,
        # 8x the limiter's. Storage would rather be slow than lose a file the
        # user has already been shown a download button for.
        socket_timeout=2.0, socket_connect_timeout=1.0,
    )


def check_burst_floor(max_input: int, max_output: int, max_context: int) -> None:
    """Refuse to start if a bucket is smaller than one maximal request.

    This is an ASSERTION, not a warning, and it is deliberate. A burst below
    the floor does not degrade gracefully -- it makes a class of legal
    requests permanently unserveable while every meter in the system reports
    a healthy, full bucket. There is no log line a user can see and no retry
    that can succeed. Of the two failures, a gateway that will not boot is by
    far the cheaper one to diagnose.

    The constants live in main.py and tools.py, so they are passed in rather
    than imported: limits.py must not import main.py, which imports limits.py.
    """
    floor = max_input + max_context + max_output
    for name, burst in (("ANON_BURST_TOKENS", ANON_BURST_TOKENS),
                        ("USER_BURST_TOKENS", USER_BURST_TOKENS)):
        if burst < floor:
            raise ValueError(
                "{} is {:.0f}, below the floor of {} "
                "(MAX_INPUT_TOKENS {} + MAX_CONTEXT_TOKENS {} + "
                "MAX_OUTPUT_TOKENS {}). A bucket smaller than one maximal "
                "request refuses that request forever while /v1/quota "
                "reports a full balance.".format(
                    name, burst, floor, max_input, max_context, max_output))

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
        self.degraded_ops = 0
        self.expired_leases = 0
        self.last_degraded_at = 0.0
        self._last_degrade_log = 0.0
        self.verified = False
        self.verify_error = ""
        if redis_url and aioredis is not None:
            # SHAPE FIRST, before any I/O. A CloudFormation Fn::GetAtt that
            # resolved to nothing produces "redis://:" -- a URL with no host
            # that from_url() accepts without complaint, because it performs
            # no I/O. That exact string reached production: every limit was
            # off for 45 minutes while startup logged redis_backed: true.
            #
            # This cannot be caught by a connection test alone, because it is
            # a CONFIGURATION fault, not a network one, and it deserves to be
            # named as such rather than reported as "Redis is down".
            host = urlparse(redis_url).hostname
            if not host:
                raise ValueError(
                    "REDIS_URL is set but names no host: {!r}. On AWS this "
                    "means the ElastiCache endpoint was not resolved when the "
                    "task definition was written. Refusing to start, because "
                    "the alternative is serving with the token bucket and "
                    "admission control silently disabled."
                    .format(redis_url))
            self.redis = aioredis.from_url(
                redis_url, decode_responses=True,
                socket_timeout=0.25, socket_connect_timeout=0.25,
            )
            self._take = self.redis.register_script(TAKE_LUA)
            self._give_back = self.redis.register_script(GIVE_BACK_LUA)
            self._acquire = self.redis.register_script(ACQUIRE_LUA)

    @property
    def backed(self) -> bool:
        """CONFIGURED, which is not the same as REACHABLE. See verify().

        This used to be the only signal, and it is the weaker half: aioredis
        .from_url() opens no socket, so this is true the instant a URL exists.
        Startup reported redis_backed: true against an unreachable endpoint
        and nothing contradicted it until the load test came back 150/150.
        """
        return self.redis is not None

    async def verify(self) -> bool:
        """PING, once, at startup. The half that from_url cannot tell you.

        Separate from the fail-open policy on purpose, and the distinction
        is the point: failing open when Redis dies MID-FLIGHT is a deliberate
        availability trade. STARTING UP against a Redis that was never
        reachable is a broken deploy, and quietly serving without limits is
        not a trade anyone chose.
        """
        if self.redis is None:
            return False
        try:
            # Deliberately not the 0.25 s operating timeout. That number is
            # tuned for a hot connection on the request path; a first connect
            # has DNS and a TCP handshake in front of it, and failing this
            # check for being 300 ms slow would be a false alarm that costs a
            # deploy.
            await asyncio.wait_for(self.redis.ping(), timeout=5.0)
            self.verified = True
            self.verify_error = ""
            return True
        except Exception as exc:
            self.verified = False
            self.verify_error = repr(exc)
            return False

    # -- token bucket ------------------------------------------------------
    def _degrade(self, op: str) -> None:
        """Fail-open is a policy, not an accident -- but a silent one is
        indistinguishable from working. Every protection in this file can be
        switched off by a single Redis fault, so each one says so.

        CHANGED, and this was the project's own Result 3 happening inside the
        component that experiment was about. Measured before this rewrite:
        Valkey paused, three requests served with limits entirely OFF,
        /health green throughout, and EXACTLY ONE log line ever produced --
        after which `degraded` stayed true forever, including long after
        recovery. Three separate defects in eight lines:

          1. `_degraded_logged` was never reset, so a second outage an hour
             later logged NOTHING. The first failing op won the label
             permanently and no later one was ever named.
          2. `degraded` was never cleared, so the one operator-visible flag
             was wrong in BOTH directions: silent during the outage, lying
             after it.
          3. The module docstring claimed "both limiters allow the request
             and emit a metric". No metric was emitted -- this was a bare
             print(), so the single line it produced carried no trace, no
             span and no timestamp, and could not be alarmed on.

        Now: edge-triggered with a rate floor so an outage cannot flood the
        log, a counter on every degraded op so the DURATION and VOLUME are
        visible, and the structured logger so the line joins its trace.
        """
        self.degraded_ops += 1
        now = time.time()
        first = not self.degraded
        self.degraded = True
        self.last_degraded_at = now
        if first or (now - self._last_degrade_log) >= DEGRADE_LOG_EVERY_S:
            self._last_degrade_log = now
            _emit({"event": "limiter_degraded", "op": op,
                   "note": "failing open; limits are OFF",
                   "degraded_ops": self.degraded_ops,
                   "first": first})

    def _recovered(self) -> None:
        """Called after any successful Redis op.

        The counterpart to _degrade, and the half that was missing. An
        operator needs to know that limits came BACK, not only that they
        went away -- a dashboard that latches on the first fault is a
        dashboard nobody trusts by the second incident.
        """
        if self.degraded:
            self.degraded = False
            _emit({"event": "limiter_recovered",
                   "degraded_ops": self.degraded_ops,
                   "degraded_for_s": round(time.time() - self.last_degraded_at, 1)})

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
        self._recovered()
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
        self._recovered()
        if not int(granted):
            return False, None, int(inflight)
        return True, lease_id, int(inflight)

    async def renew(self, lease_id: Optional[str]) -> bool:
        """Push a live lease's expiry forward. True if it was still ours.

        WHY THIS HAS TO EXIST. The TTL is INFERENCE_READ_TIMEOUT_S + 30 = 90 s,
        and that number answers the wrong question. The read timeout bounds
        the gap BETWEEN chunks, not the length of the answer -- so a 2048
        token response at 10-35 tok/s legitimately runs 60-205 s while every
        individual read completes in milliseconds. Past 90 s the sweep in
        ACQUIRE_LUA drops the lease, the slot is handed to somebody else, and
        the GPU is over-admitted by exactly the number of long answers in
        flight. `expired_leases` was counting this; nothing was preventing it.

        Raising the TTL instead would be the wrong fix in the other
        direction: the TTL is also what reclaims capacity from a gateway that
        CRASHED, and a 300 s TTL means five minutes of phantom occupancy
        after every crash. A heartbeat keeps the short reclaim window and
        still lets an honest long answer finish.

        XX so a swept lease is never resurrected -- coming back would put the
        set over max_inflight, which is the exact thing it exists to bound.
        GT so a late heartbeat racing a fresh one cannot move the expiry
        BACKWARDS.
        """
        if lease_id is None or self.redis is None or not ADMISSION_ENABLED:
            return False
        try:
            changed = await self.redis.zadd(
                "admit:inflight",
                {lease_id: time.time() + self.lease_ttl_s},
                xx=True, gt=True, ch=True)
        except Exception:
            self._degrade("redis")
            return False
        self._recovered()
        if not changed:
            # Already swept. Deliberately NOT re-added: the slot belongs to
            # whoever acquired it after the sweep, and this request is now
            # running outside admission control. Loud, because that is the
            # state the counter was invented to make visible.
            self.expired_leases += 1
            _emit({"event": "lease_lost_midstream", "lease": lease_id})
            return False
        return True

    async def release(self, lease_id: Optional[str]) -> None:
        if lease_id is None or self.redis is None:
            return
        try:
            removed = await self.redis.zrem("admit:inflight", lease_id)
        except Exception:
            self._degrade("redis")
            return
        self._recovered()
        # ADDED. zrem returning 0 means this lease was ALREADY swept by
        # ACQUIRE_LUA's ZREMRANGEBYSCORE -- the request outlived its own
        # lease and the GPU slot it stood for was handed to someone else
        # while it was still generating.
        #
        # This return value used to be discarded, which is why the condition
        # has never been observed rather than never occurred. It matters
        # because the lease TTL is a fixed INFERENCE_READ_TIMEOUT_S + 30
        # (90 s by default) while a legal max_tokens=2048 request takes
        # 108-205 s at 32-way occupancy -- so under exactly the load
        # admission control exists for, leases expire under live requests,
        # inflight reads low, and MORE work is admitted. Admission control
        # inverts into an amplifier.
        #
        # One counter is not the fix. It is what turns the paragraph above
        # from an argument into a number, which is what the fix needs.
        if not int(removed or 0):
            self.expired_leases += 1
            _emit({"event": "lease_expired_before_release",
                   "lease_ttl_s": self.lease_ttl_s,
                   "expired_leases": self.expired_leases})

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
