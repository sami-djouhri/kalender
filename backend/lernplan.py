"""Lernplan-Assistent: Pruefungstermine rein, Lernbloecke in der freien Zeit raus.

Owner-Wahl 2026-11-08 (Plus-Menue „Lernplan" in der App). Macht, was fuer die
IHK-Pruefung am 08.11. von Hand entstand: Lernbloecke bis zur Pruefung, an
Samstagen Probepruefungen, am Vorabend nur kurz wiederholen, Tasche packen,
optional eine Fokusphase fuer Gewohnheiten und Serien.

Gelegt wird in die FREIE Zeit des Tages (`budget.freie_intervalle`), nicht
auf feste Uhrzeiten. Die Handfassung lag mit festen 17-19-Uhr-Bloecken auf
woechentlichen Serien, und keiner hat es gesehen. Bloecke, die keinen Platz
finden, stehen in der Vorschau als `ohne_platz`, statt still zu fehlen.

Vorschau und Anlegen laufen durch DIESELBE Rechnung: die Vorschau in einem
Savepoint, der danach zurueckrollt (inklusive Fokusphase, deren EXDATEs die
freie Zeit veraendern).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from backend.models import Event, Lernplan
from backend.system_calendars import TERMINE_CAL_ID

VORABEND_MINUTEN = 60
TASCHE_MINUTEN = 15


@dataclass
class Pruefung:
    titel: str
    start: datetime
    ende: datetime
    ort: str | None = None


@dataclass
class Vorgaben:
    titel: str
    von: date
    pruefungen: list[Pruefung]
    werktag_minuten: int = 120
    wochenende_minuten: int = 240
    block_max_minuten: int = 120
    probepruefungen: bool = True
    probe_minuten: int = 180
    vorabend: bool = True
    tasche: bool = True
    fokus_gewohnheiten: list[str] = field(default_factory=list)
    fokus_serien: list[str] = field(default_factory=list)


def _tagesart(db: Session, tag: date) -> str:
    from backend.routers.daytype import _get_daytype_display

    return _get_daytype_display(db, tag)


def _legen(frei: list[tuple[datetime, datetime]], minuten: int, block_max: int,
           titel: str, art: str, tagesende: datetime | None = None) -> tuple[list[dict], int]:
    """Bloecke bis `minuten` in die Luecken legen, mit Pause dazwischen. Gibt Rest zurueck.

    Die Pause haengt an der Blocklaenge (`budget.pause_nach`). Endet eine Luecke vor
    einer Belegung (nicht am `tagesende`), passt die Pause des Blocks noch hinein.
    """
    from backend.budget import pause_nach

    bloecke = []
    rest = minuten
    luecken = list(frei)
    while rest >= 15 and luecken:
        s, e = luecken.pop(0)
        verfuegbar = int((e - s).total_seconds() // 60)
        if verfuegbar < 15:
            continue
        dauer = min(rest, block_max, verfuegbar)
        if tagesende is None or e < tagesende:
            while dauer >= 15 and dauer + pause_nach(dauer) > verfuegbar:
                dauer -= 5
            if dauer < 15:
                continue
        bloecke.append({"titel": titel, "art": art, "start": s, "ende": s + timedelta(minutes=dauer)})
        rest -= dauer
        weiter = s + timedelta(minutes=dauer + pause_nach(dauer))
        if weiter < e:
            luecken.insert(0, (weiter, e))
    return bloecke, rest


def rechnen(db: Session, v: Vorgaben) -> dict:
    from backend import budget, schlafplan

    pruef_tage = sorted({p.start.date() for p in v.pruefungen})
    if not pruef_tage:
        raise ValueError("mindestens eine Pruefung")
    letzter = pruef_tage[-1]
    eintraege: list[dict] = []
    ohne_platz: list[dict] = []
    for p in v.pruefungen:
        eintraege.append({"titel": p.titel, "art": "pruefung", "start": p.start, "ende": p.ende, "ort": p.ort})

    tag = max(v.von, date.today())
    while tag <= letzter:
        frei = budget.freie_intervalle(db, tag)
        tagesende = budget.tagesfenster(db, tag)[1]
        from backend.scheduler import BERLIN
        jetzt = datetime.now(BERLIN).replace(tzinfo=None, second=0, microsecond=0)
        frei = [(max(s, jetzt), e) for s, e in frei if e > jetzt]
        morgen = tag + timedelta(days=1)
        if tag in pruef_tage:
            # Nach der Pruefung des Tages, wenn morgen noch eine kommt: kurz wiederholen.
            ende_pruefung = max(p.ende for p in v.pruefungen if p.start.date() == tag)
            frei = [(max(s, ende_pruefung), e) for s, e in frei if e > ende_pruefung]
            minuten = VORABEND_MINUTEN if (v.vorabend and morgen in pruef_tage) else 0
            titel = "Lernen: kurz wiederholen"
        elif morgen in pruef_tage and v.vorabend:
            minuten, titel = VORABEND_MINUTEN, "Lernen: kurz wiederholen"
        else:
            art = _tagesart(db, tag)
            werktag = art in ("arbeit", "schule")
            minuten = v.werktag_minuten if werktag else v.wochenende_minuten
            titel = "Lernen"
            if v.probepruefungen and tag.weekday() == 5 and minuten >= v.probe_minuten:
                probe, _ = _legen(frei, v.probe_minuten, v.probe_minuten,
                                  f"Probeprüfung ({v.titel})", "probe", tagesende)
                if probe:
                    eintraege += probe
                    minuten -= v.probe_minuten
                    ende = probe[0]["ende"] + timedelta(minutes=budget.pause_nach(v.probe_minuten))
                    frei = [(max(s, ende), e) for s, e in frei if e > ende]
        if minuten:
            bloecke, rest = _legen(frei, minuten, v.block_max_minuten, titel, "lernen", tagesende)
            eintraege += bloecke
            if rest >= 15:
                ohne_platz.append({"datum": tag.isoformat(), "minuten": rest})
        if v.tasche and morgen in pruef_tage:
            vorbereiten = datetime.fromisoformat(schlafplan.tag(db, tag)["vorbereiten"])
            s = vorbereiten - timedelta(minutes=TASCHE_MINUTEN)
            eintraege.append({"titel": "Tasche packen", "art": "tasche", "start": s,
                              "ende": vorbereiten})
        tag = morgen

    eintraege.sort(key=lambda e: e["start"])
    lern_minuten = sum((e["ende"] - e["start"]).total_seconds() / 60
                       for e in eintraege if e["art"] in ("lernen", "probe"))
    return {"eintraege": eintraege, "ohne_platz": ohne_platz,
            "lern_stunden": round(lern_minuten / 60, 1)}


def _als_dict(e: dict) -> dict:
    return {**e, "start": e["start"].isoformat(timespec="minutes"),
            "ende": e["ende"].isoformat(timespec="minutes")}


def vorschau(db: Session, v: Vorgaben) -> dict:
    """Rechnen auf Probe: Fokusphase im Savepoint, danach alles zurueck."""
    from backend import budget, fokus, schlafplan

    punkt = db.begin_nested()
    try:
        letzter = max(p.start.date() for p in v.pruefungen)
        if v.fokus_gewohnheiten or v.fokus_serien:
            fokus.anlegen(db, v.titel, max(v.von, date.today()), letzter,
                          v.fokus_gewohnheiten, v.fokus_serien, festschreiben=False)
        budget.cache_leeren(db)
        schlafplan.cache_leeren(db)
        ergebnis = rechnen(db, v)
    finally:
        punkt.rollback()
        budget.cache_leeren(db)
        schlafplan.cache_leeren(db)
        fokus.cache_leeren(db)
    return {**ergebnis, "eintraege": [_als_dict(e) for e in ergebnis["eintraege"]]}


def anlegen(db: Session, v: Vorgaben) -> Lernplan:
    from backend import budget, fokus, orte, schlafplan
    from backend.scheduler import _week_start_from_date, reschedule_week

    letzter = max(p.start.date() for p in v.pruefungen)
    phase_id = None
    if v.fokus_gewohnheiten or v.fokus_serien:
        phase = fokus.anlegen(db, v.titel, max(v.von, date.today()), letzter,
                              v.fokus_gewohnheiten, v.fokus_serien)
        phase_id = phase.id
    budget.cache_leeren(db)
    schlafplan.cache_leeren(db)
    ergebnis = rechnen(db, v)
    ids = []
    for e in ergebnis["eintraege"]:
        lat = lon = None
        if e.get("ort"):
            try:
                treffer = (orte.freitext(e["ort"]) or [None])[0]
                if treffer:
                    lat, lon = treffer["lat"], treffer["lon"]
            except Exception:
                pass
        ev = Event(calendar_id=TERMINE_CAL_ID, title=e["titel"], start=e["start"], end=e["ende"],
                   all_day=False, location=e.get("ort"), lat=lat, lon=lon,
                   activity_type="lernen" if e["art"] in ("lernen", "probe") else None,
                   reminder_minutes=90 if e["art"] == "pruefung" else (15 if e["art"] in ("lernen", "probe") else 0),
                   description="Vom Lernplan-Assistenten angelegt.")
        db.add(ev)
        db.flush()
        ids.append(ev.id)
    plan = Lernplan(titel=v.titel, von=max(v.von, date.today()), bis=letzter,
                    termine=json.dumps(ids), fokusphase_id=phase_id)
    db.add(plan)
    db.commit()
    for woche in {_week_start_from_date(max(v.von, date.today()) + timedelta(days=i))
                  for i in range((letzter - max(v.von, date.today())).days + 1)}:
        reschedule_week(db, woche)
    return plan


def loeschen(db: Session, plan: Lernplan) -> int:
    from backend import fokus
    from backend.models import Fokusphase

    n = 0
    for eid in json.loads(plan.termine or "[]"):
        ev = db.get(Event, eid)
        if ev is not None:
            db.delete(ev)
            n += 1
    phase = db.get(Fokusphase, plan.fokusphase_id) if plan.fokusphase_id else None
    db.delete(plan)
    db.commit()
    if phase is not None:
        fokus.loeschen(db, phase)
    return n
