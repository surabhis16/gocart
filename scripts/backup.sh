#!/usr/bin/env bash
# Back up every service's data volume (Docker Compose, file store).
#
#   ./scripts/backup.sh                 # writes backups/gocart-<UTC timestamp>/
#   BACKUP_DIR=/mnt/usb ./scripts/backup.sh
#
# Each service owns one volume (product-data, order-data, payment-data,
# cart-data). The services are paused for the second or two the copy takes, so
# no write lands half-way through, then resumed; customers see a short pause,
# not an error. Each volume becomes one .tar.gz. MANIFEST records a sha256 per
# archive, the time, and how many orders existed (so a restore can be checked).
#
# Uses a throwaway alpine container to read the volumes (the service images
# are `scratch`: no shell, no tar).
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE="${COMPOSE:-docker compose}"
PROJECT="${COMPOSE_PROJECT_NAME:-gocart}"
VOLUMES="${VOLUMES:-product-data order-data payment-data cart-data}"
ORDER="${ORDER:-http://localhost:8081}"
ROOT="${BACKUP_DIR:-backups}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="$ROOT/gocart-$STAMP"
SERVICES="${SERVICES:-product-service order-service payment-service cart-service}"

orders_now() {
  curl -fsS "$ORDER/metrics" 2>/dev/null | awk '/^gocart_orders\{/ {s+=$2} END {printf "%d", s}'
}

mkdir -p "$DEST"
ABS="$(cd "$DEST" && pwd)"
count="$(orders_now || true)"; count="${count:-unknown}"

resume() { $COMPOSE unpause $SERVICES >/dev/null 2>&1 || true; }
trap resume EXIT
echo "Pausing services for the copy"
$COMPOSE pause $SERVICES >/dev/null
t0=$(date +%s)
for v in $VOLUMES; do
  docker run --rm -v "${PROJECT}_${v}:/data:ro" -v "$ABS:/backup" alpine \
    tar czf "/backup/$v.tar.gz" -C /data .
  echo "  $v  $(du -h "$ABS/$v.tar.gz" | cut -f1)"
done
resume; trap - EXIT
echo "Services resumed after $(( $(date +%s) - t0 ))s"

{
  echo "created=$STAMP"
  echo "project=$PROJECT"
  echo "orders=$count"
  for v in $VOLUMES; do
    echo "sha256 $(cd "$ABS" && sha256sum "$v.tar.gz")"
  done
} > "$ABS/MANIFEST"

echo "Backup written to $DEST  (orders at this moment: $count)"
echo "Restore with: ./scripts/restore.sh $DEST"
