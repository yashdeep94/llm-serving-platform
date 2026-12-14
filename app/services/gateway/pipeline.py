"""The admission pipeline -- Chain of Responsibility, for real this time.

WHY THIS FILE EXISTS
--------------------
The five checks in front of the model (output budget, input budget, rate limit,
input safety,
admission) were written twice: once inline in /v1/chat and again in /v1/agent.
Identical logic, two copies, and the second one already differed -- the agent
path refunded the token reservation by hand, which is the sort of thing that
stays correct exactly until someone adds a fifth check.

So they are objects now, in a list, and both endpoints run the same list.

WHAT THE PATTERN BUYS HERE, BEYOND TIDINESS
-------------------------------------------
Each link may answer on its own, and the chain stops at the first that does.
That is the textbook half. The half that matters operationally is UNWINDING:

    a stage that TAKES something (a token reservation, a sequence lease) must
    give it back if a LATER stage rejects the request.

Inline, that was a manual refund call that had to be remembered at every exit
point. Here each stage declares its own `release`, the chain calls them in
reverse on rejection, and adding a fifth stage cannot leak a resource because
nobody has to remember anything.

ORDERING IS A DESIGN DECISION, NOT AN ACCIDENT
----------------------------------------------
Stages run cheapest-first so work is rejected as early as possible:

    1. OutputBudget  one integer comparison, no I/O
    2. InputBudget   counts the prompt, no I/O
    3. RateLimit     one Redis round trip, no model involvement
    4. InputSafety   a string scan
    5. Admission     Redis, and the gate in front of the GPU

    CHEAPEST-FIRST HAS ONE DELIBERATE EXCEPTION, and it is stage 3 before
    stage 4. A string scan is cheaper than a Redis round trip, so cost
    ordering alone would put InputSafety first. The bucket goes first anyway
    because it is the only stage that bounds the WORK OF EVERY STAGE BEHIND
    IT: under a flood, a scan that runs before the bucket runs on every
    request that arrives, and the thing it is scanning is attacker-controlled
    input of attacker-chosen length.

    The cost of that choice is real and worth naming: a prompt that trips the
    safety filter has already paid a charge and will pay a refund, so probing
    costs the system two Redis operations and costs the prober nothing. The
    alternative -- not refunding a safety block, so probing is billed -- is
    defensible and is the change to make if probing is ever observed.

Getting this backwards is not hypothetical. An earlier version ran RateLimit
before OutputBudget, so a request with max_tokens=99999 reserved its full
budget, drained the caller's bucket, and returned a 429 that explained the
wrong problem -- and because a rejected charge never reached the refund path,
one malformed request locked a client out for ten minutes.
"""
import time
from typing import Awaitable, Callable, List, Optional

from fastapi.responses import JSONResponse

import tools


class Context:
    """What the stages share. Deliberately small: a stage that needs more than
    this is probably doing something that belongs in a handler."""

    __slots__ = ("req", "request", "identity", "authenticated", "lease",
                 "reserved", "input_charged", "context_allowance", "inflight",
                 "arrived", "admitted_at", "refused_by", "endpoint")

    def __init__(self, req, request, context_allowance: int = 0,
                 endpoint: str = "chat"):
        self.req = req
        self.request = request
        # "chat" or "agent". Carried here rather than passed to the analytics
        # call because emit_refusal is handed a Context and nothing else, and
        # because every timing below means something different on the two
        # endpoints -- a lake column that mixes them is a column nobody can
        # take a percentile of.
        self.endpoint = endpoint
        # When the request reached the chain, which is the only honest start
        # for a latency metric. TotalMs used to be measured from AFTER
        # PIPELINE.run returned, so everything this chain does -- five Redis
        # round trips for the bucket and the lease, plus the input safety
        # scan -- was invisible to the number the dashboard plots. A degraded
        # Redis would have slowed every request while the latency metric
        # stayed flat, which is precisely when it most needs to move.
        self.arrived = time.time()
        # Tokens of retrieved material this request is allowed to bolt on
        # later. The /v1/agent path assembles search results and attachments
        # AFTER the cheap checks have run, so the budget has to be claimed up
        # front and handed back once the real size is known -- exactly how
        # max_tokens is handled. Without it, retrieval was free prefill.
        self.context_allowance = context_allowance
        self.identity = None
        self.authenticated = False
        self.lease = None
        self.reserved = 0
        # What the prompt cost at the bucket. Held separately from `reserved`
        # because it is NOT refundable: the prefill happens whether or not the
        # request goes on to generate anything.
        # Set only when RateLimit PASSES, so it stays 0 for a request refused
        # by OutputBudget, InputBudget or the bucket itself. analytics reports
        # those rows as null rather than 0 -- a prompt nobody priced and an
        # empty prompt are not the same thing.
        self.input_charged = 0
        self.inflight = -1
        # When Admission GRANTED the lease, i.e. when this request took a GPU
        # slot. `arrived` to here means DIFFERENT THINGS on the two endpoints
        # and the difference is deliberate:
        #
        #   /v1/chat   the chain runs start to finish, so this is the chain's
        #              own cost -- bucket round trips and the safety scan.
        #   /v1/agent  the chain is split around the router and the web
        #              search (main.py runs it stop_before="admission", then
        #              searches, then start_at="admission"), so this ALSO
        #              spans a model round trip and a network call. That is
        #              the point: holding a slot across someone else's
        #              latency is the thing admission control exists to
        #              avoid. The cost is that the number is not comparable
        #              across endpoints, which is why the row carries
        #              `endpoint` and why any percentile must group by it.
        #
        # Stays None for a request the chain REFUSED -- it never took a slot
        # -- so admission_wait_ms is null on every refusal row.
        self.admitted_at = None
        # Which stage refused this request, by name, or None if none did.
        # The chain already knew this and only ever logged it; carrying it
        # on the context is what lets the usage lake record WHY a request
        # was refused rather than omit the request entirely.
        self.refused_by = None


