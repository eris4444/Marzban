#!/usr/bin/env bash
# End-to-end test for per-node inbound selection (nodes.allowed_inbounds).
#
#   tests/e2e/run.sh <new-image> <sqlite|mysql|mariadb>
#
# 1. installs upstream Marzban ($OLD_IMAGE), adds a user and a node,
# 2. upgrades that same database with <new-image> and proves the old rows are untouched,
# 3. runs four real marzban-node containers (rest and rpyc) with different selections and checks
#    which inbound ports each node really listens on (edit, core restart and reconnect included)
#    while the panel's own core runs none (MAIN_CORE_INBOUNDS=none, the default),
# 4. puts a node on the panel server itself with local-node.sh and checks that this server serves
#    only that node's inbounds, and nothing once the node is disabled,
# 5. checks MAIN_CORE_INBOUNDS=auto (the panel's core runs what no node picked),
# 6. rolls the database back and starts upstream Marzban on it again.
# Needs docker, curl, jq and python3 on Linux (GitHub's ubuntu runner).
set -uo pipefail

IMAGE=${1:?usage: run.sh <image> <sqlite|mysql|mariadb>}
DB=${2:?usage: run.sh <image> <sqlite|mysql|mariadb>}
OLD_IMAGE=${OLD_IMAGE:-gozargah/marzban:v0.8.4}
NODE_IMAGE=${NODE_IMAGE:-gozargah/marzban-node:latest}
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d)
API=http://127.0.0.1:8000/api
ALL_PORTS="20001 20002 20003 20004 20006"  # VMESS_TCP VLESS_TCP TROJAN_TCP SS_TCP EXTRA_DOKO
PASS=0
FAIL=0
TOKEN=
# env sudo admin first; a real database admin is created in step 1 so users get an owner
ADMIN_USER=admin
ADMIN_PASS=admin

ok() { echo "  PASS  $*"; PASS=$((PASS + 1)); }
bad() { echo "  FAIL  $*"; FAIL=$((FAIL + 1)); }
check() { local name=$1; shift; if "$@"; then ok "$name"; else bad "$name"; fi; }

cleanup() {
  if [ -f "$WORK/local-node/docker-compose.yml" ]; then
    (cd "$WORK/local-node" && docker compose down >/dev/null 2>&1)
  fi
  docker rm -f panel node-a node-b node-c node-e e2e-db >/dev/null 2>&1
  docker network rm e2e-net >/dev/null 2>&1
  return 0
}

# one-off container on the panel's database and data dir
run_panel() {
  local image=$1; shift
  docker run --rm --network host --env-file "$WORK/env" -e PYTHONPATH=/code \
    -v "$WORK/data:/var/lib/marzban" -v "$HERE:/e2e:ro" -v "$WORK:/out" "$image" "$@"
}

login() {
  local deadline=$((SECONDS + 180))
  TOKEN=
  while [ -z "$TOKEN" ] || [ "$TOKEN" = null ]; do
    if ((SECONDS > deadline)); then
      echo "panel did not come up"; docker logs panel 2>&1 | tail -60; exit 1
    fi
    sleep 2
    TOKEN=$(curl -s -X POST "$API/admin/token" -d "username=$ADMIN_USER&password=$ADMIN_PASS" |
      jq -r .access_token 2>/dev/null)
  done
}

# start_panel IMAGE [extra docker run options]
start_panel() {
  local image=$1; shift
  docker rm -f panel >/dev/null 2>&1
  docker run -d --name panel --network host --env-file "$WORK/env" "$@" \
    -v "$WORK/data:/var/lib/marzban" "$image" >/dev/null
  login
}

