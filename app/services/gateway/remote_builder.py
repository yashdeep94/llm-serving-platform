"""Document building, reached over HTTP instead of in process.

REMOTE PROXY, exactly as remote_limits.py is for the limiter -- and this
time the measurements argue FOR using it. Setting BUILDER_URL moves CPU-heavy
document assembly out of the gateway; leaving it unset keeps the monolith.
One environment variable, so the two shapes stay comparable.

The name matters here for the same reason it does there: the document
assembly is identical code either side of the hop, so nothing about the
ALGORITHM varies. What varies is the address. See remote_limits.py.

FAILING CLOSED, NOT OPEN -- AND WHY THAT IS THE OPPOSITE OF THE LIMITER
-----------------------------------------------------------------------
RemoteLimiter fails OPEN: if the limiter is unreachable the request proceeds
unprotected, because refusing every request would be worse than not enforcing
a quota for a moment.

This fails CLOSED: if the builder is unreachable the files simply do not
appear, and the answer is delivered without them. That asymmetry is the whole
reason this is the safe thing to extract. A missing file is visible to the
one user who asked for it and costs them a retry. A missing rate limit is
invisible to everyone and costs the system its capacity.

The answer itself is never lost either way. Building happens after the model
has finished, so a builder outage degrades one feature rather than the
product.

CIRCUIT BREAKER
---------------
A builder that is STOPPED and one that is HUNG fail very differently, and
only the first was cheap. A stopped container refuses the connection in
under a millisecond -- measured at 6.97 s versus 6.89 s for a healthy
request, which is to say free. A hung one holds the full 20 s timeout, and
it does that for every request, so one wedged builder turns a degraded
feature into a 20 s wait on every answer that mentions a file.

So failures are counted, and after FAILURE_THRESHOLD in a row the breaker
opens and calls return None immediately for OPEN_FOR_S. One trial request
is let through after that (half-open); if it succeeds the breaker closes.

The choice of state is worth stating: the breaker is PER PROCESS, in memory,
not shared through Valkey. Shared state would trip faster across the fleet,
but it would also make document building depend on the store whose outage
the limiter already has to survive -- and the failure it protects against is
a local one, since each gateway task holds its own connection pool to the
builder. A per-task breaker is the smaller coupling.
"""
import base64
import os
import time
from typing import List, Optional

import httpx

import tracing


