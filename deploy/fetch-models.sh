#!/usr/bin/env bash
# Downloads the pinned models on a machine with internet access, and checks every file against
# models.sha256. Files that are already there and correct are kept.
#
#   ./fetch-models.sh [DIRECTORY]    (default: ./models)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
target="${1:-$here/models}"

revision() {
  case "$1" in
    PaddleOCR-VL-1.8) echo 7ce6ff8e4aac449e61f6086641912161b09216ae ;;
    PP-DocLayoutV4) echo d77d29861881a39d6ca2585a586c34d8e0caffb1 ;;
    PP-OCRv6_medium_det) echo 8e0f56fb2ef86b461d99cfc7ac5c137738985f61 ;;
    PP-OCRv6_medium_rec) echo e5a92bcbc5cc1b494628e458d267778f0704fd7c ;;
    arabic_PP-OCRv5_mobile_rec) echo 33d91636a65dca87f5562cc48860332ae367ee1b ;;
    *) echo "error: no revision for $1" >&2; return 1 ;;
  esac
}

while read -r digest path; do
  model="${path%%/*}"
  file="${path#*/}"
  commit="$(revision "$model")"
  if ! echo "$digest  $target/$path" | sha256sum --check --status 2>/dev/null; then
    echo "Downloading $path"
    mkdir -p "$(dirname "$target/$path")"
    curl -fL --retry 5 --no-progress-meter -o "$target/$path.part" \
      "${HF_ENDPOINT:-https://huggingface.co}/PaddlePaddle/$model/resolve/$commit/$file"
    mv "$target/$path.part" "$target/$path"
  fi
done < "$here/models.sha256"

(cd "$target" && sha256sum --check --quiet "$here/models.sha256")
# The snapshots hold no text of their licence.
cp "$here/licences/Apache-2.0.txt" "$target/LICENSE"
echo "The models in $target are complete."