# api METHOD PATH [JSON] -> prints the HTTP code, response body goes to $WORK/resp
api() {
  local args=(-s -o "$WORK/resp" -w '%{http_code}' -X "$1" -H "Authorization: Bearer $TOKEN")
  if [ $# -ge 3 ]; then args+=(-H 'Content-Type: application/json' -d "$3"); fi
  curl "${args[@]}" "$API$2"
}
body() { jq -c "$1" "$WORK/resp"; }

wait_db() {
  local deadline=$((SECONDS + 150))
  until run_panel "$IMAGE" python -c \
    "import sqlalchemy, config; sqlalchemy.create_engine(config.SQLALCHEMY_DATABASE_URL).connect()" >/dev/null 2>&1; do
    if ((SECONDS > deadline)); then echo "database did not come up"; exit 1; fi
    sleep 3
  done
}

port_open() { timeout 2 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; }

# expect_ports LABEL IP "ports that must listen" "ports that must not"
expect_ports() {
  local label=$1 ip=$2 open=$3 closed=$4 deadline=$((SECONDS + 90)) wrong p
  while :; do
    wrong=
    for p in $open; do port_open "$ip" "$p" || wrong+=" $p:closed"; done
    for p in $closed; do port_open "$ip" "$p" && wrong+=" $p:open"; done
    if [ -z "$wrong" ]; then ok "$label"; return; fi
    if ((SECONDS > deadline)); then bad "$label (wrong:$wrong)"; return; fi
    sleep 2
  done
}

wait_connected() {
  local deadline=$((SECONDS + 150)) n s missing
  while :; do
    api GET /nodes >/dev/null
    missing=
    for n in "$@"; do
      s=$(jq -r --arg n "$n" '.[] | select(.name == $n) | .status' "$WORK/resp")
      [ "$s" = connected ] || missing+=" $n=$s"
    done
    if [ -z "$missing" ]; then ok "connected: $*"; return 0; fi
    if ((SECONDS > deadline)); then bad "not connected:$missing"; jq . "$WORK/resp"; return 1; fi
    sleep 2
  done
}

log_count() { docker logs panel 2>&1 | grep -cF "$1"; }

# wait_log_more TEXT COUNT_BEFORE
wait_log_more() {
  local deadline=$((SECONDS + 90))
  until (($(log_count "$1") > $2)); do
    if ((SECONDS > deadline)); then return 1; fi
    sleep 1
  done
}

ip_of() { docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1"; }

cleanup
trap cleanup EXIT

case $DB in
  sqlite)
    DB_URL=sqlite:////var/lib/marzban/db.sqlite3 ;;
  mysql)
    docker run -d --name e2e-db --network host -e MYSQL_ROOT_PASSWORD=e2epass \
      -e MYSQL_DATABASE=marzban mysql:8.0 >/dev/null
    DB_URL=mysql+pymysql://root:e2epass@127.0.0.1:3306/marzban ;;
  mariadb)
    docker run -d --name e2e-db --network host -e MARIADB_ROOT_PASSWORD=e2epass \
      -e MARIADB_DATABASE=marzban mariadb:lts >/dev/null
    DB_URL=mysql+pymysql://root:e2epass@127.0.0.1:3306/marzban ;;
  *)
    echo "unknown database: $DB"; exit 2 ;;
esac

mkdir -p "$WORK/data"
cp "$HERE/xray_config.json" "$WORK/data/xray_config.json"
cat >"$WORK/env" <<EOF
SQLALCHEMY_DATABASE_URL=$DB_URL
XRAY_JSON=/var/lib/marzban/xray_config.json
SUDO_USERNAME=admin
SUDO_PASSWORD=admin
UVICORN_PORT=8000
USER_ACTIVITY_LOG=True
EOF

USER_JSON='{"username":"%s","proxies":{"vmess":{},"vless":{},"trojan":{},"shadowsocks":{}},"inbounds":{},"status":"active"}'

echo "== [$DB] 1. existing install on $OLD_IMAGE"
wait_db
start_panel "$OLD_IMAGE"
code=$(api POST /admin '{"username":"owner","password":"owner-pass-1","is_sudo":true}')
check "old panel: create sudo admin owner" [ "$code" = 200 ]
ADMIN_USER=owner
ADMIN_PASS=owner-pass-1
login
code=$(api POST /user "$(printf "$USER_JSON" alice)")
check "old panel: create user alice" [ "$code" = 200 ]
code=$(api POST /node '{"name":"old-node","address":"192.0.2.10","add_as_new_host":true}')
check "old panel: create node old-node (+ hosts)" [ "$code" = 200 ]
for _ in $(seq 30); do
  api GET /hosts >/dev/null
  [ "$(jq '[.[][]] | map(select(.address == "192.0.2.10")) | length' "$WORK/resp")" -gt 0 ] && break
  sleep 1
done
docker stop panel >/dev/null
run_panel "$OLD_IMAGE" python /e2e/dump_db.py /out/before.json

