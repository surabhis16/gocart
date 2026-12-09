#!/usr/bin/env bash
# Disaster-recovery drill: lose every data volume, then restore from backup.
#
#   ./scripts/dr-drill.sh               # against docker compose
#
# 1. places orders and takes a backup
# 2. places a few more orders AFTER the backup
# 3. destroys all four data volumes (the disaster)
# 4. restarts the stack: it comes up empty, so the loss is visible
# 5. restores from the backup and checks the orders came back
#
# It reports the two numbers a recovery plan is judged by:
#   RPO (recovery point objective): how much work is lost. Here: the orders
#       placed after the last backup. They are gone, and the drill shows how many.
#   RTO (recovery time objective): how long the system is down. Here: the time
#       from "volumes destroyed" until orders are being taken again.
#
# Destroys the data of the running stack, so it asks first (YES=1 skips).
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE="${COMPOSE:-docker compose}"
PROJECT="${COMPOSE_PROJECT_NAME:-gocart}"
VOLUMES="${VOLUMES:-product-data order-data payment-data cart-data}"
PRODUCT="${PRODUCT:-http://localhost:8080}"
ORDER="${ORDER:-http://localhost:8081}"
BEFORE="${BEFORE:-12}"     # orders placed before the backup
AFTER="${AFTER:-3}"        # orders placed after it (these are lost)
export PRODUCT ORDER ADMIN_KEY="${ADMIN_KEY:-dev-admin-key}"
export IDENTITY_SECRET="${IDENTITY_SECRET-dev-identity-secret-change-me-0123456789}"
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

if [ "${YES:-}" != "1" ]; then
  echo "This destroys the data volumes of project '$PROJECT' and restores them from a fresh backup."
  read -r -p "Type yes to continue: " ans
  [ "$ans" = "yes" ] || { echo "cancelled"; exit 1; }
fi

orders_now() { curl -fsS "$ORDER/metrics" | awk '/^gocart_orders\{/ {s+=$2} END {printf "%d", s}'; }

# place N one-unit orders for a fresh product; prints how many were confirmed
place() {
python3 - "$1" "$2" <<'PY'
import base64, hashlib, hmac, json, os, sys, time, urllib.request, urllib.error, uuid
n, tag = int(sys.argv[1]), sys.argv[2]
P, O, ADMIN = os.environ["PRODUCT"], os.environ["ORDER"], os.environ["ADMIN_KEY"]
def call(method, url, body=None, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as r: return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")
def identity(c):
    s = os.environ.get("IDENTITY_SECRET", "")
    if not s: return {}
    b = lambda x: base64.urlsafe_b64encode(x).rstrip(b"=").decode()
    body = "v1." + b(json.dumps({"sub": c, "exp": int(time.time()) + 300}, separators=(",", ":")).encode())
    return {"X-Gocart-Identity": body + "." + b(hmac.new(s.encode(), body.encode(), hashlib.sha256).digest())}
code, prd = call("POST", P + "/products", {"name": "DR drill " + tag, "price_minor": 5000, "stock": n + 5}, {"Authorization": "Bearer " + ADMIN})
assert code == 201, "could not create product (%s)" % code
ok = 0
for i in range(n):
    c = "cust_dr_%s" % tag
    code, _ = call("POST", O + "/orders", {"customer_id": c, "payment_token": "tok_visa", "items": [{"product_id": prd["id"], "quantity": 1}]},
                   {"Idempotency-Key": "dr-%s-%s-%d" % (tag, uuid.uuid4().hex[:6], i), **identity(c)})
    ok += code in (200, 201, 202)
print(ok)
PY
}

for _ in $(seq 1 60); do curl -fsS "$ORDER/healthz" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "$ORDER/healthz" >/dev/null || { echo "order service is not healthy; start the stack first" >&2; exit 1; }

run="$(date +%H%M%S)"
say "1. Place $BEFORE orders, then take a backup"
place "$BEFORE" "a$run" >/dev/null
sleep 3   # let the reconciler finish them
BEFORE_COUNT="$(orders_now)"
echo "  orders in the system: $BEFORE_COUNT"
OUT="$(BACKUP_DIR="${BACKUP_DIR:-backups}" ./scripts/backup.sh)"; echo "$OUT" | sed 's/^/  /'
DIR="$(echo "$OUT" | sed -n 's/^Backup written to \([^ ]*\) .*/\1/p')"
[ -n "$DIR" ] || { echo "could not find the backup directory" >&2; exit 1; }

say "2. Place $AFTER more orders after the backup (these will be lost)"
place "$AFTER" "b$run" >/dev/null
sleep 3
FULL_COUNT="$(orders_now)"
echo "  orders in the system: $FULL_COUNT"

say "3. Disaster: stop everything and destroy all data volumes"
$COMPOSE down >/dev/null   # removes the containers (not the volumes); a volume that a container still references cannot be deleted
T0=$(date +%s)
for v in $VOLUMES; do docker volume rm "${PROJECT}_${v}" >/dev/null; echo "  destroyed $v"; done

say "4. Restart: the system comes up empty"
$COMPOSE up -d --wait >/dev/null
EMPTY_COUNT="$(orders_now)"
echo "  orders in the system: $EMPTY_COUNT"

say "5. Restore from $DIR"
YES=1 ./scripts/restore.sh "$DIR" | sed 's/^/  /'
T1=$(date +%s)
RESTORED="$(orders_now)"

say "Result"
echo "  before the backup  $BEFORE_COUNT orders"
echo "  at the disaster    $FULL_COUNT orders"
echo "  after the restore  $RESTORED orders"
echo "  RPO: $(( FULL_COUNT - RESTORED )) orders lost (placed after the backup)"
echo "  RTO: $(( T1 - T0 ))s from the disaster to taking orders again"
if [ "$RESTORED" = "$BEFORE_COUNT" ] && [ "$EMPTY_COUNT" = "0" ]; then
  echo "  PASS: everything up to the backup is back, exactly."
else
  echo "  FAIL: expected $BEFORE_COUNT orders after the restore (and 0 right after the disaster)" >&2; exit 1
fi