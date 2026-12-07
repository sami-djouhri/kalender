"""Anwesenheit aus Home Assistant: frueher zuhause, noch nicht da, was ist heute.

Home Assistant rechnet ``binary_sensor.anwesend`` (Bayes aus WireGuard-Handshake,
WLAN-IP und Netzteil des Handys) und meldet ihn hierher: bei jedem Wechsel und
als Lebenszeichen alle 30 Minuten (`POST /api/zeit/anwesenheit`, Melder-Token
der Quelle ``anwesenheit``). Der Kalender macht daraus drei Dinge:

1. **Frueher zuhause.** Weg, dann waehrend Arbeit oder Schule heim, und noch
   mindestens 45 Minuten bis zum eingetragenen Ende: eine Frage
   ``frueher_schluss`` (Feierabend / Krank / Nur kurz da).
2. **Gar nicht los.** Arbeits- oder Schultag, seit vor Beginn zuhause und eine
   Stunde nach Beginn immer noch: eine Frage ``was_ist_heute`` (Krank / Frei
   genommen bzw. faellt aus / Homeoffice / Handy vergessen).
3. **Noch nicht da.** Beginnt eine Sitzung einer Gewohnheit mit
   ``nur_zuhause``, waehrend das Handy weg ist, wird sie bei der Heimkehr neu
   gelegt: zuerst in den Rest des Tages (ab 15 Minuten nach der Ankunft), sonst
   auf den naechsten freien Platz der Woche. Hier wird nicht geraten: sie war
   nachweislich nicht machbar.

Grundsaetze (Owner 2026-12-05):

* **Ohne Antwort aendert sich nichts.** Der Sensor allein setzt nie einen
  Tagestyp und kuerzt nie einen Tag. Handy vergessen, kurz Sachen holen und
  Homeoffice sehen fuer ihn gleich aus; unterscheiden kann nur der Mensch.
* **Jede Antwort laeuft ueber die vorhandenen Setzwege**: Tagestyp ueber
  ``_tagestyp_schreiben`` (Home Assistant sieht danach das echte Ende), das
  Zeitkonto ueber ``eintrag_setzen``. Keine zweite Tagestyp-Logik.
* **Zurueckrudern braucht es nicht.** Nach „Feierabend" werden Sitzungen nur
  vorgezogen; wer danach doch wieder geht, verpasst sie nicht, Punkt 3 legt sie
  bei der Rueckkehr neu.
* **Ein Wackler ist keine Abwesenheit**: weg kuerzer als 15 Minuten zaehlt
  nicht, fuer „frueher heim" muss man mindestens 30 Minuten weg gewesen sein.
* **Ein stummer Sensor fragt nicht**: ohne Lebenszeichen in 45 Minuten gibt es
  keine Frage. Sonst fragte ein gestern Abend stehengebliebenes „zuhause" an
  jedem Arbeitstag „Was ist heute?".

Gespeichert in ``mandant_einstellungen`` unter ``anwesenheit``:
``{"wechsel": [{"z": true, "t": "2026-12-05T13:05"}], "gemeldet": "...",
"antworten": {"2026-12-05": {"tag": "homeoffice", "heim@...": "nur_kurz"}}}``.
Zeiten als Berliner Wanduhr ohne Zone (`backend/wanduhr.py`).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from backend.mandant_einstellungen import wert_lesen, wert_setzen

SCHLUESSEL = "anwesenheit"

#: Kuerzer weg zaehlt nicht (WireGuard-Handshake veraltet, WLAN kurz weg).
WACKLER = timedelta(minutes=15)
#: So lange weg, damit die Heimkehr als „frueher heim" gilt.
MIN_WEG_FUER_HEIMKEHR = timedelta(minutes=30)
#: So lange zuhause, bevor gefragt wird.
STABIL = timedelta(minutes=10)
#: So viel muss bis zum eingetragenen Ende noch frei werden.
MIN_FREI = timedelta(minutes=45)
#: „Gar nicht los" fragt erst eine Stunde nach Beginn.
NIE_WEG_NACH = timedelta(minutes=60)
#: Ohne Lebenszeichen so lange gilt der Sensor als stumm.
STUMM_NACH = timedelta(minutes=45)
#: Ab hier meldet der Waechter (`/metrics`, Regel KalenderMelderStill).
STUMM_NACH_ALARM_S = 3 * 3600
NOCH_MACHBAR = timedelta(minutes=10)
ANKOMMEN = timedelta(minutes=15)
VORZIEHEN_MAX = 2
#: Aufbewahrung der Wechsel.
BEHALTEN_TAGE = 14

#: Antworten je Frage und Tagestyp. Reihenfolge = Reihenfolge der Knoepfe.
ANTWORTEN = {
    "frueher_schluss": {
        "arbeit": [("feierabend", "Feierabend"), ("krank", "Krank"), ("nur_kurz", "Nur kurz da")],
        "schule": [("feierabend", "Schule aus"), ("krank", "Krank"), ("nur_kurz", "Nur kurz da")],
    },
    "was_ist_heute": {
        "arbeit": [("krank", "Krank"), ("frei", "Frei genommen"),
                   ("homeoffice", "Homeoffice"), ("handy_vergessen", "Handy vergessen")],
        "schule": [("krank", "Krank"), ("frei", "Fällt aus"),
                   ("handy_vergessen", "Handy vergessen")],
    },
}

#: Antworten, nach denen an diesem Tag nicht mehr gefragt wird.
TAG_ERLEDIGT = {"krank", "frei", "homeoffice", "handy_vergessen", "feierabend"}


# ── Zustand ───────────────────────────────────────────────────────────────


def _t(wert: str) -> datetime:
    return datetime.fromisoformat(wert)


def _s(wert: datetime) -> str:
    return wert.strftime("%Y-%m-%dT%H:%M")


def zustand_lesen(db: Session, sub: str) -> dict:
    roh = wert_lesen(db, sub, SCHLUESSEL)
    daten = json.loads(roh) if roh else {}
    return {
        "wechsel": list(daten.get("wechsel") or []),
        "gemeldet": daten.get("gemeldet"),
        "antworten": dict(daten.get("antworten") or {}),
    }


def _zustand_schreiben(db: Session, sub: str, daten: dict, jetzt: datetime) -> None:
    grenze = jetzt - timedelta(days=BEHALTEN_TAGE)
    daten["wechsel"] = [w for w in daten["wechsel"] if _t(w["t"]) >= grenze][-200:]
    daten["antworten"] = {k: v for k, v in daten["antworten"].items()
                          if date.fromisoformat(k) >= grenze.date()}
    wert_setzen(db, sub, SCHLUESSEL, json.dumps(daten, ensure_ascii=False))


def melden(db: Session, sub: str, zuhause: bool, jetzt: datetime) -> dict:
    """Eine Meldung aus Home Assistant. Gleicher Zustand wie zuletzt = Lebenszeichen.

    Liefert ``{"wechsel": bool, "heimkehr": (weg_seit, ankunft) | None}``. Die
    Heimkehr nennt den Beginn der Abwesenheit nur, wenn sie kein Wackler war.
    """
    daten = zustand_lesen(db, sub)
    daten["gemeldet"] = _s(jetzt)
    letzter = daten["wechsel"][-1] if daten["wechsel"] else None
    ergebnis = {"wechsel": False, "heimkehr": None}
    if letzter is None or bool(letzter["z"]) != zuhause:
        daten["wechsel"].append({"z": zuhause, "t": _s(jetzt)})
        ergebnis["wechsel"] = True
        if zuhause and letzter is not None and jetzt - _t(letzter["t"]) >= WACKLER:
            ergebnis["heimkehr"] = (_t(letzter["t"]), jetzt)
    _zustand_schreiben(db, sub, daten, jetzt)
    return ergebnis


# ── Fragen (rein, ohne Datenbank) ─────────────────────────────────────────


def _bereinigt(wechsel: list[dict]) -> list[tuple[bool, datetime]]:
    """Wechsel ohne Wackler: eine Abwesenheit unter 15 Minuten faellt heraus."""
    folge = [(bool(w["z"]), _t(w["t"])) for w in wechsel]
    aus: list[tuple[bool, datetime]] = []
    for i, (z, t) in enumerate(folge):
        if not z and i + 1 < len(folge) and folge[i + 1][1] - t < WACKLER:
            continue  # kurz weg: zaehlt nicht
        if aus and aus[-1][0] == z:
            continue  # nach dem Herausnehmen doppelt
        aus.append((z, t))
    return aus


def frage_bestimmen(
    daten: dict, typ: str | None, fenster: tuple[datetime, datetime] | None, jetzt: datetime,
) -> dict | None:
    """Die offene Frage oder None. ``typ``/``fenster``: heutiger Arbeits- oder Schultag."""
    if typ not in ("arbeit", "schule") or fenster is None:
        return None
    beginn, ende = fenster
    if not beginn < jetzt < ende:
        return None
    gemeldet = daten.get("gemeldet")
    if not gemeldet or jetzt - _t(gemeldet) > STUMM_NACH:
        return None
    heute = daten["antworten"].get(jetzt.date().isoformat(), {})
    if heute.get("tag") in TAG_ERLEDIGT:
        return None
    folge = _bereinigt(daten["wechsel"])
    if not folge or not folge[-1][0]:
        return None
    seit = folge[-1][1]
    if jetzt - seit < STABIL:
        return None

    if seit <= beginn:
        if jetzt - beginn < NIE_WEG_NACH:
            return None
        return _frage("was_ist_heute", typ, jetzt.date(), None, ende)

    vorher = folge[-2][1] if len(folge) >= 2 else None
    if vorher is None or seit - vorher < MIN_WEG_FUER_HEIMKEHR:
        return None
    if ende - seit < MIN_FREI or f"heim@{_s(seit)}" in heute:
        return None
    return _frage("frueher_schluss", typ, jetzt.date(), seit, ende)


def _frage(art: str, typ: str, tag: date, ankunft: datetime | None, ende: datetime) -> dict:
    if art == "frueher_schluss":
        text = (f"Du bist seit {ankunft:%H:%M} zuhause, "
                f"{'Arbeit' if typ == 'arbeit' else 'Schule'} steht bis {ende:%H:%M}. Früher Schluss?")
    else:
        text = (f"{'Arbeitstag' if typ == 'arbeit' else 'Schultag'}, "
                "aber du bist noch zuhause. Was ist heute?")
    return {
        "art": art,
        "tag": tag.isoformat(),
        "tagestyp": typ,
        "ankunft": _s(ankunft) if ankunft else None,
        "ende_geplant": _s(ende),
        "text": text,
        "antworten": [{"wert": w, "text": t} for w, t in ANTWORTEN[art][typ]],
    }


# ── Mit Datenbank ─────────────────────────────────────────────────────────


def heutiges_fenster(db: Session, tag: date) -> tuple[str | None, tuple[datetime, datetime] | None]:
    """Tagestyp (arbeit/schule) und Uhrzeiten des Tages; sonst (Typ, None)."""
    from backend.routers.daytype import _daytype_ereignisse, _get_daytype_display
    from backend.wanduhr import als_wanduhr

    typ = _get_daytype_display(db, tag)
    if typ not in ("arbeit", "schule"):
        return typ, None
    for dtyp, ereignis in _daytype_ereignisse(db, tag):
        if dtyp == typ and not ereignis.all_day:
            return typ, (als_wanduhr(ereignis.start), als_wanduhr(ereignis.end))
    return typ, None


def offene_frage(db: Session, sub: str, jetzt: datetime) -> dict | None:
    typ, fenster = heutiges_fenster(db, jetzt.date())
    return frage_bestimmen(zustand_lesen(db, sub), typ, fenster, jetzt)


def beantworten(
    db: Session, sub: str, art: str, antwort: str, jetzt: datetime,
    ankunft: str | None = None, ende: str | None = None,
) -> dict:
    """Fuehrt eine Antwort aus. ValueError bei unpassender Antwort, LookupError ohne Frage.

    ``ende`` (HH:MM) korrigiert bei „Feierabend" das Ende; ohne gilt die Ankunft,
    auf fuenf Minuten abgerundet. Der Weg nach Hause ist darin noch enthalten:
    wer es genau will, aendert den Zeitkonto-Eintrag.
    """
    from backend.routers.daytype import _tagestyp_schreiben
    from backend.scheduler import reschedule_week

    tag = jetzt.date()
    typ, fenster = heutiges_fenster(db, tag)
    erlaubt = {w for w, _ in ANTWORTEN.get(art, {}).get(typ or "", [])}
    if not erlaubt:
        raise LookupError("Heute gibt es dazu keine Frage")
    if antwort not in erlaubt:
        raise ValueError(f"antwort muss eines von {', '.join(sorted(erlaubt))} sein")

    daten = zustand_lesen(db, sub)
    heute = daten["antworten"].setdefault(tag.isoformat(), {})
    if art == "frueher_schluss":
        if not ankunft:
            raise ValueError("ankunft fehlt")
        heute[f"heim@{ankunft}"] = antwort
    if antwort != "nur_kurz":
        heute["tag"] = antwort
    _zustand_schreiben(db, sub, daten, jetzt)

    getan: list[str] = []
    vorgezogen: list[dict] = []
    if antwort == "krank":
        _tagestyp_schreiben(db, tag, "krank", False)
        db.commit()
        reschedule_week(db, tag)
        getan.append("Heute als krank eingetragen, Sitzungen gehen auf andere Tage")
    elif antwort == "frei":
        _tagestyp_schreiben(db, tag, "frei", False)
        db.commit()
        if typ == "arbeit":
            _zeitkonto(db, sub, tag, {"art": "ausgleich"})
            getan.append("Heute frei, im Zeitkonto als Ausgleich")
        else:
            getan.append("Heute frei")
        reschedule_week(db, tag)
    elif antwort == "feierabend":
        if fenster is None:
            raise LookupError("Heute gibt es kein Arbeits- oder Schulende")
        schluss = _schluss(ende, ankunft, tag, fenster[0])
        if schluss < fenster[1]:
            zeiten = (fenster[0].hour, fenster[0].minute, schluss.hour, schluss.minute)
            _tagestyp_schreiben(db, tag, typ, False, zeiten=zeiten)
            db.commit()
            if typ == "arbeit":
                _zeitkonto(db, sub, tag, {"art": "arbeit", "von": f"{fenster[0]:%H:%M}",
                                          "bis": f"{schluss:%H:%M}"})
            reschedule_week(db, tag)
            getan.append(f"{'Arbeit' if typ == 'arbeit' else 'Schule'} endet heute {schluss:%H:%M}")
            vorgezogen = vorziehen(db, jetzt)
            if vorgezogen:
                getan.append("Vorgezogen: " + ", ".join(f"{v['titel']} {v['start'][11:16]}"
                                                       for v in vorgezogen))
    return {"antwort": antwort, "getan": getan, "vorgezogen": vorgezogen}


def _schluss(ende: str | None, ankunft: str | None, tag: date, beginn: datetime) -> datetime:
    if ende:
        try:
            h, m = (int(x) for x in ende.split(":"))
            wert = datetime(tag.year, tag.month, tag.day, h, m)
        except ValueError:
            raise ValueError("ende als HH:MM") from None
    else:
        wert = _t(ankunft)
        wert = wert.replace(minute=wert.minute - wert.minute % 5)
    if wert <= beginn:
        raise ValueError("ende liegt vor dem Beginn")
    return wert


def _zeitkonto(db: Session, sub: str, tag: date, eintrag: dict) -> None:
    """Schreibt den Zeitkonto-Eintrag, ausser jemand hat schon selbst einen gesetzt."""
    from backend.urlaub_zeitkonto import eintrag_setzen, zeitkonto_daten

    if tag.isoformat() in zeitkonto_daten(db, sub)["eintraege"]:
        return
    eintrag_setzen(db, sub, tag, {**eintrag, "notiz": "aus Anwesenheit"})


def _platz_heute(db: Session, s, ab: datetime, vor: datetime | None = None) -> datetime | None:
    """Fruehester freie Beginn fuer Sitzung ``s`` am Tag von ``ab``, ab ``ab``.

    Mit ``vor`` nur ein Beginn davor (Vorziehen). Die eigene Belegung zaehlt beim
    Suchen nicht; das Fenster der Gewohnheit gilt nicht (es stand wegen der Arbeit
    am Abend), der Tagesrand samt Ausklang schon, wie beim Planer.
    """
    from backend import anstrengung, budget
    from backend.scheduler import _ensure_aware, _find_free_slots, _get_occupied_slots

    tag = ab.date()
    dauer = int((s.end - s.start).total_seconds() // 60)
    habit = s.habit
    # Dieselbe Lesart wie der Planer: nur Leichtes darf in die ruhige Zeit vor dem Bett.
    ausklang = not habit or not anstrengung.darf_in_ruhige_zeit(habit)
    _, fenster_ende = budget.fenster_hhmm(db, tag, ausklang=ausklang)
    status = s.status
    s.status = "dismissed"
    db.flush()
    try:
        belegt = _get_occupied_slots(db, tag, tag) + budget.arbeit_belegt(db, tag)
        art = budget.art_von_gewohnheit(habit) if habit else None
        luecken = _find_free_slots(tag, f"{ab:%H:%M}", fenster_ende, belegt, dauer,
                                   budget.pause_nach(dauer, art))
    finally:
        s.status = status
        db.flush()
    for beginn, _ in luecken:
        if vor is None or _ensure_aware(beginn) < _ensure_aware(vor):
            return beginn.replace(tzinfo=None) if beginn.tzinfo else beginn
    return None


def _verschieben(s, beginn: datetime) -> None:
    dauer = s.end - s.start
    s.start, s.end = beginn, beginn + dauer


def vorziehen(db: Session, jetzt: datetime) -> list[dict]:
    """Zieht die naechsten offenen Sitzungen von heute ins frei gewordene Fenster.

    Nur nach vorne und nur heute: eine Sitzung wandert, wenn ab jetzt (plus zehn
    Minuten) vor ihrem bisherigen Beginn eine passende Luecke liegt.
    """
    from backend.models import HabitSession

    tag = jetzt.date()
    tagesende = datetime(tag.year, tag.month, tag.day) + timedelta(days=1)
    frueheste = jetzt + timedelta(minutes=10)
    kandidaten = (
        db.query(HabitSession)
        .filter(HabitSession.status == "pending", HabitSession.start >= frueheste,
                HabitSession.start < tagesende)
        .order_by(HabitSession.start)
        .limit(VORZIEHEN_MAX)
        .all()
    )
    vorgezogen = []
    for s in kandidaten:
        alter_beginn = s.start
        neu = _platz_heute(db, s, frueheste, vor=alter_beginn)
        if neu is None:
            continue
        _verschieben(s, neu)
        db.commit()
        vorgezogen.append({"session_id": s.id, "titel": s.habit.name if s.habit else "",
                           "start": _s(s.start), "vorher": _s(alter_beginn)})
    db.commit()
    return vorgezogen


def heimkehr_verarbeiten(db: Session, sub: str, weg_seit: datetime, ankunft: datetime) -> list[dict]:
    """Legt Zuhause-Sitzungen neu, die waehrend der Abwesenheit haetten beginnen sollen."""
    from backend.models import Habit, HabitSession
    from backend.scheduler import reschedule_single_session

    heute = zustand_lesen(db, sub)["antworten"].get(ankunft.date().isoformat(), {})
    if heute.get("tag") == "handy_vergessen":
        return []
    betroffen = (
        db.query(HabitSession)
        .join(Habit, Habit.id == HabitSession.habit_id)
        .filter(Habit.nur_zuhause.is_(True),
                HabitSession.status.in_(["pending", "accepted"]),
                HabitSession.start >= weg_seit,
                HabitSession.start <= ankunft - NOCH_MACHBAR)
        .order_by(HabitSession.start)
        .all()
    )
    gelegt = []
    ab = ankunft + ANKOMMEN
    for s in betroffen:
        vorher = _s(s.start)
        neu_beginn = _platz_heute(db, s, ab) if s.start.date() == ankunft.date() else None
        if neu_beginn is not None:
            _verschieben(s, neu_beginn)
            db.commit()
            gelegt.append({"titel": s.habit.name, "vorher": vorher, "neu": _s(s.start)})
            continue
        s.status = "dismissed"
        db.commit()
        neu = reschedule_single_session(db, s)
        gelegt.append({"titel": s.habit.name, "vorher": vorher,
                       "neu": _s(neu.start) if neu else None})
    return gelegt
