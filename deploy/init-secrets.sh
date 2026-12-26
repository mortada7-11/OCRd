#!/usr/bin/env bash
# Makes the secrets that are missing in secrets/, and never changes one that exists. The values are
# random; replace a file's content before the first start to choose your own.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

tag="$(sed -n 's/^OCRD_IMAGE_TAG=//p' .env | tail -n 1)"
image="ocrd-v2/service:${tag:-dev}"

mkdir -p secrets
# Containers run as users that do not exist on the host, so the files must be readable for all. The
# directory keeps other users of the host out.
chmod 700 secrets

random() { od -An -N "$1" -tx1 /dev/urandom | tr -d ' \n'; }

make() {  # make NAME COMMAND...: writes the command's output, unless the file exists
  local name="$1"; shift
  if [ ! -e "secrets/$name" ]; then
    "$@" > "secrets/$name.new"
    chmod 444 "secrets/$name.new"
    mv "secrets/$name.new" "secrets/$name"
    echo "Made secrets/$name"
  fi
}

s3_credentials() {
  printf '[default]\naws_access_key_id = %s\naws_secret_access_key = %s\n' \
    "$(cat secrets/rustfs_access_key)" "$(cat secrets/rustfs_secret_key)"
}

make postgres_password random 24
make web_admin_password random 12
make rustfs_access_key random 10
make rustfs_secret_key random 24
make rustfs_sse_master_key sh -c 'head -c 32 /dev/urandom | base64'
make s3_credentials s3_credentials
make vllm_api_key true  # empty: the stack's own vLLM asks for none
make bootstrap_admin_key docker run --rm --pull never --network none "$image" keys token