echo "== [$DB] 2. upgrade the same database to $IMAGE"
run_panel "$IMAGE" alembic upgrade head >"$WORK/upgrade.log" 2>&1
cat "$WORK/upgrade.log"
check "migration 2b231de97dc3 -> 4c2b9a7e1f36 ran" grep -q "2b231de97dc3 -> 4c2b9a7e1f36" "$WORK/upgrade.log"
run_panel "$IMAGE" python /e2e/dump_db.py /out/after.json
check "old rows unchanged, only an empty nodes.allowed_inbounds column added" \
  python3 "$HERE/compare_db.py" "$WORK/before.json" "$WORK/after.json"

start_panel "$IMAGE"
api GET /nodes >/dev/null
check "old-node has no selection (null)" [ "$(body '.[] | select(.name == "old-node") | .allowed_inbounds')" = null ]
api GET /users >/dev/null
check "user alice still there" [ "$(body '[.users[].username]')" = '["alice"]' ]
# wait for the core to start first, otherwise "closed" would pass before it even runs
check "panel log says the main core runs no inbounds" \
  wait_log_more 'Main core runs no inbounds (MAIN_CORE_INBOUNDS=none)' 0
sleep 3
expect_ports "main core runs no inbound (nodes only, the default)" 127.0.0.1 "" "$ALL_PORTS"
api GET /node/settings >/dev/null
check "node settings report main_core_inbounds=none" [ "$(body .main_core_inbounds)" = '"none"' ]

echo "== [$DB] 3. real nodes with different selections (a, b, c: rest; e: rpyc)"
api GET /node/settings >/dev/null
jq -r .certificate "$WORK/resp" >"$WORK/client.pem"
docker network create e2e-net >/dev/null
for n in a b c e; do
  protocol=rest
  [ "$n" = e ] && protocol=rpyc
  mkdir -p "$WORK/node-$n"
  cp "$WORK/client.pem" "$WORK/node-$n/ssl_client_cert.pem"
  docker run -d --name "node-$n" --network e2e-net -e SERVICE_PROTOCOL=$protocol \
    -e SSL_CLIENT_CERT_FILE=/var/lib/marzban-node/ssl_client_cert.pem \
    -v "$WORK/node-$n:/var/lib/marzban-node" "$NODE_IMAGE" >/dev/null
done
IP_A=$(ip_of node-a); IP_B=$(ip_of node-b); IP_C=$(ip_of node-c); IP_E=$(ip_of node-e)
expect_ports "node services listening" "$IP_A" 62050 ""
expect_ports "node services listening" "$IP_B" 62050 ""
expect_ports "node services listening" "$IP_C" 62050 ""
expect_ports "node services listening (rpyc)" "$IP_E" 62050 ""

code=$(api POST /node "{\"name\":\"node-a\",\"address\":\"$IP_A\",\"add_as_new_host\":false,\"allowed_inbounds\":[\"VMESS_TCP\"]}")
check "create node-a with [VMESS_TCP]" [ "$code" = 200 ]
check "node-a returns its selection" [ "$(body .allowed_inbounds)" = '["VMESS_TCP"]' ]
NODE_A=$(body .id)
code=$(api POST /node "{\"name\":\"node-b\",\"address\":\"$IP_B\",\"add_as_new_host\":false,\"allowed_inbounds\":[\"VLESS_TCP\",\"TROJAN_TCP\",\"VLESS_TCP\"]}")
check "create node-b with [VLESS_TCP, TROJAN_TCP]" [ "$code" = 200 ]
check "node-b selection saved without duplicates" [ "$(body .allowed_inbounds)" = '["VLESS_TCP","TROJAN_TCP"]' ]
NODE_B=$(body .id)
code=$(api POST /node "{\"name\":\"node-c\",\"address\":\"$IP_C\",\"add_as_new_host\":false}")
check "create node-c without a selection" [ "$code" = 200 ]
check "node-c selection is null" [ "$(body .allowed_inbounds)" = null ]
code=$(api POST /node "{\"name\":\"node-e\",\"address\":\"$IP_E\",\"add_as_new_host\":false,\"allowed_inbounds\":[\"TROJAN_TCP\"]}")
check "create rpyc node-e with [TROJAN_TCP]" [ "$code" = 200 ]
NODE_E=$(body .id)

