#!/usr/bin/env bash
# Provision the pinned Phase 0 evaluation environment on Ubuntu 24.04 / WSL2.
# Run as a user with sudo; GPU driver + NVIDIA Container Toolkit are not needed
# for native WSL GPU access, but an NVIDIA GPU is required for the VM engines.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# System packages (Tesseract 5.3.4, OCRmyPDF 15.2.0, Amiri/Liberation fonts).
sudo apt-get update
sudo apt-get install -y \
  tesseract-ocr tesseract-ocr-ara tesseract-ocr-fra tesseract-ocr-eng \
  ocrmypdf fonts-hosny-amiri fonts-liberation fonts-dejavu-core \
  python3-venv

# Harness environment + corpus build extras.
python3 -m venv "$HOME/ocrd-eval-venv"
"$HOME/ocrd-eval-venv/bin/pip" install --upgrade pip
"$HOME/ocrd-eval-venv/bin/pip" install -e "$REPO_ROOT/eval[corpus,dev]" huggingface_hub

# Pinned PaddleOCR 3.8.0 / PaddleX 3.8.0 / PaddlePaddle 3.3.1 environment.
python3 -m venv "$HOME/ocrd-paddle-venv"
"$HOME/ocrd-paddle-venv/bin/pip" install --upgrade pip
"$HOME/ocrd-paddle-venv/bin/pip" install "paddlepaddle==3.3.1" "paddleocr[doc-parser]==3.8.0"

# Pinned vLLM 0.19.0 for PaddleOCR-VL-1.8 (per PaddleOCR 3.8.0 deployment docs).
python3 -m venv "$HOME/ocrd-vllm19-venv"
"$HOME/ocrd-vllm19-venv/bin/pip" install --upgrade pip
"$HOME/ocrd-vllm19-venv/bin/pip" install "vllm==0.19.0"

# Pinned vLLM 0.22.1 for OvisOCR2 (per model card).
python3 -m venv "$HOME/ocrd-ovis-venv"
"$HOME/ocrd-ovis-venv/bin/pip" install --upgrade pip
"$HOME/ocrd-ovis-venv/bin/pip" install "vllm==0.22.1" pillow huggingface_hub

# Model checkpoints pinned by Hugging Face commit revision.
export HF_HUB_DISABLE_XET=1
mkdir -p "$HOME/models"
"$HOME/ocrd-eval-venv/bin/hf" download PaddlePaddle/PaddleOCR-VL-1.8 \
  --revision 7ce6ff8e4aac449e61f6086641912161b09216ae \
  --local-dir "$HOME/models/PaddleOCR-VL-1.8"
"$HOME/ocrd-eval-venv/bin/hf" download ATH-MaaS/OvisOCR2 \
  --revision a402051c75d5ef8461bae3bd6ebb623511d28237 \
  --local-dir "$HOME/models/OvisOCR2"

# PaddleX models (PP-DocLayoutV4, PP-OCRv6, arabic_PP-OCRv5_mobile_rec) are
# downloaded on first use from Hugging Face into ~/.paddlex/official_models.
# After the first run, verify those weights against eval/pins.json:
#   "$HOME/ocrd-eval-venv/bin/ocrd-eval" verify-pins --pins "$REPO_ROOT/eval/pins.json"
echo "Phase 0 environment ready. See eval/README.md for run commands."
