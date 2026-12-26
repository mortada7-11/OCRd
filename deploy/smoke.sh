#!/usr/bin/env bash
# Checks a running stack: parses a Word document and a scan, and reports which containers can reach
# the internet. The workers and vLLM must not, unless compose.egress.yaml is in use.
#
#   ./smoke.sh             fails if a document is not parsed, or if a container can reach this host
#                          over an internal network
#   ./smoke.sh --isolated  also fails if any container can reach the internet
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

isolated=false
case "${1:-}" in
  --isolated) isolated=true ;;
  "") ;;
  *) echo "usage: ./smoke.sh [--isolated]" >&2; exit 2 ;;
esac

# Exits with 0 if a connection to the address $1 can be made, with the tools an image has.
probe='
if command -v python3 >/dev/null; then
  python3 -c "import socket, sys; socket.create_connection((sys.argv[1], 443), 5)" "$1" 2>/dev/null
elif command -v curl >/dev/null; then
  curl -s -o /dev/null -m 5 "http://$1"
elif command -v nc >/dev/null; then
  nc -z -w 5 "$1" 443
else
  exit 3
fi'
# Exits with 0 if the last attempt to reach the address $1 found a machine there, also if that
# refused the connection or its firewall dropped it.
found='
while read -r address _ flags _; do
  [ "$address $flags" != "$1 0x2" ] || exit 0
done < /proc/net/arp
exit 1'

reached=()
exposed=false
for container in $(docker compose ps -q); do
  name="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.service"}}' "$container")"
  status=0
  docker exec "$container" sh -c "$probe" probe 1.1.1.1 >/dev/null 2>&1 || status=$?
  case "$status" in
    0) echo "$name can reach the internet"; reached+=("$name") ;;
    3|125|126|127) echo "$name could not be checked" >&2; exit 1 ;;
    *) echo "$name cannot reach the internet" ;;
  esac
  networks="$(docker inspect --format '{{range $network, $_ := .NetworkSettings.Networks}}{{$network}} {{end}}' "$container")"
  for network in $networks; do
    # Without an address of this host, Docker prints none, or "invalid IP".
    addresses="$(docker network inspect --format '{{if .Internal}}{{range .IPAM.Config}}{{.Gateway}} {{end}}{{end}}' "$network")"
    for address in $addresses; do
      case "$address" in *.*.*.*) ;; *) continue ;; esac
      docker exec "$container" sh -c "$probe" probe "$address" >/dev/null 2>&1 || true
      if docker exec "$container" sh -c "$found" found "$address"; then
        echo "error: $name can reach this host at $address, over the network $network" >&2
        exposed=true
      fi
    done
  done
done
if "$exposed"; then
  echo "The internal networks need Docker Engine 28 or newer: see docs/deployment.md" >&2
  exit 1
fi
if "$isolated" && [ "${#reached[@]}" -gt 0 ]; then
  echo "error: not isolated: ${reached[*]}" >&2
  exit 1
fi

docker compose --profile smoke run --rm --no-deps -T ${SMOKE_API_KEY:+-e SMOKE_API_KEY} smoke