code=$(api POST /node '{"name":"bad","address":"192.0.2.20","allowed_inbounds":["NOPE"]}')
check "unknown tag rejected on create (422)" [ "$code" = 422 ]
check "error names the field" grep -q "Inbound NOPE doesn't exist" "$WORK/resp"
code=$(api PUT "/node/$NODE_A" '{"allowed_inbounds":["VMESS_TCP","NOPE"]}')
check "unknown tag rejected on edit (422)" [ "$code" = 422 ]
api GET /nodes >/dev/null
check "rejected requests added no node" [ "$(body '[.[].name] | sort')" = '["node-a","node-b","node-c","node-e","old-node"]' ]
check "rejected edit kept node-a's selection" \
  [ "$(body '.[] | select(.name == "node-a") | .allowed_inbounds')" = '["VMESS_TCP"]' ]

# tags that have a host with this address
hosts_for() {
  api GET /hosts >/dev/null
  jq -c --arg a "$1" '[to_entries[] | select(any(.value[]; .address == $a)) | .key]' "$WORK/resp"
}
code=$(api POST /node '{"name":"node-d","address":"192.0.2.30","add_as_new_host":true,"allowed_inbounds":["VMESS_TCP"]}')
check "create node-d with [VMESS_TCP] and add_as_new_host" [ "$code" = 200 ]
NODE_D=$(body .id)
for _ in $(seq 30); do [ "$(hosts_for 192.0.2.30)" != '[]' ] && break; sleep 1; done
sleep 2
check "node-d got a host only for VMESS_TCP" [ "$(hosts_for 192.0.2.30)" = '["VMESS_TCP"]' ]
code=$(api DELETE "/node/$NODE_D")
check "delete node-d" [ "$code" = 200 ]

wait_connected node-a node-b node-c node-e
expect_ports "node-a runs only VMESS_TCP (+ non-user inbound)" "$IP_A" "20001 20006" "20002 20003 20004"
expect_ports "node-b runs only VLESS_TCP + TROJAN_TCP" "$IP_B" "20002 20003 20006" "20001 20004"
expect_ports "node-c (no selection) runs every inbound" "$IP_C" "$ALL_PORTS" ""
expect_ports "rpyc node-e runs only TROJAN_TCP" "$IP_E" "20003 20006" "20001 20002 20004"
expect_ports "main core still runs no inbound" 127.0.0.1 "" "$ALL_PORTS"
check "panel log says which inbounds node-b gets" \
  bash -c "docker logs panel 2>&1 | grep -qF 'Node \"node-b\" gets only these inbounds: VLESS_TCP, TROJAN_TCP'"

MARZBAN_CONTAINER=panel bash "$HERE/../../node-inbounds-check.sh" >"$WORK/check.log" 2>&1
cat "$WORK/check.log"
check "check script sees the feature code" grep -qF "per-node inbound code: present" "$WORK/check.log"
check "check script sees nodes-only mode" grep -qF "== MAIN_CORE_INBOUNDS=none" "$WORK/check.log"
check "check script sees the main core running (API inbound only)" \
  bash -c "! grep -qF 'no Xray process runs' '$WORK/check.log'"
check "check script lists what the main server leaves out" \
  grep -qF "main server leaves out: SS_TCP, TROJAN_TCP, VLESS_TCP, VMESS_TCP" "$WORK/check.log"
check "check script finds no problems" grep -qx "no problems found" "$WORK/check.log"
# something else answering on node-b's VMESS_TCP port must show up as a problem
docker exec -d node-b python3 -c '
import socket, time
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", 20001))
s.listen(8)
s.settimeout(1)
end = time.time() + 40
while time.time() < end:
    try:
        s.accept()[0].close()
    except OSError:
        pass'
expect_ports "stray listener on node-b:20001" "$IP_B" 20001 ""
MARZBAN_CONTAINER=panel bash "$HERE/../../node-inbounds-check.sh" >"$WORK/check2.log" 2>&1
check "check script reports the open VMESS_TCP port on node-b" \
  grep -qF 'PROBLEM: VMESS_TCP on node "node-b": should not run, but the port is open' "$WORK/check2.log"
expect_ports "stray listener on node-b gone" "$IP_B" "" 20001

before=$(log_count 'Connected to "node-e" node')
code=$(api PUT "/node/$NODE_E" '{"allowed_inbounds":["VLESS_TCP"]}')
check "edit rpyc node-e to [VLESS_TCP]" [ "$code" = 200 ]
check "editing reconnects node-e" wait_log_more 'Connected to "node-e" node' "$before"
expect_ports "rpyc node-e now runs only VLESS_TCP" "$IP_E" "20002 20006" "20001 20003 20004"

