# 01 — The Brief, and What We Still Need

## What we were actually told

The professor displayed the **Claude web UI** in class and said: design this, using what the course
has taught. No written brief has been issued yet.

Two things he said explicitly:

- **he grades features, overall system design, security, and "all the stuff we learnt"**
- **the accuracy of the model's output does not matter much**

That second point is more useful than it sounds. It means this is explicitly **not** a prompt
engineering or RAG-quality project. The model is a component with a latency, a cost and a failure
mode — and the whole grade lives in everything around it.

It also licenses a technique: because output quality is irrelevant, the model can be **stubbed with
a deterministic fake that sleeps a configurable time and emits a known token stream.** That makes
break scenarios reproducible, which is exactly the style the course has used all semester (the
limiters taking an explicit clock, exact arithmetic with `Fraction`, the saga's `CRASH_AFTER`).

## The one question that changes the shape

**Local model, or hosted endpoint?** See the table in the top-level README. Ask it first.

## The rest of the Tuesday list

**About the model**
1. What runtime — vLLM, SGLang, Ollama, something else? (It decides whether continuous batching and
   prefix caching are available to us at all, which is most of `02_inference-layer.md`.)
2. How many concurrent requests does it support, and on what hardware?
3. Is there one shared instance for the whole class, or one per group? *(A shared instance makes
   multi-tenant fairness a live problem rather than a hypothetical, which would be good for us.)*

**About the deliverable**
4. Document only, or must something deploy? The course has been Build → Break → Defend all
   semester, so a working slice seems likely.
5. Is there a rubric or a required section list? *(The CSYE6300 Milestone 1 experience says the
   exact headings matter more than they look.)*
6. Group size, and is the group fixed?
7. Due date, and is there a presentation?

**About scope**
8. Does it need auth and multi-tenancy, or is a single-user system acceptable?
9. Attachments and file upload — in or out?
10. Is cost modelling expected, given the model may be free to us locally?

## What we do not need answered to make progress

The data model, the streaming design, the security posture, the architecture split and the
course-material mapping are all independent of the model question. Those are settled in the
other files.
