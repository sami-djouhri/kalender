"""Urlaubskonto und Zeitkonto (Entscheide 2026-11-06).

**Urlaub.** Gezaehlt wird aus den Tagestyp-Ereignissen ``urlaub`` (halbe Tage
tragen „(1/2)" im Titel, siehe ``_tagestyp_schreiben``). Neu sind Anspruch und
Verfall, beide je Mandant in ``mandant_einstellungen`` unter ``urlaub``:
``{"anspruch": 30, "verfall": "03-31"}``. Bis hierher pflegte die App den
Anspruch nur auf dem Geraet, das Web kannte ihn nicht, und ein Vorjahresrest
liess sich so gar nicht rechnen.

Die Rechnung je Jahr, und warum sie so laeuft: Urlaubstage bis zum
Verfallstag zehren **zuerst** den Vorjahresrest auf, danach den Anspruch des
Jahres. So handhabt es jeder Arbeitgeber, und andersherum verfiele Rest, den
man laengst genommen hat. Was am Verfallstag vom Rest uebrig ist, verfaellt.
Der Rest eines Jahres (nicht negativ) ist der Uebertrag ins naechste. Weil das
Modell nur einen Anspruch kennt („nur aktuelles Modell"), gilt er fuer
alle Jahre der Kette; sie beginnt im ersten Jahr mit einem Urlaubstag.

Gezaehlt werden nur Arbeitstage: Wochenende und Feiertage fallen heraus, auch
wenn dort ein Urlaubs-Ereignis steht (ein einzeln gesetzter Samstag).

**Zeitkonto.** Ebenfalls in ``mandant_einstellungen``, Schluessel ``zeitkonto``:
``{"plan": {"0": {"soll": 480, "pause": 45}, ...}, "eintraege": {"2026-11-06":
{"art": "arbeit", "von": "07:00", "bis": "16:30"}}}``. Minuten durchweg.

- Soll gilt nur an Tagen mit Tagestyp ``arbeit``. Schule, Urlaub, Krank und
  Feiertag gelten als Soll erfuellt (Owner: Schultag zaehlt als Arbeitszeit).
- Ein Arbeitstag **ohne** Eintrag gilt als nach Soll gearbeitet. So muss nur
  eintragen, wer abweicht, und das Konto bleibt ohne Pflege bei null statt
  jeden Tag ins Minus zu laufen.
- Eintragsarten: ``arbeit`` (Beginn/Ende abzueglich Pause des Wochentags oder
  ``ist`` netto), ``ausgleich`` (Freizeitausgleich, zieht das Soll ab) und
  ``krank_frueher`` (frueher gegangen wegen Krankheit, Soll erfuellt).
- Arbeit an einem Tag ohne Soll (Samstag) zaehlt voll als Plus.

Bewusst kein neuer Tagestyp fuer Ausgleich: Home Assistant liest die
Tagestypen, und ein unbekannter Wert traefe die Weckkette.
"""

from __future__ import annotations

import json
import re
from datetime import date

from fastapi import HTTPException
from sqlalchemy.orm import Session

from backend.mandant_einstellungen import wert_lesen, wert_setzen

URLAUB = "urlaub"
ZEITKONTO = "zeitkonto"

