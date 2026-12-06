#!/bin/sh
set -eu

TOXIPROXY_URL="${TOXIPROXY_URL:-http://toxiproxy:8474}"
CONTROL_URL="${CONTROL_URL:-http://harness-control:8100}"

wait_url() {
  url="$1"
  i=0
  until curl -fsS "$url" >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -ge 150 ]; then
      echo "timeout waiting for $url" >&2
      exit 1
    fi
    sleep 0.2
  done
}

wait_url "$TOXIPROXY_URL/version"
wait_url "$CONTROL_URL/health"

code=$(curl -sS -o /tmp/proxy.json -w '%{http_code}' \
  -X POST "$TOXIPROXY_URL/proxies" \
  -H 'Content-Type: application/json' \
  -d '{"name":"sync","listen":"0.0.0.0:8666","upstream":"harness-control:8100","enabled":true}')

case "$code" in
  200|201|409) ;;
  *)
    echo "toxiproxy proxy create failed: HTTP $code" >&2
    cat /tmp/proxy.json >&2
    exit 1
    ;;
esac

# 409 means the proxy already exists; explicitly ensure enabled=true so a
# leftover disabled proxy cannot block the edge daemon.
curl -fsS -X POST "$TOXIPROXY_URL/proxies/sync" \
  -H 'Content-Type: application/json' \
  -d '{"enabled":true}' >/dev/null