class Stage:
    name = "stage"

    async def handle(self, ctx: Context) -> Optional[JSONResponse]:
        """Return None to pass the request along, or a response to end it."""
        raise NotImplementedError

    async def release(self, ctx: Context) -> None:
        """Give back whatever `handle` took. Called in reverse order when a
        later stage rejects. Must be safe to call when nothing was taken."""
        return None


class OutputBudget(Stage):
    """One request may not ask for an unbounded number of tokens.

    The class stack declared max_tokens as `ge=1` with no ceiling -- one of the
    two gaps its README names on purpose. An unbounded max_tokens is a sequence
    slot held for an unbounded time, which no amount of admission control
    downstream can fix."""

    name = "output_budget"

    def __init__(self, max_output_tokens: int, log):
        self.max_output_tokens = max_output_tokens
        self.log = log

    async def handle(self, ctx):
        if ctx.req.max_tokens <= self.max_output_tokens:
            return None
        self.log(event="budget_rejected", user_id=ctx.req.user_id,
                 requested=ctx.req.max_tokens)
        return JSONResponse(
            {"error": "max_tokens_too_large",
             "reason": "max_tokens exceeds the per-request output budget",
             "limit": self.max_output_tokens},
            status_code=400,
        )


def estimate_input_tokens(req) -> int:
    """Roughly how many tokens the prompt is, without tokenizing it.

    Deliberately not a real tokenizer call. Loading a tokenizer into the
    gateway to price a request would put model-sized work in front of the
    model, which is the thing this chain exists to avoid.

    Four characters per token is the usual English ratio. It is only an
    estimate and it drifts low on dense structured text like minified JSON,
    so the budget below sits well under the engine's own --max-model-len
    rather than right against it, and vLLM stays the authoritative check."""
    chars = sum(len(m.content) + len(m.role) for m in req.messages)
    return chars // tools.CHARS_PER_TOKEN + 1


class InputBudget(Stage):
    """One request may not submit an unbounded PROMPT.

    The sibling of OutputBudget, and the gap OutputBudget left open. Capping
    max_tokens caps DECODE and says nothing about PREFILL. A 500 KB prompt
    with max_tokens=1 cleared OutputBudget, cost about one token at the bucket
    -- which priced output only -- and still held a sequence slot through a
    very long prefill. A request that is cheap to buy and expensive to serve
    is precisely what admission control exists to refuse.

    vLLM would reject the prompt eventually, since prompt + output must fit
    --max-model-len. But it rejects AFTER the request has taken a slot, and
    reports it as an upstream failure. Rejecting here costs nothing and says
    what actually went wrong."""

    name = "input_budget"

    def __init__(self, max_input_tokens: int, log):
        self.max_input_tokens = max_input_tokens
        self.log = log

    async def handle(self, ctx):
        estimated = estimate_input_tokens(ctx.req)
        if estimated <= self.max_input_tokens:
            return None
        self.log(event="input_budget_rejected", user_id=ctx.req.user_id,
                 estimated_input_tokens=estimated)
        return JSONResponse(
            {"error": "input_too_large",
             "reason": "the conversation exceeds the per-request input budget",
             "limit": self.max_input_tokens,
             "estimated": estimated},
            status_code=413,
        )


