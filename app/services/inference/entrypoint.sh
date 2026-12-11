#!/bin/sh
# Start vLLM with settings taken from environment variables, so every knob is
# visible in the ECS task definition and in the spec.
#
# CHANGED from the class stack: this was llama.cpp's llama-server on CPU.
# It is now vLLM on one NVIDIA L4 (g6.xlarge). The gateway is unchanged in
# shape because vLLM serves the same OpenAI-compatible /v1/chat/completions.
#
# Knob mapping, class stack -> here:
#   --parallel N   (decode slots)      -> --max-num-seqs N
#   --ctx-size     (TOTAL, split)      -> --max-model-len (PER SEQUENCE, see below)
#   --threads      (vCPU count)        -> not applicable, the GPU decodes
#   --metrics      (Prometheus)        -> on by default at /metrics
#   --jinja        (model template)    -> on by default
#   (none)                             -> --reasoning-parser, see below
set -e

MODEL_DIR="${MODEL_DIR:-/models/model}"
SERVED_NAME="${SERVED_MODEL_NAME:-qwen3-14b-awq}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-32}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-8192}"
GPU_MEM_UTIL="${GPU_MEMORY_UTILIZATION:-0.90}"
PORT="${VLLM_PORT:-8080}"
REASONING_PARSER="${REASONING_PARSER:-qwen3}"

echo "{\"component\":\"inference\",\"event\":\"starting\",\"engine\":\"vllm\",\"model\":\"${SERVED_NAME}\",\"max_num_seqs\":${MAX_NUM_SEQS},\"max_model_len\":${MAX_MODEL_LEN},\"gpu_memory_utilization\":${GPU_MEM_UTIL}}"

# --max-num-seqs
#     The slots knob. This is --parallel from the class stack, renamed.
#     Break Scenario A sets it to 1.
#
# --max-model-len
#     NOTE A REAL DIFFERENCE FROM THE CLASS STACK. llama.cpp's --ctx-size is a
#     TOTAL that is divided across slots, so slots x context was a trade.
#     vLLM's --max-model-len is PER SEQUENCE, and KV cache is allocated on
#     demand from one shared pool by PagedAttention. The slots-vs-context
#     trade largely disappears; what replaces it is "how many sequences fit in
#     the KV pool", which is a function of VRAM left after the weights.
#     Worth a slide: the same scarce resource, accounted for differently.
#
# --gpu-memory-utilization
#     Fraction of the 24 GB card vLLM may claim. Weights are ~10 GB (AWQ 4-bit),
#     so the rest becomes KV cache. Raising this buys concurrency; too high and
#     the engine fails to start.
#
# --quantization / --dtype
#     Left to auto-detection. Qwen/Qwen3-14B-AWQ declares AWQ in its config and
#     vLLM selects the awq_marlin kernel on Ada (sm_89).
#
# --reasoning-parser
#     The gateway counts thinking tokens separately from answer tokens, and it
#     reads them from delta.reasoning_content. llama-server split that field
#     out on its own. vLLM only does so when a reasoning parser is named --
#     otherwise the <think> block arrives as ordinary content and the user sees
#     the model's scratchpad. Break Scenario F (enable_thinking=true) depends on
#     this being set. Harmless when thinking is off: there is no block to parse.
#
# Chunked prefill and automatic prefix caching are ON by default in the V1
# engine. Both matter here: chunked prefill is what stops one long prompt from
# stalling every other stream (the GPU equivalent of the class stack's -b knob),
# and prefix caching is what makes a repeated system prompt nearly free.
exec vllm serve "${MODEL_DIR}" \
  --served-model-name "${SERVED_NAME}" \
  --host 0.0.0.0 \
  --port "${PORT}" \
  --max-num-seqs "${MAX_NUM_SEQS}" \
  --max-model-len "${MAX_MODEL_LEN}" \
  --gpu-memory-utilization "${GPU_MEM_UTIL}" \
  --reasoning-parser "${REASONING_PARSER}" \
  ${VLLM_EXTRA_ARGS}
