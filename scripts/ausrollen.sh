#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
KURZ="${1:?kurzname fehlt, z. B. handzeit}"
MIT_BFF="${2:-}"
STEMPEL="$(date +%Y%m%d-%H%M)"

tagestyp() {
  docker exec -i -w /app kalender python3 - <<'PY'
import json, urllib.request
from backend.database import SessionLocal
from backend.models import Setting
db = SessionLocal()
tok = db.query(Setting).filter(Setting.key == "feed_token").first().value
db.close()
for pfad in ("today", "tomorrow"):
    with urllib.request.urlopen(f"http://127.0.0.1:8085/api/day-type/{pfad}?token={tok}", timeout=15) as r:
        d = json.load(r)
    print(pfad, d.get("date"), d.get("type"), d.get("start"), d.get("end"))
PY
}

warte_gesund() {
  local name="$1"
  for _ in $(seq 1 60); do
    zustand="$(docker inspect --format '{{.State.Health.Status}}' "$name" 2>/dev/null || echo fehlt)"
    [ "$zustand" = healthy ] && return 0
    sleep 5
  done
  echo "FEHLER: $name nach 5 min nicht healthy (zuletzt: $zustand)" >&2
  return 1
}

echo "== 1. Tagestyp vorher"
vorher="$(tagestyp)"
echo "$vorher"

echo "== 2. DB-Kopie"
docker exec -i -w /app kalender python3 - "$KURZ" "$STEMPEL" <<'PY'
import sqlite3, sys
quelle = sqlite3.connect("data/kalender.db")
ziel_name = f"data/kalender.db.bak-vor-{sys.argv[1]}-{sys.argv[2]}"
ziel = sqlite3.connect(ziel_name)
quelle.backup(ziel)
ziel.close(); quelle.close()
print("  ", ziel_name)
PY

echo "== 3. Rueckfall-Image"
docker tag "$(docker inspect --format '{{.Image}}' kalender)" "kalender-rollback:vor-$KURZ"
echo "   kalender-rollback:vor-$KURZ"

echo "== 4. Bauen und starten"
docker compose up -d --build kalender
warte_gesund kalender

echo "== 5. Tagestyp nachher"
nachher="$(tagestyp)"
echo "$nachher"
if [ "$vorher" != "$nachher" ]; then
  echo "!! Tagestyp weicht ab. Rueckbau auf kalender-rollback:vor-$KURZ" >&2
  docker tag "kalender-rollback:vor-$KURZ" kalender-kalender:latest
  docker compose up -d --no-build kalender
  warte_gesund kalender
  echo "!! Zurueckgebaut. Bitte ansehen, bevor erneut ausgerollt wird." >&2
  exit 1
fi
echo "   gleich, in Ordnung"

if [ "$MIT_BFF" = "--mit-bff" ]; then
  echo "== 6. kalender-bff"
  ( cd ../saganta/infra && docker compose -f docker-compose.yml -f docker-compose.override.lan.yml up -d --build kalender-bff )
  warte_gesund saganta-kalender-bff
fi

echo "== Fertig: Kalender $(git rev-parse --short HEAD) laeuft"
