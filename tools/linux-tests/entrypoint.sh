#!/bin/sh
# Copy the read-only checkout at /src to /work, install it, and run pytest there.
set -eu
tar -C /src --exclude=./.git --exclude='./.venv*' --exclude=./.mypy_cache \
    --exclude=./.pytest_cache --exclude=./.ruff_cache --exclude='*.egg-info' \
    --exclude=__pycache__ -cf - . | tar -C /work -xf -
/opt/venv/bin/pip install --quiet --no-deps --no-build-isolation -e /work
cd /work
exec /opt/venv/bin/python -m pytest "$@"