PLAN_VORGABE: dict[str, dict[str, int]] = {
    "0": {"soll": 480, "pause": 45},
    "1": {"soll": 480, "pause": 45},
    "2": {"soll": 480, "pause": 45},
    "3": {"soll": 480, "pause": 45},
    "4": {"soll": 330, "pause": 15},
    "5": {"soll": 0, "pause": 0},
    "6": {"soll": 0, "pause": 0},
}
ARTEN = ("arbeit", "ausgleich", "krank_frueher")
_UHR = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_VERFALL = re.compile(r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
#: So weit zurueck sucht die Uebertragskette den ersten Urlaubstag.
KETTE_JAHRE = 10


def _json(db: Session, sub: str, key: str) -> dict:
    roh = wert_lesen(db, sub, key)
    try:
        wert = json.loads(roh) if roh else {}
    except ValueError:
        wert = {}
    return wert if isinstance(wert, dict) else {}


# ── Urlaub ────────────────────────────────────────────────────────────────

def urlaub_einstellung(db: Session, sub: str) -> dict:
    e = _json(db, sub, URLAUB)
    anspruch = e.get("anspruch")
    return {
        "anspruch": float(anspruch) if isinstance(anspruch, (int, float)) else None,
        "verfall": e.get("verfall") if _VERFALL.match(str(e.get("verfall") or "")) else "03-31",
    }


def urlaub_einstellung_setzen(db: Session, sub: str, eingabe: dict) -> dict:
    neu = urlaub_einstellung(db, sub)
    if "anspruch" in eingabe:
        a = eingabe["anspruch"]
        if a is not None and (not isinstance(a, (int, float)) or a < 0 or a > 100):
            raise HTTPException(400, "Anspruch muss zwischen 0 und 100 Tagen liegen")
        neu["anspruch"] = float(a) if a is not None else None
    if "verfall" in eingabe:
        v = str(eingabe["verfall"] or "")
        if not _VERFALL.match(v):
            raise HTTPException(400, "Verfall als MM-TT, z.B. 03-31")
        neu["verfall"] = v
    wert_setzen(db, sub, URLAUB, json.dumps(neu))
    return neu


def _verfallstag(jahr: int, verfall: str) -> date:
    monat, tag = (int(x) for x in verfall.split("-"))
    try:
        return date(jahr, monat, tag)
    except ValueError:  # 02-29 in einem Gemeinjahr
        return date(jahr, monat, 28)


def jahresrechnung(
    tage: dict[int, list[tuple[date, float]]],
    jahr: int,
    anspruch: float | None,
    verfall: str,
    heute: date,
) -> dict:
    """Die reine Rechnung, ohne Datenbank (testbar). ``tage`` je Jahr: (Tag, Anteil)."""
    def summe(liste, bedingung=lambda _d: True) -> float:
        return sum(a for d, a in liste if bedingung(d))

    dieses = sorted(tage.get(jahr, []))
    verbraucht = summe(dieses)
    genommen = summe(dieses, lambda d: d <= heute)
    erg: dict = {
        "anspruch": anspruch,
        "verbraucht": verbraucht,
        "genommen": genommen,
        "geplant": verbraucht - genommen,
        "uebertrag": None,
        "rest_nach_plan": None,
        "rest_genommen": None,
    }
    if anspruch is None:
        return erg

    # Kette ab dem ersten Jahr mit Urlaub: Uebertrag je Jahr.
    mit_urlaub = [j for j, l in tage.items() if l and jahr - KETTE_JAHRE <= j < jahr]
    uebertrag = 0.0
    for j in range(min(mit_urlaub) if mit_urlaub else jahr, jahr):
        liste = sorted(tage.get(j, []))
        vt = _verfallstag(j, verfall)
        aus_rest = min(uebertrag, summe(liste, lambda d: d <= vt))
        rest_j = anspruch - (summe(liste) - aus_rest)
        uebertrag = max(0.0, rest_j)

    vt = _verfallstag(jahr, verfall)
    genutzt = min(uebertrag, summe(dieses, lambda d: d <= vt))
    uebrig = uebertrag - genutzt
    vorbei = heute > vt
    rest_nach_plan = anspruch - (verbraucht - genutzt) + (0.0 if vorbei else uebrig)
    erg.update({
        "uebertrag": {
            "tage": uebertrag,
            "verfall": vt.isoformat(),
            "genutzt": genutzt,
            "offen": 0.0 if vorbei else uebrig,
            "verfallen": uebrig if vorbei else 0.0,
        },
        "rest_nach_plan": rest_nach_plan,
        "rest_genommen": rest_nach_plan + (verbraucht - genommen),
    })
    return erg


# ── Zeitkonto ─────────────────────────────────────────────────────────────

def _minuten(uhr: str) -> int:
    m = _UHR.match(uhr or "")
    if not m:
        raise HTTPException(400, f"Uhrzeit als HH:MM, nicht {uhr!r}")
    return int(m.group(1)) * 60 + int(m.group(2))


def zeitkonto_daten(db: Session, sub: str) -> dict:
    roh = _json(db, sub, ZEITKONTO)
    plan = {k: dict(v) for k, v in PLAN_VORGABE.items()}
    for k, v in (roh.get("plan") or {}).items():
        if k in plan and isinstance(v, dict):
            plan[k].update({f: int(v[f]) for f in ("soll", "pause") if isinstance(v.get(f), int)})
    eintraege = roh.get("eintraege") if isinstance(roh.get("eintraege"), dict) else {}
    return {"plan": plan, "eintraege": eintraege}


def _speichern(db: Session, sub: str, daten: dict) -> None:
    wert_setzen(db, sub, ZEITKONTO, json.dumps(daten, ensure_ascii=False))


def plan_setzen(db: Session, sub: str, eingabe: dict) -> dict:
    daten = zeitkonto_daten(db, sub)
    for t in eingabe.get("tage") or []:
        w = str(t.get("wochentag"))
        if w not in daten["plan"]:
            raise HTTPException(400, "Wochentag 0 (Montag) bis 6")
        for f in ("soll", "pause"):
            if f in t:
                if not isinstance(t[f], int) or not 0 <= t[f] <= 1440:
                    raise HTTPException(400, f"{f} in Minuten, 0 bis 1440")
                daten["plan"][w][f] = t[f]
    _speichern(db, sub, daten)
    return daten["plan"]


def eintrag_setzen(db: Session, sub: str, tag: date, eingabe: dict) -> dict:
    art = eingabe.get("art") or "arbeit"
    if art not in ARTEN:
        raise HTTPException(400, f"art muss eines von {', '.join(ARTEN)} sein")
    eintrag: dict = {"art": art}
    if art == "arbeit":
        if eingabe.get("von") and eingabe.get("bis"):
            if _minuten(eingabe["bis"]) <= _minuten(eingabe["von"]):
                raise HTTPException(400, "Ende liegt nicht nach dem Beginn")
            eintrag.update(von=eingabe["von"], bis=eingabe["bis"])
        elif isinstance(eingabe.get("ist"), int) and 0 <= eingabe["ist"] <= 1440:
            eintrag["ist"] = eingabe["ist"]
        else:
            raise HTTPException(400, "Arbeit braucht von/bis oder ist (Minuten netto)")
    notiz = (eingabe.get("notiz") or "").strip()[:200]
    if notiz:
        eintrag["notiz"] = notiz
    daten = zeitkonto_daten(db, sub)
    daten["eintraege"][tag.isoformat()] = eintrag
    _speichern(db, sub, daten)
    return eintrag


def eintrag_loeschen(db: Session, sub: str, tag: date) -> None:
    daten = zeitkonto_daten(db, sub)
    if daten["eintraege"].pop(tag.isoformat(), None) is None:
        raise HTTPException(404, "Kein Eintrag an diesem Tag")
    _speichern(db, sub, daten)


def tagesrechnung(eintrag: dict, typ: str, plan_tag: dict) -> dict:
    """Soll, Ist und Abweichung eines eingetragenen Tages (rein, testbar)."""
    art = eintrag.get("art", "arbeit")
    # Ein Ausgleich macht den Tag frei (backend/anwesenheit.py setzt ihn so), das
    # Soll des Wochentags gilt trotzdem: sonst zoege er nichts vom Konto ab.
    soll = plan_tag["soll"] if typ == "arbeit" or (typ == "frei" and art == "ausgleich") else 0
    if art == "ausgleich":
        ist = 0
    elif art == "krank_frueher":
        ist = soll
    elif "von" in eintrag and "bis" in eintrag:
        ist = max(0, _minuten(eintrag["bis"]) - _minuten(eintrag["von"]) - plan_tag["pause"])
    else:
        ist = int(eintrag.get("ist", soll))
    # Schule, Urlaub, Krank, Feiertag: Soll erfuellt. Wer dort trotzdem
    # arbeitet, bekommt die Zeit als Plus, ein Ausgleich zieht nichts ab.
    if typ in ("schule", "urlaub", "krank", "feiertag") and art != "arbeit":
        ist = soll
    return {"soll": soll, "ist": ist, "abweichung": ist - soll}


STUNDENPLAN = "stundenplan"
#: Ausfaelle aelter als das werden beim Schreiben verworfen, sonst waechst die Zeile.
AUSFALL_TAGE = 120


def stundenplan(db: Session, sub: str) -> dict:
    roh = _json(db, sub, STUNDENPLAN)
    stunden = {str(w): [] for w in range(7)}
    for w, liste in (roh.get("stunden") or {}).items():
        if w in stunden and isinstance(liste, list):
            stunden[w] = [s for s in liste if isinstance(s, dict) and _UHR.match(str(s.get("von"))) and _UHR.match(str(s.get("bis")))]
    ausfall = roh.get("ausfall") if isinstance(roh.get("ausfall"), dict) else {}
    return {"stunden": stunden, "ausfall": ausfall}


def stundenplan_setzen(db: Session, sub: str, eingabe: dict) -> dict:
    neu = stundenplan(db, sub)
    for w, liste in (eingabe.get("stunden") or {}).items():
        if str(w) not in neu["stunden"] or not isinstance(liste, list):
            raise HTTPException(400, "stunden je Wochentag 0 (Montag) bis 6")
        stunden = []
        for s in liste:
            fach = str(s.get("fach") or "").strip()[:60]
            if not fach or _minuten(s.get("bis", "")) <= _minuten(s.get("von", "")):
                raise HTTPException(400, f"Stunde unlesbar: {s}")
            stunden.append({"fach": fach, "von": s["von"], "bis": s["bis"]})
        neu["stunden"][str(w)] = sorted(stunden, key=lambda x: x["von"])
    wert_setzen(db, sub, STUNDENPLAN, json.dumps(neu, ensure_ascii=False))
    return neu


def ausfall_setzen(db: Session, sub: str, tag: date, von: str, ausgefallen: bool, heute: date) -> dict:
    plan = stundenplan(db, sub)
    if not any(s["von"] == von for s in plan["stunden"][str(tag.weekday())]):
        raise HTTPException(404, "An diesem Wochentag beginnt keine Stunde um diese Zeit")
    liste = set(plan["ausfall"].get(tag.isoformat(), []))
    (liste.add if ausgefallen else liste.discard)(von)
    plan["ausfall"] = {
        d: v for d, v in plan["ausfall"].items()
        if v and (heute - date.fromisoformat(d)).days <= AUSFALL_TAGE
    }
    if liste:
        plan["ausfall"][tag.isoformat()] = sorted(liste)
    else:
        plan["ausfall"].pop(tag.isoformat(), None)
    wert_setzen(db, sub, STUNDENPLAN, json.dumps(plan, ensure_ascii=False))
    return plan


def schulzeit_am(plan: dict, tag: date) -> tuple[str, str] | None:
    """Erste bis letzte nicht ausgefallene Stunde, oder None (kein Plan / alles faellt aus)."""
    aus = set(plan["ausfall"].get(tag.isoformat(), []))
    bleiben = [s for s in plan["stunden"][str(tag.weekday())] if s["von"] not in aus]
    if not bleiben:
        return None
    return min(s["von"] for s in bleiben), max(s["bis"] for s in bleiben)
