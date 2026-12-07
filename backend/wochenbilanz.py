"""Was von einem Wochenziel wirklich getan wurde, gemessen statt behauptet.

Der Kalender konnte bisher nur das Soll: ein Habit hat ein Wochenziel, der Planer
legt Sitzungen, und `routers/habits.py` macht aus einer Sitzung, deren Uhrzeit
vorbei ist, eine erledigte. Gemessen ueber den Bestand am 2026-10-25: **36**
`completed` seit Februar gegen **260** vergangene `pending` zurueck bis zum 17.07.
Die Zahl, die den Erfolg belegen sollte, wurde also erfunden.

Dieses Modul rechnet die Gegenzahl: Minuten, die ein Melder gemessen hat, einem
Ziel zugeordnet ueber `HabitQuelle`.

Rueckwirkend, und zwar ohne Zutun. Die Zuordnung wird bei der Abfrage aufgeloest
und nicht beim Schreiben, also repariert eine heute angelegte Quelle die
Vergangenheit mit. Wer sie beim Einliefern festschreiben wuerde, muesste fuer
dasselbe Ergebnis eine Nachlaufrechnung bauen.

`completed_hours` in `routers/habits.py` kommt weiter aus `HabitSession.status`;
seit 2026-11-07 ohne Autoerledigung, also nur aus Haken und Timer.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from backend.models import Habit, HabitQuelle, HabitSession, ZeitIst
from backend.zeitschnitt import zuschneiden

ZAEHLENDE_STAENDE = ("automatisch", "manuell")
WARTENDE_STAENDE = ("offen",)


def quellen_text(quelle: HabitQuelle) -> str:
    """Eine Quelle als ein Wort fuer die Anzeige: `dienst` oder `dienst/kennung`."""
    return f"{quelle.dienst}/{quelle.kennung}" if quelle.kennung else quelle.dienst


def _wochenfenster(week_start: date) -> tuple[date, date]:
    return week_start, week_start + timedelta(days=6)


def _messungen(db: Session, quellen: list[HabitQuelle], von: date, bis: date, staende) -> list[ZeitIst]:
    """Die Zeilen dieser Woche, die zu einer der Quellen gehoeren.

    Gefiltert wird auf Paare, nicht auf zwei Listen. `dienst IN (...) AND kennung
    IN (...)` waere falsch: bei den Quellen `lernen/mathe` und `schach/` zoege das
    auch `lernen/` und `schach/mathe` herein, also Messungen, die zu keinem Ziel
    gehoeren.
    """
    if not quellen:
        return []
    return _messungen_mit_umfeld(db, quellen, von, bis, staende)[0]


def _messungen_mit_umfeld(db: Session, quellen: list[HabitQuelle], von: date, bis: date,
                          staende) -> tuple[list[ZeitIst], list[ZeitIst]]:
    """Wie `_messungen`, dazu alle Zeilen derselben Dienste (jeder Stand).

    Das Umfeld braucht der Zuschnitt, um eine fremd belegte Luecke zu erkennen:
    zwei Minuten Duolingo, zehn Minuten eine andere App, zwei Minuten Duolingo sind
    vier Minuten Sprachen und nicht vierzehn (`zeitschnitt.zuschneiden`).
    """
    if not quellen:
        return [], []
    paare = {(q.dienst, q.kennung) for q in quellen}
    umfeld = (
        db.query(ZeitIst)
        .filter(
            ZeitIst.date >= von,
            ZeitIst.date <= bis,
            ZeitIst.quelle.in_({q.dienst for q in quellen}),
        )
        .all()
    )
    eigene = [z for z in umfeld
              if z.bestaetigt in staende and (z.quelle, z.taetigkeit or "") in paare]
    return eigene, umfeld


def gemessene_minuten(db: Session, habit: Habit, week_start: date) -> dict:
    """Gemessene Minuten dieses Ziels in dieser Woche, zugeschnitten.

    Gibt `minuten` (zaehlt aufs Ziel), `offene_minuten` (wartet auf Bestaetigung)
    und `quellen` (Klartext, leer heisst „nur Handarbeit") zurueck.
    """
    von, bis = _wochenfenster(week_start)
    quellen = db.query(HabitQuelle).filter(HabitQuelle.habit_id == habit.id).all()

    gezaehlt = zuschneiden(*_messungen_mit_umfeld(db, quellen, von, bis, ZAEHLENDE_STAENDE))
    wartend = zuschneiden(*_messungen_mit_umfeld(db, quellen, von, bis, WARTENDE_STAENDE))

    return {
        "minuten": int(vereinigt_minuten(i for s in gezaehlt for i in s.zaehlende())),
        "offene_minuten": int(vereinigt_minuten(i for s in wartend for i in s.zaehlende())),
        "quellen": sorted(quellen_text(q) for q in quellen),
    }


def _ohne_zone(t: datetime) -> datetime:
    return t.replace(tzinfo=None) if t.tzinfo else t


def vereinigt_minuten(intervalle) -> float:
    """Laenge der Vereinigung: was sich ueberdeckt, zaehlt einmal.

    Der Grund fuer diese Funktion: eine abgehakte Sitzung, waehrend der ein
    Melder lief, ist dieselbe Stunde und nicht zwei. Einfaches Addieren haette
    jedem, der beides tut, das doppelte Pensum gutgeschrieben.
    """
    teile = sorted((_ohne_zone(s), _ohne_zone(e)) for s, e in intervalle if e > s)
    summe = 0.0
    offen: list[datetime] | None = None
    for s, e in teile:
        if offen is not None and s <= offen[1]:
            offen[1] = max(offen[1], e)
            continue
        if offen is not None:
            summe += (offen[1] - offen[0]).total_seconds() / 60
        offen = [s, e]
    if offen is not None:
        summe += (offen[1] - offen[0]).total_seconds() / 60
    return summe


def gemessene_intervalle(db: Session, habit_id: str, von: date, bis: date) -> list[tuple[datetime, datetime]]:
    """Zugeschnittene, zaehlende Messungen dieses Ziels als (start, ende), Wanduhr."""
    quellen = db.query(HabitQuelle).filter(HabitQuelle.habit_id == habit_id).all()
    return [(_ohne_zone(a), _ohne_zone(b))
            for s in zuschneiden(*_messungen_mit_umfeld(db, quellen, von, bis, ZAEHLENDE_STAENDE))
            for a, b in s.zaehlende()]


def abgehakte_intervalle(db: Session, habit_id: str, von: datetime, bis: datetime) -> list[tuple[datetime, datetime]]:
    """Abgehakte Sitzungen (Haken oder Timer), Beginn in [von, bis)."""
    von, bis = _ohne_zone(von), _ohne_zone(bis)
    zeilen = db.query(HabitSession).filter(
        HabitSession.habit_id == habit_id, HabitSession.status == "completed").all()
    return [(_ohne_zone(s.start), _ohne_zone(s.end)) for s in zeilen
            if von <= _ohne_zone(s.start) < bis]


def getan_minuten(db: Session, habit_id: str, von: datetime, bis: datetime,
                  weitere=()) -> float:
    """Gemessen und abgehakt zusammen, Ueberdeckung einmal (Wanduhr, [von, bis)).

    `weitere` nimmt zusaetzliche Zeitraeume auf, die ebenfalls als getan gelten
    (vergangene Vorkommen verknuepfter Serien eines Lernziels).
    """
    von, bis = _ohne_zone(von), _ohne_zone(bis)
    gemessen = [(max(s, von), min(e, bis))
                for s, e in gemessene_intervalle(db, habit_id, von.date(), bis.date())]
    return vereinigt_minuten(gemessen + abgehakte_intervalle(db, habit_id, von, bis) + list(weitere))
