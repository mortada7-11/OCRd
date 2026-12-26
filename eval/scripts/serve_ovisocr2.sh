#!/usr/bin/env bash
# Start the pinned OvisOCR2 vLLM 0.22.1 server for evaluation.
set -euo pipefail
# Avoid FlashInfer JIT sampling kernels that require nvcc/CUDA toolkit on the host.
export VLLM_USE_FLASHINFER_SAMPLER="${VLLM_USE_FLASHINFER_SAMPLER:-0}"
VLLM_BIN="${VLLM22_BIN:-$HOME/ocrd-ovis-venv/bin/vllm}"
MODEL_DIR="${OVISOCR2_MODEL_DIR:-$HOME/models/OvisOCR2}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8119}"
GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.55}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-8}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
exec "$VLLM_BIN" serve "$MODEL_DIR" \
  --served-model-name OvisOCR2 \
  --trust-remote-code \
  --gpu-memory-utilization "$GPU_MEM_UTIL" \
  --max-num-seqs "$MAX_NUM_SEQS" \
  --max-model-len "$MAX_MODEL_LEN" \
  --gdn-prefill-backend triton \
  --host "$HOST" \
  --port "$PORT"
