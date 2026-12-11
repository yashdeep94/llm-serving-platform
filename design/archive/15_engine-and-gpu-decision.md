# 15 — Engine and GPU: One Coupled Decision

**2026-12-09.** The TA confirmed the **model** is our choice; the **engine** was not addressed.

The engine question is really a **GPU question**, because the two decide together:

- **CPU → llama.cpp.** Measured ~2.9x faster than vLLM's CPU backend on matched hardware (`11` §4).
  There is no real contest.
- **GPU → vLLM/SGLang.** PagedAttention and continuous batching only pay off on a GPU.

So the actual choice is **CPU + llama.cpp** vs **GPU + vLLM**, not "which engine".

---

## 1. Costed

| | $/hr | 30-min demo |
|---|---|---|
| **CPU: Hybrid 2, Graviton** | $0.2761 | **$0.138** |
| GPU: **g6.xlarge** (L4, 24 GB) + ALB + NAT | $0.8723 | $0.436 |
| GPU: **g5.xlarge** (A10G, 24 GB) + ALB + NAT | $1.0735 | $0.537 |

**GPU is ~3.2x the cost.** (Amusing: the professor's "about 50 cents" matches a g5.xlarge almost
exactly — probably coincidence, but worth noticing.)

## 2. Three reasons the GPU path is a weaker *submission* despite being a faster system

**(a) Fargate has no GPU** (`11` §5). GPU means **ECS on EC2** or **EKS** — capacity providers,
GPU AMIs, drivers, longer deploys, and real risk of `InsufficientInstanceCapacity` on g5/g6.
**It is the largest possible deviation from the `stack.py` being graded for class commonalities.**

**(b) The load adapts.** The TAs tailor Artillery to our reported `/metrics` (`14` §1). A faster
system just gets pushed harder. **We are graded at saturation either way**, so raw speed buys less
than it looks.

**(c) It inverts the course's own lesson.** The professor's framing is `slots = arrival_rate x
seconds_per_request` — *"the connection pool from Week 3 in a new form."* Move to vLLM and the
constraint becomes **KV blocks and continuous batching**, and the Week 3/4 pool analogy the whole
capstone is built on stops applying. We would be answering a question nobody asked.

## 3. Recommendation — take both, cheaply

> **Deploy CPU + llama.cpp as the graded system. Then, if time allows, spin up a g6.xlarge with
> vLLM for fifteen minutes purely to capture benchmark numbers for one slide, and destroy it.**

**That costs about $0.22** and gets the production-engineering credit without any of the risk:

- the graded artifact stays recognisably the class stack
- the Defend slide carries **our own measured numbers** for CPU/llama.cpp vs GPU/vLLM, instead of
  quoted blog figures
- it answers the obvious Q&A question — *"why not vLLM?"* — with a measurement rather than an
  opinion
- it is **exactly what the professor asked for**: *"if you chose to use a GPU... your tokens/sec
  will be higher, you will have a stronger system, but you will pay more. so please present
  those."* He asked for the numbers, not necessarily the deployment.

**Do this only after the three must-haves in `10_what-to-build.md` are built and deployed.** It is
a bonus slide, not a dependency.

## 4. What to ask the TA

Short and casual — and note that **the answer probably does not change the plan**, since llama.cpp
wins on CPU regardless. Ask mainly to confirm there is no hidden requirement.

```
One more - is the inference engine our choice too, or should we stay on
llama.cpp? Thinking of staying on CPU with llama.cpp and just benchmarking
vLLM on a GPU instance for comparison in the presentation.
```

Phrasing it as *"here's our plan, confirming it's fine"* gets a cleaner answer than an open
question, and it signals we have thought about it.
