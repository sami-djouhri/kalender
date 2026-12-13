"""Kurze Pausen von Hand gemeldet, zuerst die Rauchpause (2026-12-12).

Der Kalender wusste bisher nur, was geplant ist. Wer mitten in „Lesen" eine
rauchen geht, liest in der Zeit nicht; der Plan behauptete es trotzdem. Jetzt
meldet man die Pause (Kalender-Chat, Sprachsatz in Home Assistant), und der
Kalender legt einen Block an und raeumt um ihn herum auf.

Regeln (Owner-Wahl 12.12.):

* **Block:** mindestens fuenf Minuten, mindestens 2,5 vor und 2,5 nach der
  Meldung. Wer erst nach dem Anzuenden schreibt, hat die ersten Minuten schon
  hinter sich; daher die Haelfte davor.
* **Laeuft gerade eine Sitzung:** sie wird um die verlorene Zeit verlaengert, wenn
  dahinter Platz ist („Rest anhaengen"). Sonst bleibt sie, wie sie ist, und die
  Antwort sagt, wie viele Minuten fehlen (`gekuerzt`); der Chat bietet dann an,
  die naechste Gewohnheit zu schieben.
* **Beginnt eine Sitzung waehrend der Pause:** sie rueckt hinter die Pause, wenn
  dort Platz ist, sonst beginnt sie verkuerzt mit dem Ende der Pause.
* **Doppelt gemeldet** (Chat und Sprache, oder zweimal getippt): eine Meldung,
  die einen vorhandenen Pausenblock beruehrt, verlaengert ihn statt einen zweiten
  anzulegen.

Gespeichert wird die Pause als `ZeitIst` (Art `pause`, Quelle `pause`), also
dort, wo alles Gemessene liegt: die Ist-Spur zeigt sie, die Statistik zaehlt sie,
das Konto-Loeschen nimmt sie mit. Ein Termin wird nie verschoben; die Antwort
nennt ihn nur.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from backend.mandant_einstellungen import wert_lesen, wert_setzen
from backend.models import HabitSession, ZeitIst

QUELLE = "pause"
ART = "pause"
SCHLUESSEL = "pause"

HALBE = timedelta(minutes=2, seconds=30)
MIN_MINUTEN = 5
MAX_MINUTEN = 30
# Folgeaktion „naechste Gewohnheit schieben": was als naechstes zaehlt.
NAECHSTE_BIS = timedelta(minutes=60)
SCHIEBEN_ERLAUBT = (5, 10, 15, 30)
OFFEN = ("pending", "accepted")

TITEL = {"rauchen": "Rauchpause", "pause": "Pause"}


class PauseFehler(ValueError):
    pass


def _s(wert: datetime) -> str:
    return wert.strftime("%Y-%m-%dT%H:%M")


def _naiv(wert: datetime) -> datetime:
    return wert.replace(tzinfo=None) if wert.tzinfo else wert


def _zustand(db: Session, sub: str) -> dict:
    roh = wert_lesen(db, sub, SCHLUESSEL)
    return json.loads(roh) if roh else {}


def _zustand_setzen(db: Session, sub: str, daten: dict) -> None:
    wert_setzen(db, sub, SCHLUESSEL, json.dumps(daten, ensure_ascii=False))


def _titel(s: HabitSession) -> str:
    return s.habit.name if s.habit else "Gewohnheit"


# ── Platz pruefen ──


def _frei(db: Session, s: HabitSession, von: datetime, bis: datetime) -> bool:
    """Ist [von, bis) frei, wenn man ``s`` selbst nicht mitzaehlt?

    Dieselbe Belegung wie der Planer (Termine samt Wegpause, Sitzungen, Arbeit)
    und dieselbe Tagesgrenze samt Ausklang. ``s`` wird fuer die Abfrage kurz auf
    ``dismissed`` gestellt, wie in `anwesenheit._platz_heute`.
    """
    from backend import anstrengung, budget
    from backend.scheduler import _ensure_aware, _get_occupied_slots

    tag = von.date()
    if bis.date() != tag and bis != datetime(tag.year, tag.month, tag.day) + timedelta(days=1):
        return False
    habit = s.habit
    ausklang = not habit or not anstrengung.darf_in_ruhige_zeit(habit)
    _, fenster_ende = budget.fenster_hhmm(db, tag, ausklang=ausklang)
    h, m = (int(x) for x in fenster_ende.split(":"))
    grenze = datetime(tag.year, tag.month, tag.day) + timedelta(hours=h, minutes=m)
    if bis > grenze:
        return False
    status = s.status
    s.status = "dismissed"
    db.flush()
    try:
        belegt = _get_occupied_slots(db, tag, tag) + budget.arbeit_belegt(db, tag)
    finally:
        s.status = status
        db.flush()
    a, b = _ensure_aware(von), _ensure_aware(bis)
    return not any(_ensure_aware(x) < b and _ensure_aware(y) > a for x, y in belegt)


# ── Melden ──


def _vorhandene(db: Session, beginn: datetime, ende: datetime) -> ZeitIst | None:
    """Ein Pausenblock, der [beginn, ende] beruehrt (doppelte Meldung)."""
    return (
        db.query(ZeitIst)
        .filter(ZeitIst.quelle == QUELLE, ZeitIst.start <= ende, ZeitIst.end >= beginn)
        .order_by(ZeitIst.start)
        .first()
    )


def _blockgrenzen(jetzt: datetime, minuten: int) -> tuple[datetime, datetime]:
    minuten = max(MIN_MINUTEN, min(MAX_MINUTEN, int(minuten)))
    beginn = jetzt - HALBE
    return beginn, beginn + timedelta(minutes=minuten)


def _sitzungen_im_block(db: Session, beginn: datetime, ende: datetime) -> list[HabitSession]:
    return (
        db.query(HabitSession)
        .filter(HabitSession.status.in_(OFFEN), HabitSession.start < ende,
                HabitSession.end > beginn)
        .order_by(HabitSession.start)
        .all()
    )


def _rest_anhaengen(db: Session, s: HabitSession, beginn: datetime, ende: datetime) -> dict:
    """Eine laufende Sitzung: verlaengern, sonst Luecke fuer den Rest, sonst nur nennen."""
    s_start, s_ende = _naiv(s.start), _naiv(s.end)
    verloren = min(s_ende, ende) - max(s_start, beginn)
    minuten = max(1, round(verloren.total_seconds() / 60))
    eintrag = {"session_id": s.id, "titel": _titel(s), "verloren_min": minuten,
               "vorher": {"start": _s(s_start), "ende": _s(s_ende)}}
    neues_ende = s_ende + timedelta(minutes=minuten)
    if _frei(db, s, s_ende, neues_ende):
        s.end = neues_ende
        return {**eintrag, "aktion": "verlaengert", "neu": {"start": _s(s_start), "ende": _s(neues_ende)}}
    return {**eintrag, "aktion": "gekuerzt", "neu": None}


def _hinter_die_pause(db: Session, s: HabitSession, ende: datetime) -> dict:
    """Eine Sitzung, die in der Pause beginnt: dahinter, sonst verkuerzt ab Pausenende."""
    s_start, s_ende = _naiv(s.start), _naiv(s.end)
    eintrag = {"session_id": s.id, "titel": _titel(s),
               "vorher": {"start": _s(s_start), "ende": _s(s_ende)}}
    dauer = s_ende - s_start
    neu_start = ende.replace(second=0, microsecond=0)
    if neu_start < ende:
        neu_start += timedelta(minutes=1)
    if _frei(db, s, neu_start, neu_start + dauer):
        s.start, s.end = neu_start, neu_start + dauer
        return {**eintrag, "aktion": "verschoben",
                "neu": {"start": _s(s.start), "ende": _s(s.end)}}
    if s_ende - neu_start >= timedelta(minutes=10):
        s.start = neu_start
        return {**eintrag, "aktion": "verkuerzt",
                "neu": {"start": _s(s.start), "ende": _s(s_ende)}}
    return {**eintrag, "aktion": "unveraendert", "neu": None}


def _termine_jetzt(db: Session, beginn: datetime, ende: datetime) -> list[dict]:
    """Termine (keine Tagestypen, nicht ganztaegig), die in die Pause fallen. Nur nennen."""
    from backend.recurrence import expand_event
    from backend.scheduler import BERLIN, _DAYTYPE_CALENDAR_IDS, _ensure_aware
    from backend.models import Event
    from sqlalchemy import and_, or_

    a, b = beginn.replace(tzinfo=BERLIN), ende.replace(tzinfo=BERLIN)
    roh = (
        db.query(Event)
        .filter(Event.start < b, Event.all_day.is_(False),
                or_(Event.end > a, and_(Event.recurrence_rule.isnot(None), Event.recurrence_rule != "")),
                Event.calendar_id.notin_(_DAYTYPE_CALENDAR_IDS))
        .all()
    )
    treffer = []
    for e in roh:
        for inst in expand_event(e, a, b):
            if _ensure_aware(inst["start"]) < b and _ensure_aware(inst["end"]) > a:
                treffer.append({"titel": e.title, "start": _s(_naiv(_ensure_aware(inst["start"]).astimezone(BERLIN)))})
    return treffer


def naechste_sitzung(db: Session, ab: datetime) -> HabitSession | None:
    return (
        db.query(HabitSession)
        .filter(HabitSession.status.in_(OFFEN), HabitSession.start >= ab,
                HabitSession.start <= ab + NAECHSTE_BIS)
        .order_by(HabitSession.start)
        .first()
    )


def melden(db: Session, sub: str, jetzt: datetime, art: str = "rauchen",
           minuten: int = MIN_MINUTEN, quelle: str = "chat") -> dict:
    """Legt den Pausenblock an (oder verlaengert einen beruehrten) und raeumt auf."""
    from backend import handzeit

    if art not in TITEL:
        raise PauseFehler(f"Unbekannte Pause '{art}'")
    from backend import schlaf

    beginn, ende = _blockgrenzen(jetzt, minuten)
    zeile = _vorhandene(db, beginn, ende)
    doppelt = zeile is not None
    if zeile is None:
        zeile = ZeitIst(date=beginn.date(), start=beginn, end=ende, art=ART,
                        titel=TITEL[art], quelle=QUELLE, extern_id=f"pause:{_s(beginn)}",
                        taetigkeit=art, roh_typ=quelle, bestaetigt="manuell", genau=True,
                        owner_sub=sub)
        db.add(zeile)
    else:
        beginn = min(_naiv(zeile.start), beginn)
        ende = max(_naiv(zeile.end), ende)
        zeile.start, zeile.end = beginn, ende
    db.flush()

    # Wer schreibt, schlaeft nicht (Sensor haengt nach, oder er lag falsch).
    schlaf.wach_gemeldet(db, sub, jetzt)

    timer = handzeit.als_antwort(handzeit.laufender(db))
    betroffen = []
    for s in _sitzungen_im_block(db, beginn, ende):
        if _naiv(s.start) < beginn:
            betroffen.append(_rest_anhaengen(db, s, beginn, ende))
        else:
            betroffen.append(_hinter_die_pause(db, s, ende))
    db.flush()

    naechste = naechste_sitzung(db, ende)
    daten = _zustand(db, sub)
    daten["letzte"] = {"id": zeile.id, "art": art, "start": _s(beginn), "ende": _s(ende)}
    daten["timer"] = timer
    _zustand_setzen(db, sub, daten)
    db.commit()

    return {
        "pause": {"id": zeile.id, "art": art, "titel": zeile.titel, "start": _s(beginn),
                  "ende": _s(ende), "doppelt": doppelt},
        "betroffen": betroffen,
        "termine": _termine_jetzt(db, beginn, ende),
        "timer": timer,
        "naechste": ({"session_id": naechste.id, "titel": _titel(naechste),
                      "start": _s(_naiv(naechste.start))} if naechste else None),
        "aktionen": _aktionen(naechste, timer),
    }


def _aktionen(naechste: HabitSession | None, timer: dict | None) -> list[dict]:
    """Was der Chat als Knoepfe anbietet. Nichts davon passiert von allein."""
    aktionen = [{"aktion": "verlaengern", "minuten": 5, "text": "Pause 5 min länger"}]
    if naechste is not None:
        for m in (15, 30):
            aktionen.append({"aktion": "schieben", "session_id": naechste.id, "minuten": m,
                             "text": f"{_titel(naechste)} um {m} min schieben"})
    if timer is not None:
        aktionen.append({"aktion": "timer_anhalten",
                         "text": f"Timer „{timer.get('titel')}“ für die Pause anhalten"})
    return aktionen


# ── Folgeaktionen ──


def verlaengern(db: Session, sub: str, jetzt: datetime, minuten: int) -> dict:
    letzte = _zustand(db, sub).get("letzte")
    if not letzte:
        raise LookupError("Keine Pause gemeldet")
    zeile = db.get(ZeitIst, letzte["id"])
    if zeile is None:
        raise LookupError("Pause nicht mehr da")
    if _naiv(zeile.end) < jetzt - timedelta(minutes=30):
        raise PauseFehler("Die letzte Pause ist schon vorbei")
    minuten = max(1, min(MAX_MINUTEN, int(minuten)))
    neues_ende = _naiv(zeile.end) + timedelta(minutes=minuten)
    if neues_ende - _naiv(zeile.start) > timedelta(minutes=2 * MAX_MINUTEN):
        raise PauseFehler("So lang ist keine Pause mehr")
    altes_ende = _naiv(zeile.end)
    zeile.end = neues_ende
    betroffen = []
    for s in _sitzungen_im_block(db, altes_ende, neues_ende):
        if _naiv(s.start) < altes_ende:
            betroffen.append(_rest_anhaengen(db, s, altes_ende, neues_ende))
        else:
            betroffen.append(_hinter_die_pause(db, s, neues_ende))
    daten = _zustand(db, sub)
    daten["letzte"]["ende"] = _s(neues_ende)
    _zustand_setzen(db, sub, daten)
    db.commit()
    return {"pause": {"id": zeile.id, "start": _s(_naiv(zeile.start)), "ende": _s(neues_ende)},
            "betroffen": betroffen}


def schieben(db: Session, session_id: str, minuten: int) -> dict:
    if minuten not in SCHIEBEN_ERLAUBT:
        raise PauseFehler(f"minuten aus {SCHIEBEN_ERLAUBT}")
    s = db.get(HabitSession, session_id)
    if s is None or s.status not in OFFEN:
        raise LookupError("Sitzung nicht gefunden oder nicht mehr offen")
    a, b = _naiv(s.start), _naiv(s.end)
    d = timedelta(minutes=minuten)
    if not _frei(db, s, a + d, b + d):
        raise PauseFehler(f"Um {minuten} min geschoben stößt {_titel(s)} an etwas anderes")
    s.start, s.end = a + d, b + d
    db.commit()
    return {"session_id": s.id, "titel": _titel(s), "vorher": _s(a), "neu": _s(a + d)}


def timer_anhalten(db: Session, sub: str) -> dict:
    """Stoppt den laufenden Timer zum Beginn der letzten Pause."""
    from backend import handzeit

    letzte = _zustand(db, sub).get("letzte")
    if not letzte:
        raise LookupError("Keine Pause gemeldet")
    lauf = handzeit.laufender(db)
    if lauf is None:
        raise LookupError("Es läuft kein Timer")
    ende = max(datetime.fromisoformat(letzte["start"]), _naiv(lauf.start))
    return {"gestoppt": handzeit.stoppen(db, ende=ende)}


def stand(db: Session, sub: str, jetzt: datetime) -> dict | None:
    """Die laufende Pause oder ``None``."""
    zeile = (
        db.query(ZeitIst)
        .filter(ZeitIst.quelle == QUELLE, ZeitIst.start <= jetzt, ZeitIst.end > jetzt)
        .first()
    )
    if zeile is None:
        return None
    return {"id": zeile.id, "art": zeile.taetigkeit, "titel": zeile.titel,
            "start": _s(_naiv(zeile.start)), "ende": _s(_naiv(zeile.end))}
