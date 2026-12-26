#!/usr/bin/env bash
# Starts vLLM beside a stack whose GPU worker had none, stops it while a document is read, and starts
# it again. ../telemetry-rtx-5090.md has the output. Run it from Git Bash or Linux, in deploy/, with
# COMPOSE_PROJECT_NAME set. The GPU exporter starts too, if compose.monitoring.yaml is in COMPOSE_FILE.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && (pwd -W 2>/dev/null || pwd))"
say() { echo "$(date -u +%H:%M:%S) --- $*"; }
unfinished() {
  docker compose exec -T postgres psql -U ocrd -tAc \
    "select id from jobs where status in ('queued', 'running') order by created_at" | tr -d '\r'
}
pages() { python "$here/load.py" job "$1" | sed -E "s/.*'pages_done': ([0-9]+).*/\1/"; }

read -r long trace < <(python "$here/load.py" long | tr -d '\r')
say "submitted ten pages, $long, trace $trace"
# shellcheck disable=SC2046
python "$here/watch.py" "${1:-780}" $(unfinished) &
watch=$!
sleep 5
say "starting vLLM"
# shellcheck disable=SC2046
docker compose up -d --no-build --no-deps vllm $(docker compose config --services | grep -x dcgm-exporter || true)
until [ "$(pages "$long")" -ge 2 ]; do sleep 1; done
say "stopping vLLM"
docker compose stop vllm
late="$(python "$here/load.py" jobs | awk '/01-french/ && /trace/ {print $2}')"
say "submitted while vLLM is down: $late"
sleep 60
echo "the late job: $(python "$here/load.py" job "$late")"
say "starting vLLM again"
docker compose start vllm
wait "$watch"
echo "the late job: $(python "$here/load.py" job "$late")"
