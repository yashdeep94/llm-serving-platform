# Research — Every Class Week as a Building Block


---

> **Trimmed 2026-12-09.** Candidates H, I, J, K, M and Hybrids 1-4 are now D1–D25 in
> `../00_design-catalogue.md`, with a mapping table at the bottom of it. What is left is the part
> that exists nowhere else: **each week of the course re-read as an architectural building block.**


## 1. Every week, as a building block

| Week | What it taught | What it offers this system | Verdict |
|---|---|---|---|
| **3** | monolith on **EC2 + ALB + RDS**, pools, caching | EC2 instead of Fargate — cheaper when sustained, **and the only path to a GPU** | **candidate M** |
| **4** | microservices on Fargate, two ALBs | the class stack's two-tier shape | **candidate B** (baseline) |
| **5** | SNS/SQS, Observer/Command, **fan-out** | the async tail: metering, audit, analytics | **adopt, as a tail** |
| **6** | polyglot persistence, **ElastiCache**, DynamoDB, Aurora | **a response cache** · DynamoDB for usage counters and conversations | **candidate J — the biggest miss** |
| **7** | **CloudFront**, Lambda@Edge, CloudFront Functions, cache keys, Chain of Responsibility | an edge tier: auth and rate limiting *before* the VPC, plus edge caching | **candidate H** |
| **8** | immutable log, derived views, event-time windows | the usage/token ledger as an append-only log; billing derived from it | **adopt, inside the tail** |
| **9** | **OpenSearch**, inverted index, BM25, k-NN | **RAG**, and a **semantic cache** via vector search | **candidate K** |
| **10** | **API Gateway + Cognito**, rate limiting, JWT | managed throttling, usage plans, API keys, **and real identity** | **candidate I** |
| **11** | **Saga**, orchestration vs choreography, outbox | multi-step / agentic flows with compensation | **out of scope, name it** |
| **midterm** | **Redis waiting room** | admission control with queue position and ETA | **adopt — core feature** |

---


## Sources

[API Gateway response streaming (AWS docs)](https://docs.aws.amazon.com/apigateway/latest/developerguide/response-transfer-mode.md) ·
[Increasing the integration timeout (AWS re:Post)](https://repost.aws/knowledge-center/api-gateway-timeout-limit) ·
[SSE on AWS: API Gateway vs ALB vs ECS](https://blogs.businesscompassllc.com/2026/08/sse-architecture-on-aws-api-gateway-vs.html) ·
[Disabling CDN buffering for event streams](https://www.server-sent-events.com/sse-protocol-fundamentals-architecture/proxy-and-cdn-configuration-for-sse/disabling-cdn-buffering-for-event-streams/) ·
[Streaming through a gateway: pitfalls](https://www.lyzr.ai/blog/streaming-through-a-gateway-pitfalls-fixes/)
