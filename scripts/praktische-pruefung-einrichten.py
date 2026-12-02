"""Legt die praktische IHK-Pruefung Lagerlogistik als Lernziel mit „Termin folgt“ an.

Entscheid 2026-11-25 nach der bestandenen schriftlichen Pruefung: der Termin
der praktischen Pruefung ist noch unbekannt. Bis dahin 2 h Lagerlogistik pro Woche
(die Mittwochsserie „IHK Logistik lernen“ zaehlt mit), 10 h Vorbereitung gesamt,
und jede Woche ein Termin „Prüfungstermin erfragen“, bis das Datum eingetragen ist.

Der einzelne Termin „Termin praktische Prüfung erfragen“ (26.11. 15:00) wird durch
die Wochenserie zur selben Zeit ersetzt, sonst stuende er doppelt da.

Aufruf im Container (Trockenlauf ist die Vorgabe):
    docker exec -i kalender python - < scripts/praktische-pruefung-einrichten.py
    docker exec -i kalender python - --schreiben < scripts/praktische-pruefung-einrichten.py
"""
import argparse
import sys

sys.path.insert(0, "/app")

from backend import lernziele  # noqa: E402
from backend.database import SessionLocal  # noqa: E402
from backend.models import Event, Habit, Lernziel  # noqa: E402

TITEL = "Praktische Prüfung Fachkraft für Lagerlogistik"
GEWOHNHEIT = "Lagerlogistik"
SERIE = "IHK Logistik lernen"
EINZELTERMIN = "Termin praktische Prüfung erfragen"
BEDARF_STUNDEN = 10
WOCHEN_STUNDEN = 2


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--schreiben", action="store_true")
    args = p.parse_args()
    db = SessionLocal()
    try:
        habit = db.query(Habit).filter(Habit.name == GEWOHNHEIT).one()
        db.info["owner_sub"] = habit.owner_sub
        if db.query(Lernziel).filter(Lernziel.titel == TITEL).first():
            print(f"'{TITEL}' gibt es schon, nichts geaendert.")
            return 0
        serie = db.query(Event).filter(Event.title == SERIE, Event.recurrence_rule.isnot(None)).one()
        einzel = db.query(Event).filter(Event.title == EINZELTERMIN, Event.recurrence_rule.is_(None)).first()
        ab = einzel.start if einzel else None
        print(f"Lernziel '{TITEL}': Termin folgt, {BEDARF_STUNDEN} h Bedarf, {WOCHEN_STUNDEN} h/Woche,"
              f" Gewohnheit {habit.name}, Serie '{serie.title}' zaehlt mit")
        print(f"Erinnerung woechentlich ab {ab or 'morgen 15:00'}")
        if einzel:
            print(f"Einzeltermin '{einzel.title}' {einzel.start} wird durch die Serie ersetzt")
        print(f"Wochenwunsch {habit.name}: {habit.target_hours_per_week} h -> {WOCHEN_STUNDEN} h")
        if not args.schreiben:
            print("Trockenlauf, nichts geschrieben (--schreiben).")
            return 0
        habit.target_hours_per_week = WOCHEN_STUNDEN
        if einzel:
            db.delete(einzel)
        z = lernziele.anlegen(db, TITEL, None, BEDARF_STUNDEN, habit.id, [serie.id],
                              wochen_stunden=WOCHEN_STUNDEN, erinnerung_wochen=1, erinnerung_ab=ab)
        from datetime import date

        from backend.scheduler import _week_start_from_date, reschedule_week
        reschedule_week(db, _week_start_from_date(date.today()))
        print(f"angelegt: {z.id}, Erinnerung {z.erinnerung_id}")
        print(lernziele.plan(db)[-1])
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
