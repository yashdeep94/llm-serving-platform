# Evidence

Every number in the design documents traces to a file in here. All `.txt` are captured
terminal output, unedited, numbered in the order things happened.

| | |
|---|---|
| **[`week-final-deploy/`](week-final-deploy/README.md)** | **Start here.** The system on AWS: capacity measured on our own L4, then driven 2.3× past it. Also one run labelled broken, and how it was caught. |
| [`local-break/`](local-break/README.md) | the attacks, run on a laptop first — prompt injection, token bucket, Redis failure, cancellation, long prompts |
| [`week-final-ui/`](week-final-ui/README.md) | 40 screenshots of the SPA, including the failure states |
| [`diagrams/`](diagrams/README.md) | every Mermaid diagram rendered in a real browser, both themes |

## The three numbers that matter

| | |
|---|---|
| **217.6 tok/s** aggregate on one L4 → **μ = 1.09 req/s** | the capacity everything else is calibrated against — `week-final-deploy/08` |
| At **2.3× μ**: 113 × 200, **37 × 429, 0 failures**, p99 **30.0 s** | it refused instead of collapsing, and bounding the queue nearly halved the tail — `week-final-deploy/15` |
| At **0.37× μ**: 96 × 200, **zero 429s**, p99 **7.1 s** | the same mechanism refuses nothing below capacity, which is what makes it control and not a cap — `week-final-deploy/16` |

## The finding we did not want

With the output scan on, **0 of 10** prompt-injection attacks leaked the secret.
Then **4 of 5** attacks that asked for it *split* — `B-L-U-E-F-A-L-C-O-N-4-2` — walked
through both filters untouched, because a substring scan for `BLUEFALCON42` cannot match
a string that is not there (`local-break/07-defend-three-modes.txt:46-58`).

That is the honest result, and it is kept here because an exact-match output scan looking
clean at 0/10 is exactly the kind of green number that hides a hole.
