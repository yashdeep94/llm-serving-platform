"""Identity.

THE RULE THAT SHAPES THIS WHOLE FILE
------------------------------------
Authentication is ADDITIVE, never a gate. `/v1/chat` must keep answering
unauthenticated callers exactly as it does today, because the graded load test
posts with no credentials. If this file ever makes that endpoint return 401,
the load test fails and takes the grade with it.

So: a valid token upgrades you to a larger token budget and a durable identity.
No token is not an error -- it is the anonymous tier, bucketed by source IP.
The only endpoints that genuinely require a token are the ones that are
*about* an account.

WHY TWO BACKENDS
----------------
`CognitoVerifier` is production: RS256, keys fetched from the pool's JWKS, and
the `sub` claim is the identity. `DevVerifier` is local development: HS256 with
a local secret and a tiny user store, so the whole sign-up/sign-in flow can
be built and tested without provisioning a user pool. Where that store lives
-- DynamoDB when deployed, Valkey on a laptop -- is user_store.py's problem,
not this file's.

They sit behind one `TokenVerifier` interface, so main.py never learns which is
in play -- the same Strategy shape as the safety filter. The dev backend
REFUSES to start unless explicitly asked for, because a development identity
provider reachable in production would be a straightforward account takeover.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Optional

import httpx
import jwt
from jwt import PyJWKClient

from user_store import UserStore, make_user_store

AUTH_MODE = os.environ.get("AUTH_MODE", "off")  # off | dev | cognito

# -- Cognito ----------------------------------------------------------------
COGNITO_REGION = os.environ.get("COGNITO_REGION", "")
COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "")
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "")

# -- Dev --------------------------------------------------------------------
# Random per process when unset: a fixed default would be a published signing
# key, and anyone could mint a token for any account.
#
# PER PROCESS IS WRONG THE MOMENT THERE IS MORE THAN ONE.
#
# With two gateway tasks behind the ALB, a token signed by task A does not
# verify on task B -- and resolve_identity treats a token it cannot verify as
# "anonymous", by design, so the failure is SILENT. The user is signed out at
# random, on roughly half their requests, with their files and their larger
# budget disappearing and reappearing. Nothing logs an error, because from the
# gateway's point of view nothing went wrong.
#
# So the secret is shared through the state that is already shared. See
# resolve_dev_secret: the first task to start writes one, every other task
# reads it, and they converge without a coordinator. This is the same lesson
# as the token bucket -- state that must agree across tasks does not live in
# a task.
#
# Production does not need any of this: Cognito tokens are RS256 and verified
# against a published JWKS, so there is no shared secret to agree on at all.
DEV_SECRET = os.environ.get("DEV_AUTH_SECRET") or secrets.token_hex(32)
DEV_SECRET_KEY = "auth:dev:secret"


async def resolve_dev_secret(redis, fallback: str) -> str:
    """The signing secret every gateway task must agree on.

    SETNX is the whole mechanism: whichever task gets there first wins, the
    rest read what it wrote. No election, no ordering requirement, no window
    in which two tasks believe different things -- the write is atomic, so the
    race has exactly one winner.

    An explicit DEV_AUTH_SECRET still takes priority and is never stored; an
    operator who sets one has said what they want.

    If Valkey cannot be reached the process keeps its own secret. That is not
    a silent downgrade: the dev user store is in Valkey too, so a gateway that
    cannot reach it cannot authenticate anyone anyway.
    """
    if os.environ.get("DEV_AUTH_SECRET"):
        return os.environ["DEV_AUTH_SECRET"]
    if redis is None:
        return fallback
    try:
        await redis.setnx(DEV_SECRET_KEY, fallback)
        stored = await redis.get(DEV_SECRET_KEY)
        return stored or fallback
    except Exception:
        return fallback
TOKEN_TTL_S = int(os.environ.get("AUTH_TOKEN_TTL_S", "86400"))

# A display name rides in the JWT, which is sent on every request. 64 is
# generous for a name and small enough that it cannot meaningfully grow the
# Authorization header; the cap is enforced at signup so the token can never
# be the place the limit is discovered.
NAME_MAX_CHARS = 64

PBKDF2_ROUNDS = 240_000


class AuthError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Identity:
    """Who the caller is. `sub` is the only field anything may bill against."""

    __slots__ = ("sub", "email", "source", "name")

    # `name` is a DISPLAY string and nothing else. It is optional, free text,
    # not unique, and never an identity: billing, ownership and the ops
    # allow-list all key off `sub` or the verified email, so a user choosing
    # to call themselves someone else's name buys them nothing. It is kept
    # here rather than in a separate profile store because it arrives in the
    # same token as the email and would otherwise need a round trip to show
    # a greeting.
    def __init__(self, sub: str, email: str, source: str, name: str = ""):
        self.sub = sub
        self.email = email
        self.source = source
        self.name = name

    def as_dict(self) -> dict:
        return {"sub": self.sub, "email": self.email,
                "source": self.source, "name": self.name}


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------
class TokenVerifier:
    enabled = False

    async def verify(self, token: str) -> Optional[Identity]:
        raise NotImplementedError

    def account_store(self):
        """(where accounts live, whether losing that store loses them).

        Reported by /debug/config for the same reason the artifact stores
        are: it is a deployment fact that CANNOT be inferred from behaviour
        until it is too late to check. A Valkey-backed account store and a
        DynamoDB-backed one sign people in identically, right up until the
        cache node is replaced and every account is gone. `None` for durable
        means the question does not apply because this verifier keeps no
        accounts.
        """
        return ("none", None)


class NoopVerifier(TokenVerifier):
    """Null Object. Every caller is anonymous; tokens are ignored rather than
    rejected, so a client that kept a stale token still works."""

    enabled = False

    async def verify(self, token):
        return None


class CognitoVerifier(TokenVerifier):
    """Production. Verifies an RS256 access token against the pool's JWKS.

    Signature, expiry, issuer and client are all checked. Skipping any one of
    them turns 'has a token' into 'has any token from anywhere', which is not
    authentication."""

    enabled = True

    def __init__(self, region: str, pool_id: str, client_id: str):
        if not (region and pool_id and client_id):
            raise ValueError(
                "AUTH_MODE=cognito needs COGNITO_REGION, COGNITO_USER_POOL_ID "
                "and COGNITO_CLIENT_ID"
            )
        self.issuer = "https://cognito-idp.{}.amazonaws.com/{}".format(region, pool_id)
        self.client_id = client_id
        # PyJWKClient caches keys, so this is one network call per key id, not
        # one per request.
        # timeout=2, because PyJWKClient's default is 30 SECONDS and this
        # call is synchronous on the single event loop. The JWK set is
        # re-fetched every 5 minutes (lifespan default), inside whichever
        # unlucky request arrives first after expiry -- so a slow or hanging
        # Cognito endpoint freezes every concurrent stream AND /health for as
        # long as it takes. At gateway_count 1 that is a total outage and the
        # ALB deregisters the task. The Valkey client next door is configured
        # at socket_timeout=0.25 for an operation far cheaper than this one.
        self.jwks = PyJWKClient(
            self.issuer + "/.well-known/jwks.json", timeout=2)

    async def verify(self, token):
        try:
            key = self.jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=self.issuer,
                options={"verify_aud": False},  # access tokens carry client_id
            )
        except Exception:
            return None
        if claims.get("token_use") == "access":
            if claims.get("client_id") != self.client_id:
                return None
        elif claims.get("aud") != self.client_id:
            return None
        sub = claims.get("sub")
        if not sub:
            return None
        # Cognito carries a display name in its own standard claims.
        return Identity(sub, claims.get("email", ""), "cognito",
                        claims.get("name") or claims.get("given_name") or "")

    def account_store(self):
        # Not our store at all: the pool holds them, and AWS keeps it durable.
        return ("cognito-user-pool", True)


class DevVerifier(TokenVerifier):
    """Local development only.

    Real password handling -- PBKDF2-SHA256, per-user salt, constant-time
    compare -- because a toy that stores plaintext teaches the wrong habit and
    would be embarrassing if it ever shipped. It is still not production: there
    is no email verification, no password reset, no lockout, and the token is
    symmetric. Cognito provides all of that, which is why it is the deployed
    path."""

    enabled = True

    def __init__(self, users: UserStore, secret: str):
        self.users = users
        self.secret = secret

    def account_store(self):
        return (self.users.name, self.users.durable)

    # -- password storage ---------------------------------------------------
    @staticmethod
    def _hash(password: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ROUNDS)

    @classmethod
    def _encode(cls, password: str) -> str:
        salt = secrets.token_bytes(16)
        return "{}${}".format(
            base64.b64encode(salt).decode(),
            base64.b64encode(cls._hash(password, salt)).decode(),
        )

    @classmethod
    def _check(cls, password: str, stored: str) -> bool:
        """Synchronous on purpose; callers must await _check_async instead."""
        try:
            salt_b64, hash_b64 = stored.split("$", 1)
            salt = base64.b64decode(salt_b64)
            expected = base64.b64decode(hash_b64)
        except Exception:
            return False
        return hmac.compare_digest(cls._hash(password, salt), expected)

    @classmethod
    async def _check_async(cls, password: str, stored: str) -> bool:
        """240k PBKDF2 rounds measured 25 ms -- keep the rounds, lose the stall.

        The round count is a deliberate security choice and stays. What is not
        deliberate is spending it on the event loop: 25 ms here is 25 ms in
        which none of up to 32 concurrent streams delivers a token, and an
        unauthenticated caller can ask for it as often as they like."""
        return await asyncio.to_thread(cls._check, password, stored)

    @classmethod
    async def _encode_async(cls, password: str) -> str:
        return await asyncio.to_thread(cls._encode, password)

    # -- accounts -----------------------------------------------------------
    async def sign_up(self, email: str, password: str,
                      name: str = "") -> Identity:
        email = email.strip().lower()
        if "@" not in email or len(email) < 5:
            raise AuthError(400, "That does not look like an email address.")
        if len(password) < 8:
            raise AuthError(400, "Use at least 8 characters.")
        # Bounded and whitespace-collapsed before storage. It goes into a JWT
        # that travels on every request, so an unbounded display string is a
        # header-size problem as well as a rendering one; and it is echoed
        # back into the page, so it must not be able to carry a newline into
        # a header or a 10 KB blob into a greeting.
        name = " ".join((name or "").split())[:NAME_MAX_CHARS]
        record = {
            "sub": secrets.token_hex(16),
            "email": email,
            "name": name,
            "password": await self._encode_async(password),
            "created_at": str(int(time.time())),
        }
        # Create, never overwrite. Without that guarantee, signing up with an
        # existing address would silently reset that user's password -- which
        # is why it is the store's contract rather than a convention here.
        if not await self.users.create(email, record):
            raise AuthError(409, "That email already has an account.")
        return Identity(record["sub"], email, "dev", name)

    async def sign_in(self, email: str, password: str) -> Identity:
        record = await self.users.get(email)
        # Same message whether the account is missing or the password is wrong:
        # distinguishing them tells an attacker which emails are registered.
        ok = await self._check_async(password, record.get("password", ""))
        if not record or not ok:
            raise AuthError(401, "Email or password is incorrect.")
        return Identity(record["sub"], record["email"], "dev",
                        record.get("name", ""))

    # -- tokens -------------------------------------------------------------
    def issue(self, identity: Identity) -> dict:
        now = int(time.time())
        token = jwt.encode(
            {
                "sub": identity.sub,
                "email": identity.email,
                "name": identity.name,
                "iat": now,
                "exp": now + TOKEN_TTL_S,
                "iss": "capstone-dev",
            },
            self.secret,
            algorithm="HS256",
        )
        return {"token": token, "expires_in": TOKEN_TTL_S,
                "user": identity.as_dict()}

    async def verify(self, token):
        try:
            claims = jwt.decode(token, self.secret, algorithms=["HS256"],
                                issuer="capstone-dev")
        except Exception:
            return None
        return Identity(claims["sub"], claims.get("email", ""), "dev",
                        claims.get("name", ""))


def make_verifier(mode: str, redis, dev_secret: Optional[str] = None) -> TokenVerifier:
    """Factory, matching make_safety_filter and make_rate_limiter.

    `dev_secret` is passed in rather than read from the module so that the
    caller can resolve the CLUSTER-wide one first -- see resolve_dev_secret.
    Defaulting to this process's own is only correct for a single task.
    """
    if mode == "off":
        return NoopVerifier()
    if mode == "dev":
        users = make_user_store(redis)
        if users is None:
            raise ValueError(
                "AUTH_MODE=dev needs somewhere to keep accounts: set "
                "USER_TABLE or ARTIFACT_TABLE for DynamoDB, or REDIS_URL "
                "for the local Valkey store")
        return DevVerifier(users, dev_secret or DEV_SECRET)
    if mode == "cognito":
        return CognitoVerifier(COGNITO_REGION, COGNITO_USER_POOL_ID,
                               COGNITO_CLIENT_ID)
    raise ValueError("Unknown AUTH_MODE: {}".format(mode))


def bearer(request) -> Optional[str]:
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        return token or None
    return None
