# vLLM's official OpenAI-compatible server image.
#
# CHANGED from the class stack, which used ghcr.io/ggml-org/llama.cpp:server
# on CPU. The pin discipline is the same and for the same reason: a moving
# tag means two deploys can get different engines.
#
# NOTE this image is ~9 GB against llama.cpp's ~307 MB. That is most of the
# 5-8 minute inference cold start measured in design/13_final-design.md
# section 4, and it is why the gateway (45 s) and this tier scale at such
# different speeds. SOCI lazy loading would help but is Fargate-only.
FROM --platform=linux/amd64 vllm/vllm-openai:v0.35.0

# The base image sets ENTRYPOINT ["vllm", "serve"]. Override it so every flag
# comes from the task definition instead of being baked in here.
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
