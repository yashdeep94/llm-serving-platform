← [repository README](../README.md)

# `design/` — how the system was arrived at

**Start at [`13_final-design.md`](13_final-design.md).** It is the shipped design, and it is the
only file here that describes what actually runs. Everything else is the record of how that
design was reached, including the parts that were rejected.

## If you have thirty minutes

| | Read | Why |
|---|---|---|
| 1 | [`13_final-design.md`](13_final-design.md) §1, §2b, §4 | the decision, the knobs, and the scaling asymmetry that is the thesis |
| 2 | [`13_final-design.md`](13_final-design.md) §5 | **the three correction boxes** — where earlier rejections are admitted to have been argued wrongly |
| 3 | [`05_what-to-build.md`](05_what-to-build.md) §1–2, §4 | what was built, and what was deliberately skipped |
| 4 | [`00_design-catalogue.md`](00_design-catalogue.md) | 25+ candidate designs with diagrams — the option space |
| 5 | [`15_backlog.md`](15_backlog.md) §4, §6 | the security finding, and what was refused on purpose |

## The files

| | |
|---|---|
| `00_design-catalogue.md` | every candidate design, D1–D25+, each with a diagram |
| `01_the-brief.md` | the assignment, read closely |
| `02_cost-model.md` | **canonical for every cost figure** |
| `03_the-unit-argument.md` | why the limiter counts tokens, not requests |
| `04_decisions.md` | the decision log |
| `05_what-to-build.md` | scope: the must-haves, and the deliberate skips |
| `06_security.md` | threat model |
| `07_the-hard-parts.md` | the problems expected to be hard |
| `08_course-mapping.md` | course week → component. `ARCHITECTURE.md` wins where they disagree |
| `09_the-ui.md` | the SPA, which is half the grade |
| `10_cold-start.md` | cold start, settled with sources |
| `11_combinations.md` | the axes, and which combinations survive |
| `12_given-material-and-requirements.md` | the professor's material, and **§9 is the grading contract** |
| `13_final-design.md` | ⭐ **the shipped design** |
| `15_backlog.md` | what was not built, and why. **Sections are cited from code — do not renumber** |
| `research/` | the working-out behind the decisions, per question |
| `archive/`, `given/` | superseded notes; the professor's README verbatim |

> There is no `14`. It was a project plan that went stale, contradicted itself about the
> substrate, and nothing linked to it. The numbering keeps the gap because `app/cdk/stack.py`,
> `app/services/gateway/*.py` and `app/load-test/*.yml` cite these files by number.

## One thing to know before reading `00`–`12`

**These were written before 2026-12-11, when the design moved from CPU + llama.cpp to a GPU +
vLLM.** They are the record of what was considered and rejected, not a description of the
system. `research/` is dated 2026-12-09 for the same reason — it is *why* the decision moved,
not support for the design that followed it.

| Earlier assumption | What shipped |
|---|---|
| llama.cpp `llama-server` on CPU, Fargate | **vLLM on one L4** (`g6.xlarge`, ECS-on-EC2) |
| Qwen3.5-2B Q4_K_M GGUF | **Qwen3-14B-AWQ** |
| fixed `--parallel N` slots, `--ctx-size` split across them | **PagedAttention** — a shared KV block pool, `--max-num-seqs 8` |
| the inference core is given; we design the ring around it | still true, and it is the whole brief |

What survived intact: Little's Law as the governing formula, tokens-not-requests as the limiting
unit, TTFT over p99 total latency, and the security posture.
