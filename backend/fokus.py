"""Fokusphasen: gewaehlte Gewohnheiten und Serien ruhen in einem Zeitraum.

Owner-Wahl 2026-11-08 („Fokusphase (Pruefungsmodus)"). Ersetzt die Handarbeit
vor der IHK-Pruefung: sieben Gewohnheiten auf inaktiv, vier Serien per EXDATE
ausgesetzt, ein Termin „Gewohnheiten wieder einschalten".

Zwei Mechanismen, je nachdem, was ruht:

- **Gewohnheiten** fragt der Planer je Tag (`ruht`). Sie bleiben aktiv und
  laufen nach `bis` ohne Zutun weiter. Offene Sitzungen im Zeitraum werden beim
  Anlegen abgesagt, auch angeheftete Wiederholungen (die raeumt `schedule_week`
  sonst nicht ab, gemessen am 08.11.).
- **Serien** bekommen EXDATEs fuer jedes Vorkommen im Zeitraum. Die von der Phase
  gesetzten stehen in `gesetzte_exdates`; Loeschen nimmt genau diese zurueck.
  Ein EXDATE ist dieselbe Ausnahme, die die Oberflaeche beim „nur diesen Termin
  loeschen" setzt, also sehen iCal-Feed, Bootstrap und Planer dasselbe.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from backend.models import Event, Fokusphase, HabitSession


def _phasen(db: Session) -> list[Fokusphase]:
    cache = db.info.setdefault("_fokusphasen", None)
    if cache is None:
        cache = db.query(Fokusphase).all()
        db.info["_fokusphasen"] = cache
    return cache


def cache_leeren(db: Session) -> None:
    db.info.pop("_fokusphasen", None)


def ruht(db: Session, habit_id: str, tag: date) -> bool:
    for p in _phasen(db):
        if p.von <= tag <= p.bis and habit_id in json.loads(p.gewohnheiten or "[]"):
            return True
    return False


def fuell_gewohnheit(db: Session, tag: date) -> str | None:
    """Womit ein freier Tag in einer Fokusphase zuerst gefuellt wird, oder None."""
    for p in _phasen(db):
        if p.von <= tag <= p.bis and p.fuell_gewohnheit:
            return p.fuell_gewohnheit
    return None


def _vorkommen(serie: Event, von: date, bis: date) -> list[str]:
    from backend.recurrence import expand_event
    from backend.scheduler import BERLIN

    beginn = datetime.combine(von, time.min).replace(tzinfo=BERLIN)
    ende = datetime.combine(bis + timedelta(days=1), time.min).replace(tzinfo=BERLIN)
    tage = set()
    for i in expand_event(serie, beginn, ende):
        start = i["start"].replace(tzinfo=None) if i["start"].tzinfo else i["start"]
        if von <= start.date() <= bis:
            tage.add(start.date().isoformat())
    return sorted(tage)


def _wochen(von: date, bis: date) -> list[date]:
    from backend.scheduler import _week_start_from_date

    heute = date.today()
    start = _week_start_from_date(max(von, heute))
    wochen = []
    while start <= bis:
        wochen.append(start)
        start += timedelta(days=7)
    return wochen


def neu_planen(db: Session, von: date, bis: date) -> None:
    from backend.scheduler import reschedule_week

    cache_leeren(db)
    for woche in _wochen(von, bis + timedelta(days=1)):
        reschedule_week(db, woche)


def anlegen(db: Session, titel: str, von: date, bis: date,
            gewohnheiten: list[str], serien: list[str], festschreiben: bool = True,
            fuell_gewohnheit: str | None = None) -> Fokusphase:
    if bis < von:
        raise ValueError("bis liegt vor von")
    gesetzt: dict[str, list[str]] = {}
    for sid in serien:
        serie = db.get(Event, sid)
        if serie is None or not serie.recurrence_rule:
            raise LookupError(f"Serie {sid} nicht gefunden")
        alt = [x for x in (serie.recurrence_exdates or "").split(",") if x]
        neu = [t for t in _vorkommen(serie, von, bis) if t not in alt]
        if neu:
            serie.recurrence_exdates = ",".join(sorted(alt + neu))
            gesetzt[sid] = neu
    phase = Fokusphase(titel=titel, von=von, bis=bis,
                       gewohnheiten=json.dumps(sorted(set(gewohnheiten))),
                       serien=json.dumps(sorted(set(serien))),
                       gesetzte_exdates=json.dumps(gesetzt),
                       fuell_gewohnheit=fuell_gewohnheit or None)
    db.add(phase)
    _sitzungen_absagen(db, gewohnheiten, von, bis)
    if not festschreiben:
        # Lernplan-Vorschau: im Savepoint des Aufrufers, der danach zurueckrollt.
        db.flush()
        cache_leeren(db)
        return phase
    db.commit()
    neu_planen(db, von, bis)
    return phase


def _sitzungen_absagen(db: Session, gewohnheiten: list[str], von: date, bis: date) -> int:
    from backend.scheduler import BERLIN

    if not gewohnheiten:
        return 0
    jetzt = datetime.now(BERLIN)
    beginn = max(datetime.combine(von, time.min).replace(tzinfo=BERLIN), jetzt)
    ende = datetime.combine(bis + timedelta(days=1), time.min).replace(tzinfo=BERLIN)
    n = 0
    for s in (db.query(HabitSession)
              .filter(HabitSession.habit_id.in_(gewohnheiten), HabitSession.status == "pending",
                      HabitSession.start >= beginn, HabitSession.start < ende)
              .all()):
        s.status = "dismissed"
        n += 1
    return n


def loeschen(db: Session, phase: Fokusphase) -> None:
    for sid, tage in json.loads(phase.gesetzte_exdates or "{}").items():
        serie = db.get(Event, sid)
        if serie is None:
            continue
        rest = [x for x in (serie.recurrence_exdates or "").split(",") if x and x not in tage]
        serie.recurrence_exdates = ",".join(rest)
    von, bis = phase.von, phase.bis
    db.delete(phase)
    db.commit()
    neu_planen(db, von, bis)


def als_dict(p: Fokusphase) -> dict:
    return {
        "id": p.id,
        "titel": p.titel,
        "von": p.von.isoformat(),
        "bis": p.bis.isoformat(),
        "gewohnheiten": json.loads(p.gewohnheiten or "[]"),
        "serien": json.loads(p.serien or "[]"),
        "fuell_gewohnheit": p.fuell_gewohnheit,
        "aktiv": p.von <= date.today() <= p.bis,
    }
