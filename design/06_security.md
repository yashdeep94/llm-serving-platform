# 06 — Security

The professor named security as one of four graded areas. The generic answer — "TLS, hashed
passwords, least privilege" — is worth almost nothing because it is true of every system. **What
makes this system's security interesting is that the data is unusually sensitive and the attack
surface includes the model itself.**

---

## 1. The framing sentence

> **A chat log is the most sensitive data a user will ever hand a web application** — medical
> questions, legal questions, unreleased code, personal crises. It is more sensitive than their
> order history and arguably more than their email, because people write to a model things they
> would not write to a person.

Every decision below follows from that one sentence, which is what makes this a security *design*
and not a checklist.

---

## 2. The consequence most designs miss: your logs are the breach

**Default observability practice is a data breach here.** The habits every previous week encouraged
are now dangerous:

| Normal practice | Why it is a breach here |
|---|---|
| log the request body on error | the request body **is** the user's private conversation |
| trace spans with payload attributes | the prompt ends up in X-Ray / the tracing backend |
| cache keyed on the prompt | cached private content, and week 7's note 37 showed how easily a key is wrong |
| an LLM-judge or eval pipeline on real traffic | silently copies conversations into a second system |
| dead-letter queues holding failed messages | week 5's DLQ now holds **plaintext conversations**, retained for days |

**The rules:**
1. **Never log message content.** Log `message_id`, `conversation_id`, token counts, timings.
2. **Content gets a hash in trace attributes, never the text.**
3. **DLQ payloads carry a reference, not content** — the consumer re-reads from the store under the
   normal authorisation path. This is a real change to week 5's design, and saying so shows the
   course material is being applied rather than copied.
4. **Error messages must not echo the prompt** back to the client or into an alert.

---

## 3. Tenant isolation, and why "the query has a WHERE clause" is not an answer

Every read must be scoped to the owner, and **a single missing predicate leaks another user's
conversation.** Relying on every developer remembering is not a design.

- **Authorisation at the repository boundary**, not in handlers: the data access layer takes the
  caller's identity and *cannot* construct an unscoped query. This is week 6's Proxy (note 24) used
  as a **protection proxy** — same interface, refuses the call.
- **Row-level security in Postgres** as the backstop, so a bug in the application layer still fails
  closed. Defence in depth, with two independent layers rather than one.
- **IDs are opaque and unguessable** (UUIDv4 or similar), never sequential. A sequential id turns a
  missing check into an enumerable breach rather than a lucky one.

---

## 4. The attack surface that is new: the model

Nothing in weeks 1-11 covers this, which is exactly why it is worth including.

**Prompt injection.** If the system ever processes untrusted text — an uploaded document, a fetched
web page, a shared conversation — that text can contain instructions. The defence is **not** better
prompting:

> **Treat model output as untrusted input.** The model has no authority. Anything it "decides"
> passes through the same authorisation checks as a user request, with the *user's* permissions, not
> the system's.

That is the same principle as never trusting a client-supplied `user_id` — applied to a new kind of
client.

**Output handling.** Model output rendered as markdown must be sanitised: a model can be induced to
emit `<img src=x onerror=...>` or a `javascript:` link. **Stored XSS whose payload came from your
own model** is a genuinely novel bug class and a good thing to demonstrate.

**Resource exhaustion as an attack.** `research/serving-mechanics` says GPU memory is the scarce resource, so a hostile user
maximises *block-seconds*: a huge prompt plus a huge `max_tokens`. Defences: cap prompt tokens, cap
`max_tokens`, and **limit on tokens rather than requests** — which is week 10's note 56 point about
choosing the right unit, applied to a unit week 10 did not have.

---

## 5. Authentication and authorisation, kept brief because it is the ordinary part

- **OIDC / OAuth 2.0 authorization code + PKCE** for the browser; short-lived access token, rotating
  refresh token (week 10, note 57).
- **`alg` allow-listed explicitly** in the validator — `none` and HS256-with-the-public-key are the
  two classic forgeries (note 57).
- **Scopes per plan tier**, so tier is an authorisation fact, not a UI condition.
- **API keys for programmatic access are separate credentials** with their own scopes and their own
  rate limits, revocable without touching the user's login.
- **Share tokens are revocable rows, not JWTs** — see `07_the-hard-parts` §4 for why self-contained tokens lose
  here.

## 6. Abuse and rate limiting

Week 10's five limiter designs apply, with one adjustment: **the unit is tokens, not requests**, and
the right algorithm is a **token bucket**, because `burst + rate × T` is exactly the contract a chat
product wants — a user may send a flurry, then is held to a sustained rate (note 55).

Limits are layered: per-user, per-IP (for signup and login, where there is no user yet), per-tenant,
and a **global admission limit protecting the inference pool itself** — the last of which is not a
fairness mechanism but a survival one.

---

## 7. Compliance, in one paragraph rather than ten

Deletion must be real: a conversation deleted by the user has to disappear from Postgres, the
search index, the recent-chunk channel, backups within the stated window, and any analytics
copy. **The event-driven fan-out in `07_the-hard-parts` §5 makes this harder**, because the data has been copied to
several places — so **deletion is itself a fan-out event**, with the same DLQ and idempotency
requirements as any other consumer, and it is the one consumer whose failure must page someone.
