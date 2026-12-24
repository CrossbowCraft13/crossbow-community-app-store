#!/bin/bash
# Is a phone that uses the Umbrel as its Tailscale exit node covered by Vesper?
# Builds a pretend Umbrel (Docker in Docker), a Tailscale control server and a "phone", then
# connects Vesper through WARP and looks at the phone from the outside: exit-node-test.sh <image>
set -euo pipefail
image=$1
tailscale=tailscale/tailscale:v1.106.6
hs=$(mktemp -d)
trap 'docker rm -f umb hs phone >/dev/null 2>&1; docker network rm wan >/dev/null 2>&1; true' EXIT

cat > "$hs/config.yaml" <<'YAML'
server_url: http://10.99.0.3:8080
listen_addr: 0.0.0.0:8080
noise: {private_key_path: /var/lib/headscale/noise.key}
prefixes: {v4: 100.64.0.0/10, v6: "fd7a:115c:a1e0::/48", allocation: sequential}
derp: {server: {enabled: false}, urls: ["https://controlplane.tailscale.com/derpmap/default"]}
database: {type: sqlite, sqlite: {path: /var/lib/headscale/db.sqlite}}
dns: {magic_dns: true, base_domain: lab.internal, override_local_dns: false, nameservers: {global: []}}
unix_socket: /var/run/headscale/headscale.sock
YAML
docker network create --ipv6 --subnet 10.99.0.0/24 --subnet fd99::/64 wan >/dev/null
docker run -d --name hs --network wan --ip 10.99.0.3 --tmpfs /var/run/headscale -v "$hs:/etc/headscale" headscale/headscale:stable serve >/dev/null
docker run -d --name umb --privileged --network wan --ip 10.99.0.10 --sysctl net.ipv6.conf.all.forwarding=1 \
  docker:29-dind dockerd --host=unix:///var/run/docker.sock >/dev/null
umb() { docker exec umb "$@"; }
for _ in $(seq 60); do umb docker info >/dev/null 2>&1 && break; sleep 1; done
docker pull -q "$tailscale"
docker save "$image" "$tailscale" | docker exec -i umb docker load -q
docker exec hs headscale users create lab >/dev/null
key=$(docker exec hs headscale preauthkeys create -u 1 --reusable -e 1h | tail -1)

# The options of the official Umbrel app.
umb docker run -d --name ts --network host -e TS_DEBUG_FIREWALL_MODE=nftables --cap-add NET_ADMIN \
  --cap-add NET_RAW --device /dev/net/tun "$tailscale" tailscaled >/dev/null
docker run -d --name phone --network wan --sysctl net.ipv6.conf.all.disable_ipv6=0 --cap-add NET_ADMIN --cap-add NET_RAW --device /dev/net/tun "$tailscale" tailscaled >/dev/null
sleep 3
umb docker exec ts tailscale up --login-server http://10.99.0.3:8080 --authkey "$key" --hostname umbrel --advertise-exit-node --accept-routes=false 2>&1 | tail -2
docker exec phone tailscale up --login-server http://10.99.0.3:8080 --authkey "$key" --hostname phone
docker exec hs headscale nodes approve-routes -i 1 -r 0.0.0.0/0,::/0 >/dev/null
sleep 3
docker exec phone tailscale set --exit-node=umbrel
docker exec phone tailscale ping -c 3 umbrel | tail -1

umb mkdir -p /v/data /v/run
umb chmod -R 777 /v
umb docker run -d --name engine --network host --cap-drop ALL --cap-add NET_ADMIN --cap-add NET_RAW \
  --cap-add SETGID --cap-add KILL --cap-add DAC_OVERRIDE --device /dev/net/tun -v /v/data:/data \
  -v /v/run:/run/vesper -v /var/run/docker.sock:/var/run/docker.sock:ro "$image" engine >/dev/null
umb docker run -d --name web --network host --user 1000:1000 -v /v/run:/run/vesper "$image" web >/dev/null
sleep 3
rpc() { umb wget -qO- -T 90 --header 'x-vesper: 1' --post-data "${2:-{\}}" "http://127.0.0.1:8080/api/rpc/$1"; }
seen() {
  for v in 4 6; do
    case $v in 4) host=1.1.1.1 ;; 6) host='[2606:4700:4700::1111]' ;; esac
    echo "$1 IPv$v: $(docker exec phone timeout 12 wget -qO- -T 10 "http://$host/cdn-cgi/trace" 2>&1 | grep -E '^(warp|loc|wget)' | tr '\n' ' ')"
  done
  echo "$1 by name: $(docker exec phone timeout 12 wget -qO- -T 10 https://www.cloudflare.com/cdn-cgi/trace 2>&1 | grep -E '^(warp|loc|wget)' | tr '\n' ' ')"
}
rpc init_core >/dev/null
seen "Vesper off,"
rpc tunnel_connect '{"options":{"mode":"warp_fast_shield","transport":"tun","nodes":[],"blocked_packages":[]}}' | jq -c '.result|{phase,message,warp}'
sleep 2
result=$(seen "Vesper on,")
echo "$result"
umb ip -6 rule
umb ip -6 route show table 2022 || true
umb docker logs engine 2>&1 | cut -c1-300 | tail
# Nothing may get out beside the tunnel, and IPv4 has to work.
! grep -q 'warp=off' <<< "$result" && grep -q 'IPv4: .*warp=on' <<< "$result"
