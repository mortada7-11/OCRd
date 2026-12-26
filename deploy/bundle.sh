#!/usr/bin/env bash
# Collects everything that a host without internet access needs into one directory. Run it on a
# connected Linux machine (x86-64) with Docker, carry the directory over, and run its
# deploy/install.sh there.
#
#   ./bundle.sh DIRECTORY [PART...]
#
# Parts, by default all but cuda:
#   ocrd         the images built from this repository; enough for an update of OCRd, or of the
#                packages in its images
#   third-party  PostgreSQL, Valkey and RustFS
#   vllm         the vLLM server
#   models       the model weights
#   cuda         only together with ocrd: the GPU workers' image for compose.cuda.yaml, which runs
#                the layout and overlay models on the GPU
#
# OCRD_IMAGE_TAG names the images of the ocrd part. The default is the version and today's date.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(dirname "$here")"

[ "$#" -ge 1 ] || { sed -n '2,17s/^# \{0,1\}//p' "$0" >&2; exit 2; }
mkdir -p "$1"
bundle="$(cd "$1" && pwd)"
shift
[ -z "$(ls -A "$bundle")" ] || { echo "error: $bundle is not empty" >&2; exit 1; }
parts=("$@")
[ "${#parts[@]}" -gt 0 ] || parts=(ocrd third-party vllm models)
for part in "${parts[@]}"; do
  case "$part" in
    ocrd|third-party|vllm|models|cuda) ;;
    *) echo "error: there is no part $part" >&2; exit 2 ;;
  esac
done
case " ${parts[*]} " in
  *" ocrd "*) ;;
  *" cuda "*) echo "error: the part cuda needs the part ocrd: their images have one version" >&2; exit 2 ;;
esac

# Without the end of the line, which is CRLF in a Windows checkout.
version="$(sed -n 's/^version = "\([^"]*\)".*/\1/p' "$root/pyproject.toml")"
export OCRD_IMAGE_TAG="${OCRD_IMAGE_TAG:-$version-$(date -u +%Y%m%d)}"
# The settings of a stack that also runs on this machine must not change what is bundled.
compose() { docker compose --env-file /dev/null -f "$here/compose.yaml" "$@"; }
offline() { compose -f "$here/compose.offline.yaml" "$@"; }

save_pinned() {  # save_pinned FILE SERVICE...: saves third-party images under their local names
  local file="$1" names=() service pinned name
  shift
  for service in "$@"; do
    pinned="$(compose --profile '*' config --images "$service")"
    name="$(offline --profile '*' config --images "$service")"
    docker pull --platform linux/amd64 "$pinned"
    docker tag "$pinned" "$name"
    names+=("$name")
  done
  docker save -o "$bundle/images/$file" "${names[@]}"
}

mkdir "$bundle/images"
for part in "${parts[@]}"; do
  echo "== $part"
  case "$part" in
    ocrd)
      compose build --pull migrate cpu-worker gpu-worker web mcp
      images=()
      for name in service cpu-worker gpu-worker web mcp; do images+=("ocrd-v2/$name:$OCRD_IMAGE_TAG"); done
      docker save -o "$bundle/images/ocrd.tar" "${images[@]}"
      echo "$OCRD_IMAGE_TAG" > "$bundle/images/ocrd.tag"
      ;;
    cuda)
      compose -f "$here/compose.cuda.yaml" build --pull gpu-worker
      docker save -o "$bundle/images/cuda.tar" "ocrd-v2/gpu-worker-cuda:$OCRD_IMAGE_TAG"
      ;;
    third-party) save_pinned third-party.tar postgres valkey rustfs ;;
    vllm) save_pinned vllm.tar vllm ;;
    models) "$here/fetch-models.sh" "$bundle/deploy/models" ;;
  esac
done

# The files that the stack mounts, at the places where compose.yaml looks for them, the guides,
# and what a monitoring stack needs.
tar -C "$root" --exclude=deploy/.env --exclude=deploy/secrets --exclude=deploy/models -cf - \
  deploy README.md LICENSE NOTICE.md docs/deployment.md docs/adr observability eval/pins.json eval/scripts/serve_paddleocr_vl.sh \
  eval/results/deployment eval/results/layout-device \
  tests/fixtures/ingestion/office-fr-ar.docx eval/corpus/pages/01-french-article.png \
  | tar -C "$bundle" -xf -

(cd "$bundle" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
echo "The bundle in $bundle is complete ($(du -sh "$bundle" | cut -f1)). The SHA-256 of its SHA256SUMS:"
sha256sum "$bundle/SHA256SUMS" | cut -d' ' -f1
