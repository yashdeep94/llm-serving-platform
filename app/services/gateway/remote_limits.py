"""The limiter, reached over HTTP instead of in process.

REMOTE PROXY, and the reason the bake-off is believable.

Named precisely, because this file used to say "Strategy" while
ARCHITECTURE.md said "Remote Proxy" and both cannot be the headline. Strategy
is about interchangeable ALGORITHMS behind one interface; what varies here is
not the algorithm -- it is the same Lua against the same Valkey either way --
but WHERE it runs. A stand-in object that presents the real one's interface
and forwards across a process boundary is a Remote Proxy. The choice between
the two is made by a Simple Factory (`make_limiter`), which is the piece that
genuinely does resemble Strategy's selection step.

`Limiter` and `RemoteLimiter` present the same surface -- charge, refund,
peek, acquire, release, inflight, bump, counters, capacity, backed -- so
main.py holds one of them in one variable and never learns which. Switching
the whole system between a monolith and a two-service deployment is therefore
setting LIMITER_URL, and nothing else changes: same routes, same pipeline,
same Lua, same Valkey.

That matters for the measurement. If the microservice variant needed its own
branch of the gateway, any latency difference could be the branch rather than
the architecture, and the comparison would prove nothing. Here the only
difference between the two runs is where the function call lands.

It is also the honest version of the design argument. People reach for
microservices to get a seam; the seam is an interface, and an interface is
free. You can have the boundary without buying the network.

FAILING OPEN, AND WHY IT IS WORSE HERE
---------------------------------------
In-process, `Limiter` fails open when VALKEY is unreachable -- one dependency,
and losing it degrades every caller equally. Out of process there are now TWO
ways to lose the limiter: Valkey can be down, or the limiter service can be.
The second one is new, it is caused entirely by the split, and it fails open
the same way -- which is to say the system silently stops enforcing its own
capacity limit because a container it did not used to need went away.

That is not a bug in this file. It is the cost of the split, written down.
"""
import os
from typing import Optional, Tuple

import httpx

import limits


class RemoteLimiter:
    """Same interface as limits.Limiter, one network hop further away."""

    def __init__(self, base_url: str, timeout_s: float = 2.0,
                 max_inflight: int = 0, lease_ttl_s: int = 0):
        self.base_url = base_url.rstrip("/")
        self.max_inflight = max_inflight
        self.lease_ttl_s = lease_ttl_s
        self.degraded = False
        # Mirrors Limiter's surface so /debug/config reads the same keys in
        # both architectures. The remote limiter cannot observe lease expiry
        # -- that happens inside the limiter service -- so it reports zero
        # rather than omitting the field and 500-ing the console.
        self.degraded_ops = 0
        self.last_degraded_at = 0.0
        self.expired_leases = 0
        # One pooled client for the life of the process. A client per call
        # would open a new TCP connection per request and the benchmark would
        # be measuring connection setup, which is a mistake rather than an
        # architecture.
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout_s,
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )

    # -- plumbing -----------------------------------------------------------
    async def _post(self, path: str, payload: Optional[dict] = None) -> Optional[dict]:
        try:
            resp = await self._client.post(path, json=payload or {})
            if resp.status_code != 200:
                self.degraded = True
                return None
            self.degraded = False
            return resp.json()
        except Exception:
            self.degraded = True
            return None

    async def _get(self, path: str) -> Optional[dict]:
        try:
            resp = await self._client.get(path)
            if resp.status_code != 200:
                self.degraded = True
                return None
            self.degraded = False
            return resp.json()
        except Exception:
            self.degraded = True
            return None

    # -- the Limiter surface ------------------------------------------------
    @property
    def backed(self) -> bool:
        # Optimistic on purpose: reporting "not backed" would make the gateway
        # swap in NoopRateLimiter at startup and never try again, so one slow
        # start of the limiter service would disable rate limiting for the
        # life of the process.
        return not self.degraded

    @property
    def redis(self):
        # Nothing here owns a Valkey handle, and nothing needs one to.
        #
        # This used to be the hole in the microservice shape: main.py reached
        # through the limiter for generic storage at 29 call sites, so with
        # LIMITER_URL set, uploads and artifacts had nowhere to go and
        # `make_verifier("dev", None)` raised outright -- LIMITER_URL plus
        # AUTH_MODE=dev would not boot. The gateway now opens its own handle
        # (limits.make_store), which is what it should always have done:
        # storage is not the rate limiter's business.
        #
        # Kept returning None rather than deleted, because `backed` and the
        # rest of this surface mirror Limiter and a missing attribute would
        # be a different failure from an honest "I have no Valkey".
        return None

    def capacity(self, authenticated: bool) -> int:
        # Read from config rather than asked over the wire: it is a constant,
        # and a round trip to learn a constant on every request would be an
        # unfair thing to charge the microservice variant with.
        return (limits.USER_BURST_TOKENS if authenticated
                else limits.ANON_BURST_TOKENS)

    async def charge(self, identity: str, authenticated: bool,
                     tokens: int) -> Tuple[bool, int, int]:
        body = await self._post("/charge", {
            "identity": identity, "authenticated": authenticated, "tokens": tokens})
        if body is None:
            return True, -1, 0          # fail open, as in process
        return bool(body["allowed"]), int(body["remaining"]), int(body["retry_after"])

    async def refund(self, identity: str, authenticated: bool, tokens: int) -> None:
        await self._post("/refund", {
            "identity": identity, "authenticated": authenticated, "tokens": tokens})

    async def peek(self, identity: str, authenticated: bool) -> Optional[dict]:
        body = await self._post("/peek", {
            "identity": identity, "authenticated": authenticated})
        return None if body is None else body.get("state")

    async def acquire(self) -> Tuple[bool, Optional[str], int]:
        body = await self._post("/acquire")
        if body is None:
            return True, None, -1       # fail open
        if not body["granted"]:
            return False, None, int(body["inflight"])
        return True, body.get("lease_id"), int(body["inflight"])

    async def renew(self, lease_id: Optional[str]) -> bool:
        """Mirrors Limiter.renew so the two shapes stay swappable.

        Returns False on an unreachable limiter, which is the fail-OPEN
        choice this whole class makes: the request keeps generating. The
        in-process Limiter does the same, so the behaviour under a limiter
        outage does not depend on which shape is deployed."""
        if lease_id is None:
            return False
        body = await self._post("/renew", {"lease_id": lease_id})
        return bool(body and body.get("renewed"))

    async def release(self, lease_id: Optional[str]) -> None:
        if lease_id is None:
            return
        await self._post("/release", {"lease_id": lease_id})

    async def inflight(self) -> int:
        body = await self._get("/inflight")
        return -1 if body is None else int(body["inflight"])

    async def bump(self, name: str) -> None:
        await self._post("/bump", {"name": name})

    async def counters(self) -> dict:
        return await self._get("/counters") or {}

    async def close(self) -> None:
        await self._client.aclose()


def make_limiter(max_inflight: int, lease_ttl_s: int):
    """Simple Factory over the two deployment shapes.

    LIMITER_URL set -> the two-service deployment. Unset -> the monolith.
    One environment variable is the entire difference between the
    architectures being compared, which is the only way the comparison is
    worth anything.
    """
    url = os.environ.get("LIMITER_URL", "").strip()
    if url:
        return RemoteLimiter(url, max_inflight=max_inflight,
                             lease_ttl_s=lease_ttl_s)
    return limits.Limiter(
        redis_url=limits.REDIS_URL,
        max_inflight=max_inflight,
        lease_ttl_s=lease_ttl_s,
    )
