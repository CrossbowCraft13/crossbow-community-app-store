#!/bin/bash
# Starts a published image the way the app does, but in a network of its own instead of the
# host's, and checks the parts that need the finished image: smoke.sh <image> [platform]
# With ONLINE=1 it also connects for real, through WARP and through a free server.
set -euo pipefail
image=$1 platform=${2:-linux/amd64}
run="docker run --platform $platform"
work=$(mktemp -d) && mkdir "$work"/{data,run} && chmod -R 777 "$work"
trap 'docker logs vsp-engine 2>&1 | cut -c1-400 | tail -20; docker rm -f vsp-engine vsp-web >/dev/null 2>&1; true' EXIT

$run -d --name vsp-engine --cap-drop ALL --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SETGID \
  --cap-add KILL --cap-add DAC_OVERRIDE --security-opt no-new-privileges --device /dev/net/tun \
  -v "$work/data:/data" -v "$work/run:/run/vesper" \
  -v /var/run/docker.sock:/var/run/docker.sock:ro "$image" engine >/dev/null
$run -d --name vsp-web --user 1000:1000 --read-only --cap-drop ALL -p 127.0.0.1:18080:8080 \
  -v "$work/run:/run/vesper" "$image" web >/dev/null

base=http://127.0.0.1:18080
rpc() { curl -sS -m 90 -H 'x-vesper: 1' --data-binary "${2:-{\}}" "$base/api/rpc/$1"; }
for _ in $(seq 30); do rpc init_core 2>/dev/null | grep -q '"result"' && break; sleep 1; done
rpc init_core | jq -e .result.core_version
rpc engine_support | jq -e '.result | select(.hash_verified and .tun_supported and .elevated)'
curl -sSf --compressed "$base/" | grep -q vesper.js
curl -sSf --compressed "$base/main.dart.js" | wc -c
curl -sSf -o /dev/null "$base/canvaskit/canvaskit.wasm"
docker exec vsp-engine nft --version && docker exec vsp-engine ip -V

[ "${ONLINE:-}" = 1 ] || exit 0
exit_of() { docker run --rm --network container:vsp-engine curlimages/curl:8.11.1 -sS -m 15 https://www.cloudflare.com/cdn-cgi/trace | grep -E '^(loc|warp|colo)='; }
echo "== before"; exit_of
echo "== WARP"
rpc tunnel_connect '{"options":{"mode":"warp_fast_shield","transport":"tun","nodes":[],"blocked_packages":[]}}' |
  jq '.result | {phase, message, exit_country, warp}'
exit_of || true
rpc tunnel_disconnect >/dev/null
echo "== free servers"
rpc load_directory > "$work/directory.json"
jq -c '{options:{mode:"global_location",transport:"tun",blocked_packages:[],
  nodes:([.result | .. | objects | select(has("credential_hash"))] | sort_by(-.quality_score) | .[:12])}}' "$work/directory.json" > "$work/connect.json"
rpc tunnel_connect "@$work/connect.json" | jq '.result | {phase, message, location, exit_country}'
exit_of || true
rpc tunnel_disconnect >/dev/null
echo "== after"; exit_of
