"""Macht aus "Nietzsche lesen" das Ziel "Lesen" und haengt die Bibliothek als Messquelle an.

Entscheid 2026-11-14: die Lesezeit aus der Bibliothek (host :8150) zaehlt
auf ein Wochenziel. Der Leser meldet, solange die Seite sichtbar ist; die Bibliothek
schickt das als `quelle=bibliothek` an `/api/zeit/ingest`. Damit die Minuten auf
ein Ziel zaehlen, braucht das Ziel die Quelle (`HabitQuelle`, dienst `bibliothek`,
Kennung leer): ohne sie laegen die Messungen in `zeit_ist` und zaehlten nirgends,
und zwar lautlos.

Umbenannt statt neu angelegt: die bisherigen Sitzungen und das Wochenziel bleiben
am selben Habit. Ein zweites Ziel daneben haette die Lesezeit geteilt.

Umkehrbar mit `--zuruecksetzen` (alter Name, Quelle wieder weg).

Aufruf im Container (Trockenlauf ist die Vorgabe):
    docker exec -i kalender python - < scripts/lesen-habit-einrichten.py
    docker exec -i kalender python - --schreiben < scripts/lesen-habit-einrichten.py
"""
import argparse
import sys

sys.path.insert(0, "/app")

from backend.database import SessionLocal  # noqa: E402
from backend.models import Habit, HabitQuelle  # noqa: E402

ALT = "Nietzsche lesen"
NEU = "Lesen"
DIENST = "bibliothek"
KENNUNG = ""


def anwenden(db, schreiben: bool, zuruecksetzen: bool) -> list[str]:
    von, nach = (NEU, ALT) if zuruecksetzen else (ALT, NEU)
    zeilen = []
    habit = db.query(Habit).filter(Habit.name == von).first()
    if habit is None:
        habit = db.query(Habit).filter(Habit.name == nach).first()
        if habit is None:
            raise SystemExit(f"Weder '{von}' noch '{nach}' gefunden, nichts geaendert.")
        zeilen.append(f"Name steht schon auf '{nach}'.")
    else:
        zeilen.append(f"'{von}' -> '{nach}'")
        habit.name = nach

    quelle = (db.query(HabitQuelle)
              .filter(HabitQuelle.dienst == DIENST, HabitQuelle.kennung == KENNUNG).first())
    if zuruecksetzen:
        if quelle is not None:
            zeilen.append(f"Quelle {DIENST} entfernt")
            db.delete(quelle)
    elif quelle is None:
        zeilen.append(f"Quelle {DIENST} angehaengt")
        db.add(HabitQuelle(habit_id=habit.id, dienst=DIENST, kennung=KENNUNG))
    elif quelle.habit_id != habit.id:
        # Eindeutig je (dienst, kennung): haengt sie an einem anderen Ziel, ist das
        # ein Widerspruch, den dieses Skript nicht still aufloest.
        raise SystemExit(f"Quelle {DIENST} haengt schon an Habit {quelle.habit_id}, nichts geaendert.")
    else:
        zeilen.append(f"Quelle {DIENST} haengt schon an.")

    if schreiben:
        db.commit()
    else:
        db.rollback()
    return zeilen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--schreiben", action="store_true")
    ap.add_argument("--zuruecksetzen", action="store_true")
    args = ap.parse_args()
    db = SessionLocal()
    try:
        for z in anwenden(db, args.schreiben, args.zuruecksetzen):
            print(z)
    finally:
        db.close()
    print("geschrieben" if args.schreiben else "Trockenlauf, nichts geschrieben (--schreiben)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
