#!/usr/bin/env bash
# Installs a bundle that bundle.sh made, without internet access: checks its files, loads its
# images, and prepares .env and secrets/. Settings and secrets that exist are kept. It starts
# nothing. docs/deployment.md has the steps before and after.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

echo "Checking the files"
# Models that were moved to a place of their own are checked there, below.
moved='^$'
[ -d models ] || moved='  \./deploy/models/'
(cd .. && grep -v "$moved" SHA256SUMS | sha256sum --check --quiet -)

# Containers read the mounted files as users that do not own them, and copying can change modes.
# Settings, secrets and dumps of the database are not for other users.
find .. \( -path ../deploy/secrets -o -path ../images -o -name .env -o -name '*.sql' \) -prune \
  -o -exec chmod a+rX {} +

for archive in ../images/*.tar; do
  [ -e "$archive" ] || continue
  echo "Loading ${archive##*/}"
  docker load --quiet --input "$archive"
done

if [ ! -e .env ]; then
  cp .env.example .env
  echo "Made .env from .env.example; look through it before the first start"
fi
chmod 600 .env

setting() {  # setting NAME: its value in .env, without quotes around it or a comment after it
  sed -n "s/^$1=//p" .env | tail -n 1 | sed -E \
    -e "s/^\"([^\"]*)\".*/\1/" -e t -e "s/^'([^']*)'.*/\1/" -e t -e 's/[[:space:]]+(#.*)?$//'
}
set_in_env() {  # set_in_env NAME VALUE
  if grep -q "^$1=" .env; then
    sed -i "s|^$1=.*|$1=$2|" .env
  else
    echo "$1=$2" >> .env
  fi
}
if [ -e ../images/ocrd.tag ]; then
  set_in_env OCRD_IMAGE_TAG "$(cat ../images/ocrd.tag)"
fi
files="$(setting COMPOSE_FILE)"
case "$files" in
  *compose.offline.yaml*) ;;
  *) set_in_env COMPOSE_FILE "${files:-compose.yaml}:compose.offline.yaml" ;;
esac

./init-secrets.sh

# Kept in variables, so that an error of Compose ends the script.
images="$(docker compose config --images)"
services="$(docker compose config --services)"

missing=0
for image in $(sort -u <<< "$images"); do
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    echo "error: the image $image is neither in this bundle nor installed" >&2
    missing=1
  fi
done
[ "$missing" -eq 0 ] || exit 1

needed=""
if grep -qE '^vllm(-2)?$' <<< "$services"; then
  needed="$(cat models.sha256)"
elif grep -qE '^ocrd-v2/gpu-worker(-cuda)?:' <<< "$images" && [ "$(setting OCRD_GPU_WORKERS)" != 0 ]; then
  needed="$(grep -v '  PaddleOCR-VL-1\.8/' models.sha256)"  # vLLM, elsewhere, has that one
fi
if [ -n "$needed" ]; then
  echo "Checking the models"
  models="$(setting OCRD_MODELS_DIR)"
  models="${models:-models}"
  if [ ! -d "$models" ]; then
    echo "error: there are no models in $models; set OCRD_MODELS_DIR in .env" >&2
    exit 1
  fi
  (cd "$models" && sha256sum --check --quiet - <<< "$needed")
fi
echo "Installed. Start the stack with: docker compose up -d"