class RateLimit(Stage):
    """Protects the system from ONE noisy client, charged in tokens.

    TAKES a reservation, so it also implements release().

    The limiter arrives as a callable, not an instance. The chain is built once
    at import, but the limiter it should use can be replaced afterwards -- a
    Break scenario swapping in a no-op, or a test injecting a fake backend.
    Capturing the instance would bind the chain to whatever existed at import
    and silently ignore every later swap."""

    name = "rate_limit"

    def __init__(self, get_rate_limiter: Callable[[], object]):
        self.get_rate_limiter = get_rate_limiter

    async def handle(self, ctx):
        # Charge PREFILL AND DECODE. Pricing output alone made a 500 KB prompt
        # with max_tokens=1 almost free, which was the cheapest way to occupy
        # the GPU this gateway offered -- the limiter could not see the only
        # expensive thing about such a request.
        prompt_cost = estimate_input_tokens(ctx.req) + ctx.context_allowance
        charge = prompt_cost + ctx.req.max_tokens
        rejection = await self.get_rate_limiter().check(
            ctx.req, ctx.request, charge)
        if rejection is None:
            ctx.reserved = charge
            ctx.input_charged = prompt_cost
        return rejection

    async def release(self, ctx):
        if ctx.reserved:
            await self.get_rate_limiter().refund(ctx.request, ctx.reserved)
            ctx.reserved = 0


class InputSafety(Stage):
    name = "input_safety"

    def __init__(self, get_filter: Callable[[], object], emit, log):
        # A callable, not the filter itself: SAFETY_MODE is a deploy-time knob
        # and the Break scenarios swap the filter at runtime.
        self.get_filter = get_filter
        self.emit = emit
        self.log = log

    async def handle(self, ctx):
        reason = self.get_filter().check_input(
            [m.model_dump() for m in ctx.req.messages])
        if not reason:
            return None
        self.emit(SafetyBlocks=1)
        self.log(event="safety_block", stage="input",
                 user_id=ctx.req.user_id, reason=reason)
        return JSONResponse({"error": "blocked", "reason": reason},
                            status_code=400)


class Admission(Stage):
    """The gate in front of the GPU.

    Everything above protects the system from one client; this protects every
    client from the system being oversubscribed. Beyond the bound the queue
    would outlive the load balancer's idle timeout and the caller would get a
    504 -- the balancer giving up on us. A 429 here is us deciding instead."""

    name = "admission"

    def __init__(self, get_limiter: Callable[[], object], retry_after_s: int,
                 emit, log):
        self.get_limiter = get_limiter
        self.retry_after_s = retry_after_s
        self.emit = emit
        self.log = log

    async def handle(self, ctx):
        limiter = self.get_limiter()
        granted, lease, inflight = await limiter.acquire()
        ctx.inflight = inflight
        if not granted:
            self.emit(Shed=1, InFlight=inflight)
            await limiter.bump("shed")
            self.log(event="admission_rejected", user_id=ctx.req.user_id,
                     inflight=inflight, max_inflight=limiter.max_inflight)
            return JSONResponse(
                {"error": "at_capacity",
                 "reason": "the system is at capacity; this request was shed "
                           "rather than queued behind a timeout",
                 "retry_after_s": self.retry_after_s,
                 "inflight": inflight},
                status_code=429,
                headers={"Retry-After": str(self.retry_after_s)},
            )
        ctx.lease = lease
        ctx.admitted_at = time.time()
        self.emit(InFlight=inflight)
        await limiter.bump("admitted")
        return None

    async def release(self, ctx):
        if ctx.lease:
            await self.get_limiter().release(ctx.lease)
            ctx.lease = None


class Pipeline:
    def __init__(self, stages: List[Stage]):
        self.stages = stages

    async def run(
        self,
        ctx: Context,
        stop_before: Optional[str] = None,
        start_at: Optional[str] = None,
    ) -> Optional[JSONResponse]:
        """Run the chain, or a slice of it. On rejection, unwind everything
        already taken -- release() is safe when nothing was.

        The slice arguments exist for /v1/agent, which must run the cheap
        checks BEFORE it searches the web (no point paying for a network round
        trip on a request we are about to refuse) but must not hold a sequence
        lease DURING that search (a lease represents GPU occupancy, and the GPU
        is idle while we wait on a search API). So it runs everything up to
        admission, searches, then runs admission."""
        names = {st.name for st in self.stages}
        for named in (start_at, stop_before):
            if named is not None and named not in names:
                # Silently doing nothing here is the worst option available: an
                # unmatched start_at runs NO checks and returns allow, and an
                # unmatched stop_before runs the whole chain, holding a GPU
                # lease across a web search. A stage rename would turn a typo
                # into a disabled admission gate with no symptom.
                raise ValueError("unknown pipeline stage: %r" % (named,))
        reached = start_at is None
        for stage in self.stages:
            if start_at is not None and stage.name == start_at:
                reached = True
            if not reached:
                continue
            if stop_before is not None and stage.name == stop_before:
                break
            response = await stage.handle(ctx)
            if response is not None:
                # Recorded BEFORE unwind, which resets what the stages took.
                ctx.refused_by = stage.name
                await self.unwind(ctx)
                return response
        return None

    async def unwind(self, ctx: Context) -> None:
        """Release everything. Used when a request fails AFTER the chain has
        passed it -- an upstream error, or a client that disconnects."""
        for stage in reversed(self.stages):
            await stage.release(ctx)
