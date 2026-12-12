"""Request correlation across processes.

WHY THIS ARRIVES WITH THE SECOND SERVICE AND NOT AFTER IT
----------------------------------------------------------
In one process, "which request did this log line come from" is answerable by
reading downwards. The moment a request crosses into another container that
stops being true, and the usual symptom is an incident where three services
all logged something plausible and nobody can prove the lines belong to the
same request. Retrofitting correlation afterwards means retrofitting it into
every log call that already exists, so it goes in with the split rather than
after it.

X-AMZN-TRACE-ID, NOT A HOMEMADE HEADER
--------------------------------------
    Root=1-63f1a0b2-5b1c9f0e4d3a2b1c0f9e8d7c;Parent=53995c3f42cd8ad8;Sampled=1

This is the format the ALB already injects on the way in, and the one X-Ray
reads. Inventing an `X-Request-Id` instead would mean the ALB's access logs
and the application's logs carried different identifiers for the same request
-- two correlation schemes, correlating with each other through nothing.

Honouring an INCOMING Root matters as much as generating one. A trace that
starts afresh at the gateway cannot be joined to the load balancer entry that
caused it, which is exactly the hop you want when the question is whether
slowness was upstream.

CONTEXTVARS, NOT A PARAMETER
----------------------------
`log()` is called from perhaps forty places, several inside generators and
background tasks. Threading a trace id through all of them as an argument
would be a large diff and a permanent tax on every new call site. A
ContextVar is inherited by tasks created from the current context, which is
exactly the propagation rule wanted: a task spawned to serve a request stays
inside that request's trace, and the analytics task scheduled from `settle`
carries it too.

WHAT THIS IS NOT
----------------
It is correlation, not full distributed tracing: there are ids and parentage,
but no spans, no timings and nothing is shipped to X-Ray. That is deliberate
for now -- correlation is the part that pays for itself immediately and works
with nothing but the logs you already collect, and it is also the part that
has to be right before spans are worth anything. The production upgrade is
OpenTelemetry through the ADOT collector, which can ingest this header's
context; see experiments/README.md.
"""
import contextvars
import os
import random
import time
from typing import Optional

TRACE_HEADER = "X-Amzn-Trace-Id"

# The sampling decision is carried, not made per service: every service on a
# request must agree, or a trace arrives at the collector with holes in it.
TRACE_SAMPLE_RATE = float(os.environ.get("TRACE_SAMPLE_RATE", "1.0"))

#: Current request's trace context. Empty dict when outside a request, which
#: is the case at import, in the metrics poller, and in tests.
_current: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "trace_context", default={})


def _hex(n_bytes: int) -> str:
    return "%0*x" % (n_bytes * 2, random.getrandbits(n_bytes * 8))


def new_root() -> str:
    """A new X-Ray root id: 1-{unix time, hex}-{96 random bits}.

    The timestamp is part of the format rather than decoration -- X-Ray uses
    it to decide which time bucket to look in, and a root with a fabricated
    timestamp is a trace you cannot find in the console.
    """
    return "1-%08x-%s" % (int(time.time()), _hex(12))


def new_span() -> str:
    """A 64-bit span id, the unit X-Ray calls a segment."""
    return _hex(8)


def parse(header: Optional[str]) -> dict:
    """Read an inbound trace header. Tolerant on purpose.

    A malformed header must never fail a request. Anything unparseable is
    treated as absent and a fresh trace begins, because losing correlation on
    one request is a smaller problem than refusing it.
    """
    out: dict = {}
    if not header:
        return out
    for part in header.split(";"):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip().lower()
        value = value.strip()
        if key in ("root", "parent", "sampled") and value:
            out[key] = value
    return out


def begin(header: Optional[str] = None) -> dict:
    """Start this service's span, continuing an inbound trace if there is one."""
    inbound = parse(header)
    root = inbound.get("root") or new_root()
    if "sampled" in inbound:
        sampled = inbound["sampled"] == "1"
    else:
        sampled = random.random() < TRACE_SAMPLE_RATE
    ctx = {
        "root": root,
        # This service's own span. The inbound Parent becomes our parent, so
        # the call graph reconstructs without anyone sending it explicitly.
        "span": new_span(),
        "parent": inbound.get("parent"),
        "sampled": sampled,
    }
    _current.set(ctx)
    return ctx


def current() -> dict:
    return _current.get()


def header_value() -> Optional[str]:
    """The header to send on an OUTBOUND call.

    Parent is OUR span, not the one we received: the downstream service is
    our child, not our sibling. Getting this backwards produces a trace that
    renders as a flat list and loses the one thing a trace is for -- seeing
    which call is inside which.
    """
    ctx = _current.get()
    if not ctx:
        return None
    return "Root=%s;Parent=%s;Sampled=%s" % (
        ctx["root"], ctx["span"], "1" if ctx.get("sampled") else "0")


def headers(extra: Optional[dict] = None) -> dict:
    """Outbound headers with the trace attached, for httpx calls."""
    out = dict(extra or {})
    value = header_value()
    if value:
        out[TRACE_HEADER] = value
    return out


def log_fields() -> dict:
    """What every log line should carry.

    Short keys and the SHORT form of the root. The full root is 35 characters
    and would be the widest column in every log line for the life of the
    project; the last 12 hex digits are unique enough to grep a single run
    and the full value is still on the request's own first line.
    """
    ctx = _current.get()
    if not ctx:
        return {}
    root = ctx.get("root", "")
    return {
        "trace": root.rsplit("-", 1)[-1][-12:] if root else "",
        "span": ctx.get("span", ""),
    }
