"""Schlaf aus Home Assistant (2026-12-12).

Home Assistant rechnet `binary_sensor.schlaeft` (Bayes aus Schlafzimmer-Bewegung,
Licht, Handy gesperrt und unbedient, Laden, Uhrzeit, Schlafplan) und schickt ihn
mit jeder Anwesenheitsmeldung mit (`POST /api/zeit/anwesenheit`, Feld
`schlaeft`). Kein eigener Token: HA ist ein Melder, und der Token der Quelle
`anwesenheit` gehoert ihm schon.

* **Gespeichert wird beim Aufwachen**: eine `ZeitIst`-Zeile (Art `schlaf`, Quelle
  `schlaf`) von Einschlafen bis Aufwachen, ab 20 Minuten. Kuerzeres ist ein
  Nickerchen-Wackler des Sensors. Die Ist-Spur und die Statistik zeigen sie ohne
  eigenen Code, weil `schlaf` als Art seit jeher vorgesehen ist.
* **Wer im Kalender schreibt, schlaeft nicht**: eine Pausenmeldung beendet den
  Schlaf sofort (`wach_gemeldet`), auch wenn der Sensor noch nachhaengt.
* **Stumm heisst unbekannt**: ohne Meldung seit 45 Minuten gilt weder wach noch
  schlafend, wie bei der Anwesenheit. Niemand soll auf einen alten Wert hin eine
  Erinnerung verschluckt bekommen.
* Wirkung: Sitzungs-Erinnerungen per ntfy bleiben aus, solange er schlaeft.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from backend.mandant_einstellungen import wert_lesen, wert_setzen
from backend.models import ZeitIst

SCHLUESSEL = "schlaf"
QUELLE = "schlaf"
MIN_SCHLAF = timedelta(minutes=20)
STUMM_NACH = timedelta(minutes=45)


def _s(wert: datetime) -> str:
    return wert.strftime("%Y-%m-%dT%H:%M")


def _t(wert: str) -> datetime:
    return datetime.fromisoformat(wert)


def zustand_lesen(db: Session, sub: str) -> dict:
    roh = wert_lesen(db, sub, SCHLUESSEL)
    daten = json.loads(roh) if roh else {}
    return {"schlaeft": daten.get("schlaeft"), "seit": daten.get("seit"),
            "gemeldet": daten.get("gemeldet")}


def _schreiben(db: Session, sub: str, daten: dict) -> None:
    wert_setzen(db, sub, SCHLUESSEL, json.dumps(daten, ensure_ascii=False))


def _nacht_ablegen(db: Session, sub: str, beginn: datetime, ende: datetime) -> ZeitIst | None:
    if ende - beginn < MIN_SCHLAF:
        return None
    extern = f"schlaf:{_s(beginn)}"
    zeile = (db.query(ZeitIst)
             .filter(ZeitIst.quelle == QUELLE, ZeitIst.extern_id == extern).first())
    if zeile is None:
        zeile = ZeitIst(date=beginn.date(), start=beginn, end=ende, art="schlaf",
                        titel="Schlaf", quelle=QUELLE, extern_id=extern,
                        taetigkeit="schlaf", bestaetigt="automatisch", genau=False,
                        owner_sub=sub)
        db.add(zeile)
    else:
        zeile.end = ende
    return zeile


def melden(db: Session, sub: str, schlaeft: bool, jetzt: datetime) -> dict:
    """Zustand von ``binary_sensor.schlaeft``. Gibt zurueck, ob er gewechselt hat."""
    alt = zustand_lesen(db, sub)
    wechsel = alt["schlaeft"] is None or bool(alt["schlaeft"]) != schlaeft
    # Nach einer stummen Strecke ist ein alter Schlafbeginn nichts mehr wert.
    stumm = alt["gemeldet"] is None or jetzt - _t(alt["gemeldet"]) > STUMM_NACH
    nacht = None
    if wechsel and alt["schlaeft"] and not schlaeft and alt["seit"] and not stumm:
        nacht = _nacht_ablegen(db, sub, _t(alt["seit"]), jetzt)
    seit = _s(jetzt) if (wechsel or stumm) else alt["seit"]
    _schreiben(db, sub, {"schlaeft": schlaeft, "seit": seit, "gemeldet": _s(jetzt)})
    db.commit()
    return {"wechsel": wechsel, "nacht_min": (
        int((nacht.end - nacht.start).total_seconds() // 60) if nacht else None)}


def wach_gemeldet(db: Session, sub: str, jetzt: datetime) -> None:
    """Ein Mensch hat etwas getan: wer schlaeft, ist jetzt wach."""
    if schlaeft_jetzt(db, sub, jetzt):
        melden(db, sub, False, jetzt)


def schlaeft_jetzt(db: Session, sub: str, jetzt: datetime) -> bool | None:
    """``True``/``False`` oder ``None``, wenn der Sensor stumm ist."""
    z = zustand_lesen(db, sub)
    if z["schlaeft"] is None or not z["gemeldet"]:
        return None
    if jetzt - _t(z["gemeldet"]) > STUMM_NACH:
        return None
    return bool(z["schlaeft"])


def stand(db: Session, sub: str, jetzt: datetime) -> dict:
    z = zustand_lesen(db, sub)
    return {"schlaeft": schlaeft_jetzt(db, sub, jetzt), "seit": z["seit"], "gemeldet": z["gemeldet"]}