before=$(log_count 'Connected to "node-a" node')
code=$(api PUT "/node/$NODE_A" '{"allowed_inbounds":["SS_TCP"]}')
check "edit node-a to [SS_TCP]" [ "$code" = 200 ]
check "edit returns the new selection" [ "$(body .allowed_inbounds)" = '["SS_TCP"]' ]
check "editing the selection reconnects node-a" wait_log_more 'Connected to "node-a" node' "$before"
expect_ports "node-a now runs only SS_TCP" "$IP_A" "20004 20006" "20001 20002 20003"
expect_ports "main core still runs no inbound after node edits" 127.0.0.1 "" "$ALL_PORTS"

before=$(log_count 'Xray core of "node-b" node restarted')
code=$(api POST /core/restart)
check "restart core" [ "$code" = 200 ]
check "core restart restarts node-b" wait_log_more 'Xray core of "node-b" node restarted' "$before"
expect_ports "after core restart node-b still runs only its inbounds" "$IP_B" "20002 20003 20006" "20001 20004"
expect_ports "after core restart node-a still runs only SS_TCP" "$IP_A" "20004 20006" "20001 20002 20003"
expect_ports "after core restart main core still runs no inbound" 127.0.0.1 "" "$ALL_PORTS"

before=$(log_count 'Connected to "node-b" node')
code=$(api POST "/node/$NODE_B/reconnect")
check "reconnect node-b" [ "$code" = 200 ]
check "reconnect reached node-b" wait_log_more 'Connected to "node-b" node' "$before"
expect_ports "after reconnect node-b still runs only its inbounds" "$IP_B" "20002 20003 20006" "20001 20004"

code=$(api POST /user "$(printf "$USER_JSON" bob)")
check "create user bob while nodes are restricted" [ "$code" = 200 ]
code=$(api PUT /user/bob '{"status":"disabled"}')
check "disable bob" [ "$code" = 200 ]
code=$(api DELETE /user/bob)
check "delete bob" [ "$code" = 200 ]
sleep 5
check "no 'handler not found' errors when pushing users to restricted nodes and main core" \
  bash -c "! docker logs panel 2>&1 | grep -E 'TagNotFoundError|handler not found'"

before=$(log_count 'Connected to "node-a" node')
code=$(api PUT "/node/$NODE_A" '{"allowed_inbounds":[]}')
check "clear node-a selection with []" [ "$code" = 200 ]
check "cleared selection is returned as null" [ "$(body .allowed_inbounds)" = null ]
check "clearing reconnects node-a" wait_log_more 'Connected to "node-a" node' "$before"
expect_ports "node-a runs every inbound again" "$IP_A" "$ALL_PORTS" ""

code=$(api PUT "/node/$NODE_B" '{"allowed_inbounds":[]}')
check "clear node-b selection" [ "$code" = 200 ]
code=$(api PUT "/node/$NODE_E" '{"allowed_inbounds":[]}')
check "clear node-e selection" [ "$code" = 200 ]
expect_ports "no node picks anything: main core still runs no inbound" 127.0.0.1 "" "$ALL_PORTS"

