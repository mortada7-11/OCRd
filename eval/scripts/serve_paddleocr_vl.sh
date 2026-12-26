#!/usr/bin/env bash
# Start the warm, pinned PaddleOCR-VL-1.8 server used by the adapter and Phase 0.
# Override env vars for other GPUs; defaults target an 8 GB RTX 3060 Ti.
set -euo pipefail
VLLM_BIN="$(command -v "${VLLM19_BIN:-$HOME/ocrd-vllm19-venv/bin/vllm}")"
MODEL_DIR="${PADDLEOCR_VL_MODEL_DIR:-$HOME/models/PaddleOCR-VL-1.8}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8118}"
GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.55}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-8}"
MAX_NUM_BATCHED_TOKENS="${MAX_NUM_BATCHED_TOKENS:-16384}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-16384}"
# A virtualenv has its python beside vllm. The vLLM image has only a python3 elsewhere.
PYTHON="$(dirname "$VLLM_BIN")/python"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"
PINS="$(dirname "${BASH_SOURCE[0]}")/../pins.json"
MODEL_ID="$("$PYTHON" - "$PINS" "$MODEL_DIR" \
  "$GPU_MEM_UTIL" "$MAX_NUM_SEQS" "$MAX_NUM_BATCHED_TOKENS" <<'PY'
import hashlib
import json
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

pins = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["engines"]["paddleocr_vl"]
expected = pins["vllm"].split()[0]
try:
    installed = version("vllm")
except PackageNotFoundError:
    sys.exit(f"Install vllm=={expected} in the vLLM environment")
if installed != expected:
    sys.exit(f"Expected vllm=={expected}; found {installed}")

weights = Path(sys.argv[2]) / "model.safetensors"
try:
    with weights.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
except OSError as error:
    sys.exit(f"Cannot read pinned OCR weights: {error}")
if digest != pins["model_weights_sha256"]:
    sys.exit(f"{weights} does not match the pinned {pins['model']} weights")

# Publish the verified revision and launch budget through the model ID that
# clients already fetch from vLLM, without enabling its development endpoints.
gpu, seqs, batch = sys.argv[3:]
print(f"PaddleOCR-VL-1.8-0.9B@{pins['model_revision']}+gpu={gpu}+seqs={seqs}+batch={batch}")
PY
)"

exec "$VLLM_BIN" serve "$MODEL_DIR" \
  --served-model-name "$MODEL_ID" \
  --trust-remote-code \
  --max-num-batched-tokens "$MAX_NUM_BATCHED_TOKENS" \
  --no-enable-prefix-caching \
  --mm-processor-cache-gb 0 \
  --gpu-memory-utilization "$GPU_MEM_UTIL" \
  --max-num-seqs "$MAX_NUM_SEQS" \
  --host "$HOST" \
  --port "$PORT" \
  --max-model-len "$MAX_MODEL_LEN"
