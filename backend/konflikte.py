"""Ueberschneidungen im Kalender: Termine, Serien-Vorkommen, Sitzungen, Wege.

Owner 2026-11-08.
Die woechentliche Serie lag auf dem neuen Lernblock, und keine Pruefung hat es
gemeldet: eine Abfrage, die nur Einzeltermine vergleicht, sieht Serien nicht,
weil deren Basiszeile Wochen vor dem Fenster beginnt. Deshalb laeuft hier alles
durch `recurrence.expand_events`, dieselbe Expansion wie Bootstrap und
`/api/events`.

Was NICHT als Konflikt zaehlt:

- Tagestyp-Ereignisse (Arbeit, Schule, Urlaub ...): sie sind die Struktur des
  Tages, ein Termin waehrend der Arbeitszeit ist der Normalfall;
- Ganztaegiges (Geburtstage, Feiertage);
- ein Weg und der Termin, zu dem er gehoert (Hin- und Heimweg beruehren ihn
  per Definition).

Diese Datei LIEST nur, sie entscheidet nichts und verschiebt nichts.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from backend.system_calendars import (
    DAYTYPE_CALENDARS,
    FEIERTAG_CALENDAR_ID,
    GEBURTSTAGE_CALENDAR_ID,
    WEGE_CALENDAR_ID,
)

_KEINE_BELEGUNG = set(DAYTYPE_CALENDARS.values()) | {FEIERTAG_CALENDAR_ID, GEBURTSTAGE_CALENDAR_ID}


@dataclass(frozen=True)
class Belegung:
    art: str          # "termin" | "sitzung" | "weg"
    id: str           # Instanz-ID (Serie: basis::datum), Sitzungs-ID
    basis: str        # Basis-ID des Termins, fuer die Weg-Zuordnung
    titel: str
    start: datetime
    ende: datetime
    weg_fuer: str | None = None

    def als_dict(self) -> dict:
        return {
            "art": self.art,
            "id": self.id,
            "titel": self.titel,
            "start": self.start.isoformat(timespec="minutes"),
            "ende": self.ende.isoformat(timespec="minutes"),
        }


def _wanduhr(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


def aus_instanz(i: dict) -> Belegung | None:
    if i.get("all_day") or i.get("calendar_id") in _KEINE_BELEGUNG:
        return None
    start, ende = i["start"], i["end"]
    if isinstance(start, str):
        start, ende = datetime.fromisoformat(start), datetime.fromisoformat(ende)
    ist_weg = i.get("calendar_id") == WEGE_CALENDAR_ID
    basis = str(i.get("series_id") or str(i.get("id", "")).split("::")[0])
    return Belegung(
        art="weg" if ist_weg else "termin",
        id=str(i.get("id")) if i.get("recurrence_rule") else basis,
        basis=basis,
        titel=i.get("title") or "",
        start=_wanduhr(start),
        ende=_wanduhr(ende),
        weg_fuer=i.get("travel_for_event_id") if ist_weg else None,
    )


def aus_sitzung(s) -> Belegung | None:
    if s.status not in ("pending", "accepted"):
        return None
    name = s.habit.name if getattr(s, "habit", None) else "Sitzung"
    return Belegung("sitzung", s.id, s.id, name, _wanduhr(s.start), _wanduhr(s.end))


def _gehoeren_zusammen(a: Belegung, b: Belegung) -> bool:
    return (a.weg_fuer is not None and a.weg_fuer == b.basis) or \
           (b.weg_fuer is not None and b.weg_fuer == a.basis)


def finden(belegungen: list[Belegung]) -> list[dict]:
    """Alle ueberlappenden Paare, nach Beginn sortiert. Beruehren ist kein Konflikt."""
    liste = sorted(belegungen, key=lambda b: (b.start, b.ende))
    paare = []
    for i, a in enumerate(liste):
        for b in liste[i + 1:]:
            if b.start >= a.ende:
                break
            if _gehoeren_zusammen(a, b):
                continue
            paare.append({
                "datum": a.start.date().isoformat(),
                "a": a.als_dict(),
                "b": b.als_dict(),
            })
    return paare


def bereich(db: Session, von: date, bis: date,
            instanzen: list[dict] | None = None, sitzungen: list | None = None) -> list[dict]:
    """Konflikte von `von` bis einschliesslich `bis`.

    Bootstrap reicht seine schon expandierten Instanzen und Sitzungen herein,
    damit keine zweite Abfrage entsteht.
    """
    from backend.models import Event, HabitSession
    from backend.recurrence import expand_events
    from backend.scheduler import BERLIN

    beginn = datetime.combine(von, time.min)
    ende = datetime.combine(bis + timedelta(days=1), time.min)
    if instanzen is None:
        einzelne = (db.query(Event)
                    .filter(Event.recurrence_rule.is_(None), Event.end > beginn, Event.start < ende)
                    .all())
        serien = db.query(Event).filter(Event.recurrence_rule.isnot(None), Event.start < ende).all()
        instanzen = expand_events(einzelne + serien,
                                  beginn.replace(tzinfo=BERLIN), ende.replace(tzinfo=BERLIN))
    if sitzungen is None:
        sitzungen = (db.query(HabitSession)
                     .filter(HabitSession.start < ende.replace(tzinfo=BERLIN),
                             HabitSession.end > beginn.replace(tzinfo=BERLIN),
                             HabitSession.status.in_(["pending", "accepted"]))
                     .all())
    belegungen = [b for b in (aus_instanz(i) for i in instanzen) if b]
    belegungen += [b for b in (aus_sitzung(s) for s in sitzungen) if b]
    # Nur, was im Fenster beginnt oder hineinreicht; Serien-Expansion liefert
    # Einzeltermine ungeprueft (siehe recurrence.expand_event).
    belegungen = [b for b in belegungen if b.ende > beginn and b.start < ende]
    return finden(belegungen)