echo "== [$DB] 3b. a config made with the graphical editor's helpers"
# GUI_CONFIG_SCRIPT: app/dashboard/tests/e2eConfig.ts bundled for node (see the workflow)
if [ -n "${GUI_CONFIG_SCRIPT:-}" ]; then
  GUI_PORTS="20010 20011 20012 20013 20014 20015"
  api GET /core/config >/dev/null
  cp "$WORK/resp" "$WORK/config-before.json"
  code=$(api GET /core/x25519)
  check "x25519 endpoint gives a REALITY key pair" [ "$code" = 200 ]
  PRIV=$(jq -r .private_key "$WORK/resp")
  PUB=$(jq -r .public_key "$WORK/resp")
  api GET "/core/x25519?private_key=$PRIV" >/dev/null
  check "x25519 endpoint derives the same public key" [ "$(jq -r .public_key "$WORK/resp")" = "$PUB" ]
  node "$GUI_CONFIG_SCRIPT" "$WORK/config-before.json" "$PRIV" >"$WORK/config-gui.json"
  check "editor helpers build a config" [ -s "$WORK/config-gui.json" ]
  code=$(api PUT /core/config "$(cat "$WORK/config-gui.json")")
  check "panel and Xray accept the editor's config" [ "$code" = 200 ]
  [ "$code" = 200 ] || cat "$WORK/resp"
  api GET /core/config >/dev/null
  check "saved config has the 7 new inbounds" [ "$(jq '[.inbounds[].tag | select(startswith("GUI "))] | length' "$WORK/resp")" = 7 ]
  expect_ports "node-c runs the editor's inbounds" "$IP_C" "$GUI_PORTS" ""
  expect_ports "main core still runs no inbound" 127.0.0.1 "" "$GUI_PORTS"
  api GET /user/alice >/dev/null
  check "users get the new inbounds" jq -e '.inbounds.vless | index("GUI VLESS REALITY")' "$WORK/resp"
  check "REALITY links carry the public key of the generated private key" \
    bash -c "jq -r '.links[]' '$WORK/resp' | grep -qF 'pbk=$PUB'"

  jq '.outbounds += [{"tag": "BROKEN", "protocol": "no-such-protocol"}]' "$WORK/config-gui.json" >"$WORK/config-broken.json"
  code=$(api PUT /core/config "$(cat "$WORK/config-broken.json")")
  check "a config Xray can't load is refused (400)" [ "$code" = 400 ]
  check "the refusal quotes Xray" grep -qF "Xray rejected the config" "$WORK/resp"
  api GET /core/config >/dev/null
  check "the refused config was not saved" [ "$(jq '[.outbounds[].tag] | index("BROKEN")' "$WORK/resp")" = null ]
  expect_ports "nodes keep running after the refusal" "$IP_C" "$GUI_PORTS" ""

  code=$(api PUT /core/config "$(cat "$WORK/config-before.json")")
  check "put the original config back" [ "$code" = 200 ]
  expect_ports "editor's inbounds gone again" "$IP_C" "$ALL_PORTS" "$GUI_PORTS"
else
  echo "  (skipped: GUI_CONFIG_SCRIPT not set)"
fi

echo "== [$DB] 3c. user activity (USER_ACTIVITY_LOG)"
api GET /user/alice >/dev/null
ALICE_UUID=$(jq -r .proxies.vless.id "$WORK/resp")
ALICE_SUB=$(jq -r .subscription_url "$WORK/resp")
code=$(curl -s -o /dev/null -w '%{http_code}' -A "v2rayNG/1.10.8" -H "CF-Connecting-IP: 203.0.113.9" \
  "http://127.0.0.1:8000$ALICE_SUB")
