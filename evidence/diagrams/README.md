# Diagram render check

Every Mermaid diagram in this repo was rendered in a real browser, in both themes,
before the 2026-12-17 presentation. A diagram that only renders on one GitHub theme
is a diagram half the room cannot read.

## Result

```
49 diagrams · 5 files · Mermaid 12.4.1 · Chrome
light (theme: default)   49 rendered   0 failed
dark  (theme: dark)      49 rendered   0 failed
```

Re-run on **2026-12-14** after the async tail moved to SNS → SQS: same 49 diagrams,
same 0 failures in both themes, and both PNGs below were re-captured from that run.
The check is cheap to repeat, which is the point of having it.

| File | Diagrams |
|---|---|
| `design/00_design-catalogue.md` | 30 |
| `design/13_final-design.md` | 7 |
| `ARCHITECTURE.md` | 6 |
| `design/12_given-material-and-requirements.md` | 5 |
| `design/11_combinations.md` | 1 |

## How it was checked

Not by eye, and not by a linter. Every fenced ```mermaid block was extracted from
source, handed to `mermaid.parse()` and then `mermaid.render()` with
`securityLevel: 'strict'`, driven in Chrome via Playwright, once per theme.
`parse()` catches grammar errors; `render()` catches the layout failures that
`parse()` lets through. The Mermaid build used is the one already vendored in
`app/ui/node_modules` — the same major version GitHub renders with — rather than a
CDN copy that might drift.

The only console error was a `favicon.ico` 404 from the test harness itself.

## The two PNGs

`design13-architecture-dark.png` and `design13-architecture-light.png` are the main
architecture diagram (`design/13_final-design.md:40`), captured from that run.

They are here as proof the corrections landed where a reader can see them, not just
in the markdown source. Each of these is visible in the image:

- **Public ALB** — `:80 HTTP, one listener, one default action` · `no :443, no listener
  rules, no 301`. The earlier version claimed an ACM certificate and a 301 redirect.
  Neither exists: there are zero `ListenerRule` resources in the synthesized template
  and the public listener is plain HTTP. TLS terminates at CloudFront.
- **No Route 53 / ACM node.** It was removed on 2026-12-13 rather than labelled `NOT BUILT`:
  a box on an architecture diagram reads as part of the architecture whatever the caption says.
  Why TLS went to CloudFront instead is in §1's TLS row and §11.1, which is where a rejected
  alternative belongs.
- **The SNS → SQS node is back, and this time it is built.** It was removed on 2026-12-13 when
  the tail ran on a Redis stream, on the rule that a box on an architecture diagram reads as
  part of the architecture. On 2026-12-14 the transport moved to SNS → SQS, so the node is
  drawn again — `SNS topic → SQS`, `14-day retention`, `DLQ after 3 receives` — and the
  worker reads `SQS long poll · 20 s`. The redrive is measured in
  `../local-break/13-sqs-dlq.txt`, and the retention and `maxReceiveCount` come from the
  synthesized template, not from the local run.
- **The usage lake is its own node.** The worker's `hour-partitioned JSONL` edge used to point
  at the **model** bucket, which is a different bucket (`names.py` has both `model_bucket` and
  `usage_bucket`) and is marked *OUTSIDE the stack*. Rendering the diagram is what caught it;
  reading the markdown had not.
- **CloudWatch** — `no alarms — nothing is on call`. The template has one dashboard
  and zero `AWS::CloudWatch::Alarm`.
- **Inference tier** — `g6.xlarge → g5.xlarge → g6e.xlarge`, pinned at 1, no autoscaling.
- **The gateway node lists the pipeline in the order the code runs it** — output budget, input
  budget, token bucket, safety, admission (`main.py:632-638`). It previously drew bucket-then-
  admission-then-budget, which is the order §3 of the same document calls *rejected*. Chain of
  Responsibility is a graded pattern, so the slide had to match the chain.
- **Cache** — `ElastiCache for Redis`. `cache_engine` defaults to `"redis"` (`stack.py:569`);
  Compose ran Valkey until 2026-12-14 and now runs Redis too, so the local
  and deployed engines match; see `../local-break/15-redis-engine-rerun.txt`.
- **One scaling edge**, labelled CPU 60% target tracking on the gateway. Two earlier edges named
  `RequestsQueued` and `RequestCountPerTarget` as scaling signals — neither exists in the template.

> The PNG is tall. Read the diagram in `design/13_final-design.md` where it is
> interactive; these files exist so the claim "the diagram is accurate" has something
> behind it.
