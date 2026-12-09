#!/usr/bin/env bash
# Restore the data volumes from a backup made by backup.sh.
#
#   ./scripts/restore.sh backups/gocart-20261202T101500Z
#   YES=1 ./scripts/restore.sh <dir>     # no confirmation prompt
#
# Checks every archive against MANIFEST first (a damaged backup is refused
# before anything is touched), stops the services, replaces the contents of
# each volume, starts them again, and compares the order count with the one
# recorded in the backup.
set -euo pipefail
cd "$(dirname "$0")/.."

SRC="${1:-}"
[ -n "$SRC" ] && [ -f "$SRC/MANIFEST" ] || { echo "usage: $0 <backup dir containing MANIFEST>" >&2; exit 2; }
SRC="$(cd "$SRC" && pwd)"

COMPOSE="${COMPOSE:-docker compose}"
PROJECT="${COMPOSE_PROJECT_NAME:-$(sed -n 's/^project=//p' "$SRC/MANIFEST")}"
PROJECT="${PROJECT:-gocart}"
ORDER="${ORDER:-http://localhost:8081}"
want_orders="$(sed -n 's/^orders=//p' "$SRC/MANIFEST")"
VOLS="$(awk '$1=="sha256" {sub(/\.tar\.gz$/,"",$3); print $3}' "$SRC/MANIFEST")"

echo "Checking the backup"
(cd "$SRC" && awk '$1=="sha256" {print $2"  "$3}' MANIFEST | sha256sum -c --quiet -) \
  || { echo "backup is damaged; nothing was changed" >&2; exit 1; }
echo "  all archives match their checksums"

if [ "${YES:-}" != "1" ]; then
  echo "This replaces the data of: $VOLS (project $PROJECT)"
  read -r -p "Type yes to continue: " ans
  [ "$ans" = "yes" ] || { echo "cancelled"; exit 1; }
fi

t0=$(date +%s)
echo "Stopping services"
$COMPOSE stop >/dev/null
for v in $VOLS; do
  docker run --rm -v "${PROJECT}_${v}:/data" -v "$SRC:/backup:ro" alpine \
    sh -c "find /data -mindepth 1 -delete && tar xzf /backup/$v.tar.gz -C /data"
  echo "  restored $v"
done
echo "Starting services"
$COMPOSE up -d --wait >/dev/null

got="$(curl -fsS "$ORDER/metrics" | awk '/^gocart_orders\{/ {s+=$2} END {printf "%d", s}')"
echo "Back in service after $(( $(date +%s) - t0 ))s"
if [ "$want_orders" = "unknown" ] || [ -z "$want_orders" ]; then
  echo "Orders after restore: $got"
elif [ "$got" = "$want_orders" ]; then
  echo "Orders after restore: $got (matches the backup)"
else
  echo "Orders after restore: $got but the backup recorded $want_orders" >&2; exit 1
fi