check "alice fetches her subscription with v2rayNG" [ "$code" = 200 ]
# a VLESS client on the nodes' network opens a connection to a made-up site through a node
activity_client() {
  local ip=$1 site=$2
  cat >"$WORK/client-$site.json" <<JSON
{"log": {"loglevel": "warning"},
 "inbounds": [{"listen": "127.0.0.1", "port": 18080, "protocol": "dokodemo-door",
               "settings": {"address": "$site", "port": 80, "network": "tcp"}}],
 "outbounds": [{"protocol": "vless", "settings": {"vnext": [{"address": "$ip", "port": 20002,
               "users": [{"id": "$ALICE_UUID", "encryption": "none"}]}]}}]}
JSON
  docker run --rm --network e2e-net -v "$WORK/client-$site.json:/client.json:ro" --entrypoint bash "$NODE_IMAGE" -c '
    xray=$(command -v xray || echo /usr/local/bin/xray)
    "$xray" run -c /client.json >/tmp/client.log 2>&1 &
    sleep 3
    python3 -c "
import socket, time
s = socket.create_connection((\"127.0.0.1\", 18080), timeout=5)
s.sendall(b\"GET / HTTP/1.0\\r\\nHost: x\\r\\n\\r\\n\" + b\"x\" * 2000)
time.sleep(2)
s.close()"
    sleep 1; cat /tmp/client.log' >"$WORK/client-$site.log" 2>&1
}
# the nodes may still be restarting after step 3b put the old config back
wait_connected node-a node-e
expect_ports "node-a serves VLESS_TCP for alice" "$IP_A" 20002 ""
expect_ports "node-e serves VLESS_TCP for alice" "$IP_E" 20002 ""
has_site() { jq -e --arg h "$1" 'any(.sites[]; .host == $h)' "$WORK/resp" >/dev/null; }
for try in $(seq 45); do
  # (re)connect through every node whose site is still missing, every 20 s
  if ((try % 10 == 1)); then
    has_site e2e-activity-rest.example.com 2>/dev/null || activity_client "$IP_A" e2e-activity-rest.example.com
    has_site e2e-activity-rpyc.example.com 2>/dev/null || activity_client "$IP_E" e2e-activity-rpyc.example.com
  fi
  api GET /user/alice/activity >/dev/null
  has_site e2e-activity-rest.example.com && has_site e2e-activity-rpyc.example.com &&
    jq -e '([.traffic[] | .up + .down] | add // 0) > 0' "$WORK/resp" >/dev/null && break
  sleep 2
done
cat "$WORK/client-e2e-activity-rest.example.com.log"
jq -c . "$WORK/resp"
check "activity is on" [ "$(body .enabled)" = true ]
check "site seen through a REST node's log" has_site e2e-activity-rest.example.com
check "site seen through an rpyc node's log" has_site e2e-activity-rpyc.example.com
check "sites are listed per node" jq -e --argjson a "$NODE_A" \
  'any(.sites[]; .host == "e2e-activity-rest.example.com" and .nodes == [$a])' "$WORK/resp"
check "the IP alice connected from is recorded" jq -e '(.ips | length) > 0' "$WORK/resp"
check "upload and download are recorded apart" jq -e '([.traffic[] | .up] | add // 0) > 0' "$WORK/resp"
check "subscription app, device and IP are recorded" \
  jq -e 'any(.clients[]; .app == "v2rayNG" and .os == "Android" and .ip == "203.0.113.9")' "$WORK/resp"
check "node names come with the answer" jq -e --arg a "$NODE_A" '.nodes[$a] == "node-a"' "$WORK/resp"
check "activity lives in its own file, not the panel database" test -s "$WORK/data/activity.sqlite3"
code=$(api GET /user/nobody/activity)
check "activity of an unknown user is 404" [ "$code" = 404 ]

echo "== [$DB] 4. a node on the panel server itself (local-node.sh)"
LOCAL=$WORK/local-node
local_node() {
  MARZBAN_CONTAINER=panel NODE_DIR="$LOCAL" NODE_DATA="$WORK/local-node-data" NODE_IMAGE="$NODE_IMAGE" \
    bash "$HERE/../../local-node.sh" "$@"
}
INBOUNDS="SS_TCP,VMESS_TCP" local_node >"$WORK/local.log" 2>&1
code=$?
cat "$WORK/local.log"
echo "--- panel log about the local node"; docker logs panel 2>&1 | grep -F '"local"' | tail -n 20
echo "--- local node log"; (cd "$LOCAL" && docker compose logs --tail 30 2>&1)
check "local-node.sh installs and connects the node" [ "$code" = 0 ]
api GET /nodes >/dev/null
check "local node is in the panel on 127.0.0.1 with its selection" \
  [ "$(body '[.[] | select(.name == "local") | .address, .allowed_inbounds]')" = '["127.0.0.1",["SS_TCP","VMESS_TCP"]]' ]
LOCAL_ID=$(body '.[] | select(.name == "local") | .id')
expect_ports "panel server serves exactly the local node's inbounds" 127.0.0.1 "20001 20004 20006" "20002 20003"
PUBLIC_IP=$(hostname -I | awk '{print $1}')
check "local node service listens on 127.0.0.1 only" bash -c "! timeout 2 bash -c 'exec 3<>/dev/tcp/$PUBLIC_IP/62050'"
MARZBAN_CONTAINER=panel bash "$HERE/../../node-inbounds-check.sh" >"$WORK/check3.log" 2>&1
cat "$WORK/check3.log"
check "check script marks the node on the panel server" grep -qF '[runs on this panel server]' "$WORK/check3.log"
check "check script finds no problems with the local node" grep -qx "no problems found" "$WORK/check3.log"

code=$(api PUT "/node/$LOCAL_ID" '{"status":"disabled"}')
check "disable the local node" [ "$code" = 200 ]
expect_ports "local node disabled: nothing works on the panel server" 127.0.0.1 "" "$ALL_PORTS"
code=$(api PUT "/node/$LOCAL_ID" '{"status":"connecting"}')
check "enable the local node again" [ "$code" = 200 ]
wait_connected local
expect_ports "local node enabled: its inbounds work again" 127.0.0.1 "20001 20004 20006" "20002 20003"

local_node >"$WORK/local2.log" 2>&1
code=$?
cat "$WORK/local2.log"
check "running local-node.sh again succeeds" [ "$code" = 0 ]
check "running it again reuses the node" grep -qF 'is already in the panel' "$WORK/local2.log"
api GET /nodes >/dev/null
check "still exactly one local node" [ "$(body '[.[] | select(.address == "127.0.0.1")] | length')" = 1 ]

code=$(api DELETE "/node/$LOCAL_ID")
check "remove the local node from the panel" [ "$code" = 200 ]
(cd "$LOCAL" && docker compose down >/dev/null 2>&1)
expect_ports "local node removed: nothing listens on the panel server" 127.0.0.1 "" "$ALL_PORTS"

echo "== [$DB] 5. MAIN_CORE_INBOUNDS=auto"
start_panel "$IMAGE" -e MAIN_CORE_INBOUNDS=auto
api GET /node/settings >/dev/null
check "node settings report main_core_inbounds=auto" [ "$(body .main_core_inbounds)" = '"auto"' ]
expect_ports "auto: main core runs every inbound while no node picks any" 127.0.0.1 "$ALL_PORTS" ""
# editing a node while the panel's startup is still connecting it loses that connect (upstream)
wait_connected node-a node-b node-c node-e
code=$(api PUT "/node/$NODE_B" '{"allowed_inbounds":["VLESS_TCP","TROJAN_TCP"]}')
check "auto: pick VLESS_TCP + TROJAN_TCP for node-b" [ "$code" = 200 ]
expect_ports "auto: main core leaves out the picked inbounds" 127.0.0.1 "20001 20004 20006" "20002 20003"
check "auto: panel log says what the main core leaves out" \
  bash -c "docker logs panel 2>&1 | grep -qF 'Main core leaves out inbounds picked for nodes: TROJAN_TCP, VLESS_TCP'"
wait_connected node-a node-b node-c node-e
expect_ports "auto: node-b runs only its inbounds" "$IP_B" "20002 20003 20006" "20001 20004"
MARZBAN_CONTAINER=panel bash "$HERE/../../node-inbounds-check.sh" >"$WORK/check4.log" 2>&1
cat "$WORK/check4.log"
check "auto: check script sees auto mode" grep -qF "== MAIN_CORE_INBOUNDS=auto" "$WORK/check4.log"
check "auto: check script finds no problems" grep -qx "no problems found" "$WORK/check4.log"
local_node >"$WORK/local3.log" 2>&1
code=$?
cat "$WORK/local3.log"
check "auto: local-node.sh refuses to share ports with the main core" \
  bash -c "[ $code != 0 ] && grep -qF 'MAIN_CORE_INBOUNDS=auto' '$WORK/local3.log'"
code=$(api PUT "/node/$NODE_B" '{"allowed_inbounds":[]}')
check "auto: clear node-b selection" [ "$code" = 200 ]
expect_ports "auto: main core runs every inbound again" 127.0.0.1 "$ALL_PORTS" ""

echo "== [$DB] 6. roll back to $OLD_IMAGE"
docker logs panel >"$WORK/panel-new.log" 2>&1
docker stop panel >/dev/null
run_panel "$IMAGE" alembic downgrade 2b231de97dc3 >"$WORK/downgrade.log" 2>&1
cat "$WORK/downgrade.log"
check "migration 4c2b9a7e1f36 -> 2b231de97dc3 rolled back" grep -q "4c2b9a7e1f36 -> 2b231de97dc3" "$WORK/downgrade.log"
run_panel "$IMAGE" python /e2e/dump_db.py /out/rolled-back.json
check "column removed, all 5 nodes kept" python3 -c '
import json, sys
nodes = json.load(open(sys.argv[1]))["nodes"]
sys.exit(not (len(nodes) == 5 and not any("allowed_inbounds" in row for row in nodes)))
' "$WORK/rolled-back.json"
start_panel "$OLD_IMAGE"
check "upstream image migrates the rolled-back database without errors" \
  bash -c "! docker logs panel 2>&1 | grep -iE \"can't locate revision|CommandError\""
api GET /nodes >/dev/null
check "upstream image lists all 5 nodes" [ "$(body 'length')" = 5 ]
api GET /users >/dev/null
check "upstream image still has alice" [ "$(body '[.users[].username]')" = '["alice"]' ]

echo "== [$DB] $PASS passed, $FAIL failed"
if ((FAIL > 0)); then
  echo "--- new panel log"; tail -150 "$WORK/panel-new.log" 2>/dev/null
  echo "--- current panel log"; docker logs panel 2>&1 | tail -60
  for n in a b c e; do echo "--- node-$n log"; docker logs "node-$n" 2>&1 | tail -30; done
  exit 1
fi
