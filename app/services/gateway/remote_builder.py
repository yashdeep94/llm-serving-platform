"""Document building, reached over HTTP instead of in process.

STRATEGY, exactly as remote_limits.py does for the limiter -- and this time
the measurements argue FOR using it. Setting BUILDER_URL moves CPU-heavy
document assembly out of the gateway; leaving it unset keeps the monolith.
One environment variable, so the two shapes stay comparable.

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
"""
import base64
import os
from typing import List, Optional

import httpx

import tracing


class RemoteBuilder:
    """Same shape as artifacts.build_all + bundle, one hop away."""

    name = "remote"

    def __init__(self, base_url: str, timeout_s: float = 20.0):
        self.base_url = base_url.rstrip("/")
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
        try:
            resp = await self._client.post(
                "/build", json={"specs": specs, "bundle": True},
                headers=tracing.headers(),
            )
            if resp.status_code != 200:
                return None
            payload = resp.json()
        except Exception:
            return None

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

    async def close(self) -> None:
        await self._client.aclose()


def make_builder_client() -> Optional[RemoteBuilder]:
    """Simple Factory. None means "build in process", which is the default."""
    url = os.environ.get("BUILDER_URL", "").strip()
    return RemoteBuilder(url) if url else None
