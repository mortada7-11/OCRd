#!/usr/bin/env bash
# Pins the packages of the images and of the tests again, to the newest versions that pyproject.toml
# allows. Needs uv and internet access. Run it after changing the dependencies, and for security updates.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

lock() {  # lock FILE ARGUMENTS...
  local file="$1"
  shift
  uv pip compile "$@" --upgrade --python-version 3.12 --python-platform x86_64-manylinux_2_39 \
    --generate-hashes --no-header --no-annotate --quiet --output-file "$file"
}

service=(../../pyproject.toml --extra api --extra postgres --extra s3)
lock service.txt "${service[@]}"
lock web.txt ../../pyproject.toml --extra web
lock mcp.txt ../../pyproject.toml --extra mcp
echo "paddlepaddle==3.3.1" | lock gpu-worker.txt "${service[@]}" --extra paddle -

# The CUDA build is not on PyPI but on Paddle's own index, https://www.paddlepaddle.org.cn/packages/stable/.
# That index also has old copies of other packages, so only this one wheel comes from there, by its
# address. It is the build for CUDA 12.9, which the driver has to support for vLLM anyway. uv downloads
# its 2.9 GB, because the index has no hashes. All other packages are those of gpu-worker.txt.
cuda=https://paddle-whl.cdn.bcebos.com/stable/cu129/paddlepaddle-gpu
echo "paddlepaddle-gpu @ $cuda/paddlepaddle_gpu-3.3.1-cp312-cp312-linux_x86_64.whl" |
  UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT:-600}" lock gpu-worker-cuda.txt "${service[@]}" --extra paddle - \
    --constraint gpu-worker.txt
printf 'setuptools\nwheel\n' | lock build.txt -

# What the tests need, for CI: the packages of the images in the same versions, and the test tools.
printf 'mypy==2.5.0\nsetuptools\n' |
  lock tests.txt ../../pyproject.toml ../../eval/pyproject.toml --extra dev --extra postgres - \
    --constraint service.txt --constraint web.txt --constraint mcp.txt --constraint build.txt
