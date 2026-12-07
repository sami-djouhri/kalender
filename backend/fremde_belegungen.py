"""Belegungen aus anderen Diensten: heute die geplanten Aufgaben.

Entscheid 2026-11-13: der Aufgaben-Dienst meldet, der Kalender fragt nicht
nach. Er schickt bei jeder Aenderung die **ganze** Liste seiner kuenftigen
Aufgaben mit Uhrzeit, und dieser Abgleich ersetzt den Bestand der Quelle damit.

Ganze Liste statt Einzelmeldung: eine Meldung, die unterwegs verloren geht,
heilt die naechste, und es gibt keinen Zustand „angelegt, aber nie geloescht".

Geaenderte Wochen werden neu geplant, sonst bliebe eine schon gelegte
Lernsitzung auf der frisch eingeplanten Aufgabe liegen, bis irgendetwas anderes
die Woche neu plant. Vergangene Wochen bleiben unberuehrt.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from backend.models import FremdeBelegung
from backend.wanduhr import als_wanduhr

QUELLEN = ("aufgaben",)
HOECHSTENS = 500


class AbgleichFehler(ValueError):
    pass


def _montag(tag: date) -> date:
    return tag - timedelta(days=tag.weekday())


def abgleichen(
    db: Session, quelle: str, eintraege: list[dict], jetzt: datetime | None = None
) -> dict:
    """Ersetzt die Belegungen von `quelle` durch `eintraege` ({id, titel, start, ende}).

    Gibt die Zahlen zurueck und welche Wochen neu geplant wurden.
    """
    from backend import scheduler

    if quelle not in QUELLEN:
        raise AbgleichFehler(f"Unbekannte Quelle '{quelle}'")
    if len(eintraege) > HOECHSTENS:
        raise AbgleichFehler(f"Hoechstens {HOECHSTENS} Eintraege")
    jetzt = als_wanduhr(jetzt) if jetzt else datetime.now().replace(microsecond=0)

    soll: dict[str, tuple[str, datetime, datetime]] = {}
    for e in eintraege:
        start, ende = als_wanduhr(e["start"]), als_wanduhr(e["ende"])
        if ende <= start:
            raise AbgleichFehler(f"'{e['id']}': Ende liegt nicht nach dem Beginn")
        if ende <= jetzt:
            continue  # Vorbei: plant niemand mehr darum herum.
        soll[str(e["id"])] = ((e.get("titel") or "")[:300], start, ende)

    bestand = {
        b.extern_id: b
        for b in db.query(FremdeBelegung).filter(FremdeBelegung.quelle == quelle).all()
    }
    wochen: set[date] = set()
    neu = geaendert = entfernt = 0

    for kennung, zeile in bestand.items():
        if kennung not in soll:
            wochen.add(_montag(zeile.start.date()))
            db.delete(zeile)
            entfernt += 1
    for kennung, (titel, start, ende) in soll.items():
        zeile = bestand.get(kennung)
        if zeile is None:
            db.add(FremdeBelegung(quelle=quelle, extern_id=kennung, titel=titel, start=start, end=ende))
            wochen.add(_montag(start.date()))
            neu += 1
            continue
        alt_start = zeile.start.replace(tzinfo=None)
        alt_ende = zeile.end.replace(tzinfo=None)
        if (alt_start, alt_ende) != (start, ende):
            wochen.update({_montag(alt_start.date()), _montag(start.date())})
            zeile.start, zeile.end = start, ende
            geaendert += 1
        if zeile.titel != titel:
            zeile.titel = titel
    db.flush()

    diese_woche = _montag(jetzt.date())
    geplant = sorted(w for w in wochen if w >= diese_woche)
    for montag in geplant:
        scheduler.schedule_week(db, montag)
    db.commit()
    return {
        "neu": neu,
        "geaendert": geaendert,
        "entfernt": entfernt,
        "wochen_neu_geplant": [w.isoformat() for w in geplant],
    }


def im_zeitraum(db: Session, von: datetime, bis: datetime) -> list[tuple[datetime, datetime]]:
    """Belegte Intervalle aller Quellen, die `[von, bis)` beruehren (Wanduhr)."""
    von, bis = als_wanduhr(von), als_wanduhr(bis)
    zeilen = (
        db.query(FremdeBelegung)
        .filter(FremdeBelegung.start < bis, FremdeBelegung.end > von)
        .all()
    )
    return [(z.start, z.end) for z in zeilen]
