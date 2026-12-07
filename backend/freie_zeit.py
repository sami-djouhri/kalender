"""Freie Zeit aus der Handymessung: wann regelmaessig Zeitvertreib am Telefon liegt.

Owner-Wahl 2026-12-05: Stunden, in denen man oft am Handy Videos schaut, durch
soziale Apps scrollt oder spielt, sind Zeit, die der Planer fuer offene
Gewohnheiten nehmen darf. Der Planer legt dort selbst (keine Rueckfrage).

Regeln, bewusst einfach und ohne LLM:

* Signal sind nur die Kategorien Video, Social und Spiele (`kategorie:video`,
  `kategorie:social`, `kategorie:spiel`) und Handyzeilen mit Art `spiel`.
  Homelab, Lernen, Karten, Arbeit und Apps mit Ziel zaehlen nicht.
* Je Tagesklasse (Werktag, Wochenende) getrennt, letzte [FENSTER_TAGE] Tage.
* Eine Stunde gilt als frei, wenn an mindestens [MIN_TAGE] Tagen jeweils
  mindestens [MIN_MINUTEN] solcher Nutzung darin lagen.
* Ruhige Zeit und Bettvorbereitung gehen immer vor; das Fenster des Planers
  endet ohnehin davor (`budget.tagesfenster`).

Gelesen werden nur Zeiten und Kategorien, nie App-Namen; ausgegeben werden nur
Stunden. Mandanten: die Abfrage laeuft ueber die Sitzung und erbt deren Filter.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session

from backend.models import ZeitIst

FENSTER_TAGE = 28
MIN_TAGE = 3
MIN_MINUTEN = 20
KENNUNGEN = ("kategorie:video", "kategorie:social", "kategorie:spiel")


def _wand(dt: datetime) -> datetime:
    from zoneinfo import ZoneInfo
    return dt.astimezone(ZoneInfo("Europe/Berlin")).replace(tzinfo=None) if dt.tzinfo else dt


def stunden_aus(spannen: list[tuple[datetime, datetime]]) -> dict[bool, set[int]]:
    """Freie Stunden je Klasse (True = Wochenende) aus (Beginn, Ende) in Wanduhr."""
    minuten: dict[tuple[bool, int, date], float] = defaultdict(float)
    for von, bis in spannen:
        von, bis = _wand(von), _wand(bis)
        t = von
        while t < bis:
            naechste = (t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
            ende = min(bis, naechste)
            minuten[(t.weekday() >= 5, t.hour, t.date())] += (ende - t).total_seconds() / 60
            t = ende
    tage: dict[tuple[bool, int], int] = defaultdict(int)
    for (klasse, stunde, _tag), m in minuten.items():
        if m >= MIN_MINUTEN:
            tage[(klasse, stunde)] += 1
    aus: dict[bool, set[int]] = {False: set(), True: set()}
    for (klasse, stunde), n in tage.items():
        if n >= MIN_TAGE:
            aus[klasse].add(stunde)
    return aus


def freie_stunden(db: Session, wochenende: bool, heute: date | None = None) -> set[int]:
    """Freie Stunden fuer diese Tagesklasse; je Lauf einmal gerechnet."""
    heute = heute or date.today()
    c = db.info.setdefault("_freie_zeit", {})
    if heute not in c:
        von = heute - timedelta(days=FENSTER_TAGE)
        zeilen = (
            db.query(ZeitIst.start, ZeitIst.end)
            .filter(ZeitIst.quelle == "handy", ZeitIst.date >= von, ZeitIst.date <= heute,
                    or_(ZeitIst.taetigkeit.in_(KENNUNGEN), ZeitIst.art == "spiel"))
            .all()
        )
        c[heute] = stunden_aus([(a, b) for a, b in zeilen])
    return c[heute][wochenende]