class RemoteBuilder:
    """Same shape as artifacts.build_all + bundle, one hop away."""

    name = "remote"

    # Three, not one: a single timeout is a blip, and opening on it would
    # drop files for a builder that is merely busy.
    FAILURE_THRESHOLD = 3
    OPEN_FOR_S = 15.0

    def __init__(self, base_url: str, timeout_s: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self._failures = 0
        self._open_until = 0.0
        # Counters, so an operator can tell "the builder is down" from "the
        # model produced no files" without reading the stream of log lines.
        self.trips = 0
        self.short_circuited = 0
        # Generous relative to the limiter's 2 s: this is 40 ms of python-docx
        # per file plus a zip, and a timeout tuned for a token-bucket read
        # would turn every large document into a failure.
        self._client = httpx.AsyncClient(
            base_url=self.base_url, timeout=timeout_s,
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )

    async def build_all(self, specs: List[dict]) -> Optional[List[dict]]:
        """Returns records WITH the bundle already appended, or None on failure.

        None rather than [] on purpose: an empty list is a legitimate result
        (nothing was buildable) and the caller must be able to tell that apart
        from the builder being down, or an outage would be logged as the model
        having produced nothing.
        """
        if self._blocked():
            self.short_circuited += 1
            return None
        try:
            resp = await self._client.post(
                "/build", json={"specs": specs, "bundle": True},
                headers=tracing.headers(),
            )
            if resp.status_code != 200:
                self._failed()
                return None
            payload = resp.json()
        except Exception:
            self._failed()
            return None
        self._succeeded()

        records = []
        for item in payload.get("records", []):
            record = {k: v for k, v in item.items() if k != "data_b64"}
            if "data_b64" in item:
                try:
                    record["data"] = base64.b64decode(item["data_b64"])
                except Exception:
                    continue
            records.append(record)
        return records

    async def extract(self, filename: str, data: bytes, url: str = ""):
        """Text out of an upload, parsed somewhere that holds no credentials.

        Returns one of three things, and the caller must tell them apart:

            ("ok",     text)    parsed
            ("reject", message) the FILE is unreadable -- a 400, the user's
                                problem, and the sentence is for them
            None                the SERVICE is unreachable

        The distinction matters more here than it does for build_all. A
        rejected file and an unavailable parser look identical to a user
        staring at a failed upload, and only one of them is worth paging
        anybody about.

        HOW THE BYTES TRAVEL, AND WHY THAT CHANGED.

        `url` wins when it is given: a presigned GET the service fetches for
        itself. Otherwise the bytes go inline as base64 in JSON.

        This file used to argue the opposite, and the argument was wrong
        twice. It said a presigned handoff "would give the parser an S3
        credential, which is precisely what was being taken away from it."
        A credential is standing authority over a bucket; a presigned GET is
        a signed capability for ONE key, expiring in a minute. Handing over
        the bytes grants the parser strictly MORE than handing over a URL to
        the same bytes, so the security argument pointed the wrong way.

        And the inline design had a ceiling nobody measured. An ALB caps the
        request body to a Lambda target at 1 MB -- the same documented limit
        as the response, which this code already budgets for. Base64 inflates
        by 4/3, so uploads above ~786 KB were answered 413 by the ALB before
        the function was ever invoked, against a documented 8 MB limit. The
        gateway read that as "service unreachable" and failed closed, so a
        file that was merely too big was reported as an outage.
        """
        if self._blocked():
            self.short_circuited += 1
            return None
        try:
            payload_out = {"filename": filename}
            if url:
                payload_out["url"] = url
            else:
                payload_out["data_b64"] = base64.b64encode(data).decode("ascii")
            resp = await self._client.post(
                "/extract", json=payload_out, headers=tracing.headers(),
            )
            # Status BEFORE body. A load balancer that rejects its target's
            # response answers in HTML, and parsing that first turns a 502
            # into a JSON decode error -- which this method reports as "the
            # service is unreachable". It was reachable. It answered.
            if resp.status_code not in (200, 400):
                self._failed()
                return None
            payload = resp.json()
        except Exception:
            self._failed()
            return None

        if resp.status_code == 400 and "error" in payload:
            # A file this parser cannot read is a SUCCESSFUL call. Counting it
            # as a failure would trip the breaker on a user uploading three
            # scanned PDFs and take the service down for everyone else.
            self._succeeded()
            return ("reject", payload["error"])
        if resp.status_code != 200:
            self._failed()
            return None
        self._succeeded()
        return ("ok", payload.get("text", ""))

    # -- breaker -----------------------------------------------------------
    def _blocked(self) -> bool:
        """True while the breaker is open.

        Reading the clock here rather than on a timer is what makes the
        half-open state free: the first call after OPEN_FOR_S has elapsed
        simply finds the window expired and goes through. If it fails, the
        count is already at the threshold and the window reopens."""
        return time.monotonic() < self._open_until

    def _failed(self) -> None:
        self._failures += 1
        if self._failures >= self.FAILURE_THRESHOLD:
            if not self._blocked():
                self.trips += 1
            self._open_until = time.monotonic() + self.OPEN_FOR_S

    def _succeeded(self) -> None:
        # Reset the count, not just the window. Leaving it at the threshold
        # would make the next single failure re-open immediately, so one
        # unlucky request after a recovery would undo the recovery.
        self._failures = 0
        self._open_until = 0.0

    def state(self) -> dict:
        return {"open": self._blocked(), "failures": self._failures,
                "trips": self.trips, "short_circuited": self.short_circuited}

    async def close(self) -> None:
        await self._client.aclose()


def make_builder_client() -> Optional[RemoteBuilder]:
    """Simple Factory. None means "build in process", which is the default."""
    url = os.environ.get("BUILDER_URL", "").strip()
    return RemoteBuilder(url) if url else None
