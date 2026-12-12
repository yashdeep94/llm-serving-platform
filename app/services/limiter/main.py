"""The rate limiter and admission controller, extracted into its own service.

THIS EXISTS TO BE MEASURED, NOT TO BE SHIPPED.

The claim under test is that splitting this gateway into microservices costs
more than it returns. Asserting that in a design document is cheap and
unfalsifiable, so the split is built instead and both shapes are run under the
same load. experiments/ has the harness and the numbers.

WHY THE LIMITER IS THE RIGHT THING TO EXTRACT
---------------------------------------------
It is the most favourable split available, which is what makes the test fair:

  * it is on the hot path of EVERY request, so any cost shows up immediately
    rather than hiding in a rarely-taken branch
  * it is genuinely self-contained -- one dependency (Valkey), no shared
    memory with the rest of the gateway, a small and obvious interface
  * it is the kind of thing people really do extract, because "rate limiting
    as a service" is a product category

If the split loses here, it loses everywhere else in this codebase too.

WHY IT IMPORTS limits.py RATHER THAN REIMPLEMENTING IT
-------------------------------------------------------
Because the question is what the HOP costs, not what a rewrite costs. The Lua
scripts, the bucket arithmetic and the lease sweep are identical on both sides
of the comparison -- byte for byte, the same module -- so the only difference
the benchmark can see is the network round trip, the serialisation, and the
extra failure mode. Any other arrangement would be measuring my ability to
rewrite a token bucket twice.

It also makes the honest point about microservices: a well-factored module is
already a service boundary. Extracting it is a deployment decision, not a
design one, and `limits.py` was a clean seam before this file existed.
"""
import os
import sys

from fastapi import FastAPI
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, "/app/gateway")

import limits  # noqa: E402  (after the path fix-up, by necessity)


MAX_INFLIGHT = int(os.environ.get("MAX_INFLIGHT", "12"))
LEASE_TTL_S = int(os.environ.get("LEASE_TTL_S", "90"))

limiter = limits.Limiter(
    redis_url=limits.REDIS_URL,
    max_inflight=MAX_INFLIGHT,
    lease_ttl_s=LEASE_TTL_S,
)

app = FastAPI(title="limiter-service")


class ChargeBody(BaseModel):
    identity: str
    authenticated: bool
    tokens: int


class RefundBody(BaseModel):
    identity: str
    authenticated: bool
    tokens: int


class PeekBody(BaseModel):
    identity: str
    authenticated: bool


class ReleaseBody(BaseModel):
    lease_id: str = ""


class BumpBody(BaseModel):
    name: str


@app.get("/health")
async def health():
    return {"status": "ok", "backed": limiter.backed}


@app.post("/charge")
async def charge(body: ChargeBody):
    allowed, remaining, retry = await limiter.charge(
        body.identity, body.authenticated, body.tokens
    )
    return {"allowed": allowed, "remaining": remaining, "retry_after": retry}


@app.post("/refund")
async def refund(body: RefundBody):
    await limiter.refund(body.identity, body.authenticated, body.tokens)
    return {"ok": True}


@app.post("/peek")
async def peek(body: PeekBody):
    return {"state": await limiter.peek(body.identity, body.authenticated)}


@app.post("/acquire")
async def acquire():
    granted, lease_id, inflight = await limiter.acquire()
    return {"granted": granted, "lease_id": lease_id, "inflight": inflight}


@app.post("/renew")
async def renew(body: ReleaseBody):
    """Heartbeat for a lease held by a stream that is still generating.

    Same body as /release, deliberately: both identify a lease and nothing
    else, and a second model would be two things to keep in step."""
    return {"renewed": await limiter.renew(body.lease_id or None)}


@app.post("/release")
async def release(body: ReleaseBody):
    await limiter.release(body.lease_id or None)
    return {"ok": True}


@app.get("/inflight")
async def inflight():
    return {"inflight": await limiter.inflight()}


@app.post("/bump")
async def bump(body: BumpBody):
    await limiter.bump(body.name)
    return {"ok": True}


@app.get("/counters")
async def counters():
    return await limiter.counters()


@app.get("/capacity")
async def capacity(authenticated: bool = False):
    return {"capacity": limiter.capacity(authenticated)}
