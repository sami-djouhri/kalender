"""Konflikt loesen per Tipp: wer weicht, wohin, oder diesmal aussetzen.

Owner-Wahl 2026-11-08: es weicht der FLEXIBLE Eintrag (Aktivitaet mit
`activity_type`, Gewohnheits-Sitzung) dem festen Termin; bei zwei flexiblen der
kuerzere. Zwei feste Termine loest der Kalender nicht selbst, er bietet nur an.

Verschieben eines Serien-Vorkommens = EXDATE an der Serie + Einzeltermin zur
neuen Zeit. So bleibt die Serie fuer alle anderen Wochen unveraendert, genau wie
„nur diesen Termin aendern" in der Oberflaeche.

Seit 2026-11-14 liefert `vorschlag` neben `optionen` (freie Plaetze fuer den
Weichenden, Vertrag der App) die Liste `wege`: konkrete Handgriffe mit
ausdruecklichem Ziel, gerechnet aus dem Paar selbst und nicht aus freien
Plaetzen: den zweiten hinter den ersten schieben, den ersten vorziehen, einen
flexiblen kuerzen, ein Vorkommen aussetzen, einen Einzeltermin loeschen. Zwei
feste Termine bekommen ebenfalls Wege, nur keinen Weichenden; die Wahl bleibt
beim Menschen. `loesen` kennt dafuer zusaetzlich `kuerzen` und `loeschen`.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from backend.models import Event, HabitSession, Papierkorb, ZeitRueckfrage
from backend import papierkorb_mechanik as korb
from backend.system_calendars import DAYTYPE_CALENDARS, GENERATED_CALENDAR_IDS, WEGE_CALENDAR_ID

_GESPERRT = GENERATED_CALENDAR_IDS | set(DAYTYPE_CALENDARS.values())


def _basis(id_: str) -> str:
    return id_.split("::")[0]


def _ist_vorkommen(db: Session, id_: str) -> bool:
    """Ein Serien-Vorkommen, nicht nur eine Kennung mit Datum.

    `/api/events` gibt auch Einzelterminen die Form `basis::datum`
    (`recurrence._instance_dict`). Wer allein am `::` entscheidet, behandelt jeden
    Einzeltermin als Vorkommen: Aussetzen traegt ein EXDATE ein, das bei einem
    Einzeltermin nichts bewirkt, und Verschieben legte zusaetzlich eine Kopie an
    (Termin stand danach zweimal da). Gefunden 2026-12-05.
    """
    if "::" not in id_:
        return False
    basis = db.get(Event, _basis(id_))
    return bool(basis is not None and basis.recurrence_rule)


def flexibel(db: Session, eintrag: dict) -> bool:
    if eintrag["art"] == "sitzung":
        return True
    if eintrag["art"] == "weg":
        return False
    ev = db.get(Event, _basis(eintrag["id"]))
    return bool(ev and ev.activity_type and ev.calendar_id != WEGE_CALENDAR_ID)


def _dauer(e: dict) -> float:
    return (datetime.fromisoformat(e["ende"]) - datetime.fromisoformat(e["start"])).total_seconds()


def weichender(db: Session, a: dict, b: dict) -> dict | None:
    fa, fb = flexibel(db, a), flexibel(db, b)
    if fa and not fb:
        return a
    if fb and not fa:
        return b
    if fa and fb:
        return a if _dauer(a) < _dauer(b) else b
    return None


def freie_plaetze(db: Session, tag: date, minuten: int, ausser: dict | None = None,
                  anzahl: int = 2, tage: int = 3) -> list[dict]:
    """Freie Plaetze ab `tag` (hoechstens `tage` Tage), in der freien Zeit des Tages."""
    from backend import budget
    from backend.scheduler import BERLIN, _find_free_slots, _get_occupied_slots

    jetzt = datetime.now(BERLIN)
    plaetze = []
    for i in range(tage):
        d = tag + timedelta(days=i)
        if d < jetzt.date():
            continue
        belegt = _get_occupied_slots(db, d, d) + budget.arbeit_belegt(db, d)
        if d == jetzt.date():
            belegt.append((datetime(d.year, d.month, d.day, tzinfo=BERLIN), jetzt))
        if ausser:
            s = datetime.fromisoformat(ausser["start"]).replace(tzinfo=BERLIN)
            e = datetime.fromisoformat(ausser["ende"]).replace(tzinfo=BERLIN)
            # Belegungen tragen ihre Pause danach (budget.mit_pause), das Ende liegt spaeter.
            belegt = [x for x in belegt if not (x[0] == s and e <= x[1] <= e + timedelta(
                minutes=budget.PAUSE_MAX + budget.PAUSE_SPORT_ZUSCHLAG))]
        von, bis = budget.fenster_hhmm(db, d)
        for s, e in _find_free_slots(d, von, bis, belegt, minuten):
            start = s.replace(tzinfo=None)
            plaetze.append({"start": start.isoformat(timespec="minutes"),
                            "ende": (start + timedelta(minutes=minuten)).isoformat(timespec="minutes")})
            if len(plaetze) >= anzahl:
                return plaetze
    return plaetze


MIN_REST = timedelta(minutes=15)   # kuerzer wird kein Termin gemacht
FRUEHESTER_START = 6               # Vorziehen vor 06:00 wird nicht angeboten


def _zeiten(e: dict) -> tuple[datetime, datetime]:
    return datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["ende"])


def _ziel(e: dict) -> dict:
    return {"art": e["art"], "id": e["id"], "titel": e["titel"]}


def _hhmm(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="minutes")


VERPASST_UNTER = 0.5


def wohl_verpasst(db: Session, sitzungs_id: str) -> dict | None:
    """Die Schaetzung, wenn die Sitzung vorbei, noch offen und wohl nicht gemacht ist.

    Sonst `None`: laufende oder kuenftige Sitzungen, schon abgehakte, und solche
    ohne Handy-Daten (Handy aus ergibt 0.5 und damit keine Aussage).
    """
    from backend import handzeit, rueckfragen

    s = db.get(HabitSession, sitzungs_id)
    if s is None or s.status not in ("pending", "accepted"):
        return None
    if s.end.replace(tzinfo=None) > handzeit.jetzt().replace(tzinfo=None):
        return None
    schaetzung = rueckfragen.schaetzung_fuer(db, s)
    if schaetzung is None or schaetzung["wahrscheinlichkeit"] >= VERPASST_UNTER:
        return None
    return schaetzung


def wege(db: Session, a: dict, b: dict) -> list[dict]:
    """Konkrete Handgriffe fuer ein ueberlappendes Paar, Ziel ausdruecklich benannt.

    `erster` beginnt frueher (bei gleichem Beginn der laengere). Jeder Weg traegt
    `aktion`, `ziel` und die neuen Grenzen, der Text ist fertig fuer einen Knopf.
    Reihenfolge: zuerst die Wege, die den Weichenden treffen (er soll weichen),
    dann die anderen.
    """
    erster, zweiter = sorted((a, b), key=lambda e: (_zeiten(e)[0], -_dauer(e)))
    es, ee = _zeiten(erster)
    zs, ze = _zeiten(zweiter)
    if zs >= ee:
        return []
    liste: list[dict] = []

    # Zweiten hinter den ersten schieben.
    liste.append({"aktion": "verschieben", "ziel": _ziel(zweiter),
                  "start": _iso(ee), "ende": _iso(ee + (ze - zs)),
                  "text": f"„{zweiter['titel']}“ auf {_hhmm(ee)} schieben"})
    # Ersten vorziehen, damit er endet, wenn der zweite beginnt.
    neu_start = zs - (ee - es)
    if neu_start.date() == es.date() and neu_start.hour >= FRUEHESTER_START:
        liste.append({"aktion": "verschieben", "ziel": _ziel(erster),
                      "start": _iso(neu_start), "ende": _iso(zs),
                      "text": f"„{erster['titel']}“ auf {_hhmm(neu_start)} vorziehen"})
    if flexibel(db, erster) and zs - es >= MIN_REST:
        liste.append({"aktion": "kuerzen", "ziel": _ziel(erster),
                      "start": _iso(es), "ende": _iso(zs),
                      "text": f"„{erster['titel']}“ bis {_hhmm(zs)} kürzen"})
    # Zweiten vorn kuerzen: beginnt erst, wenn der erste fertig ist.
    if flexibel(db, zweiter) and ze - ee >= MIN_REST:
        liste.append({"aktion": "kuerzen", "ziel": _ziel(zweiter),
                      "start": _iso(ee), "ende": _iso(ze),
                      "text": f"„{zweiter['titel']}“ erst ab {_hhmm(ee)}"})
    for e in (erster, zweiter):
        if e["art"] == "sitzung" or _ist_vorkommen(db, e["id"]):
            liste.append({"aktion": "aussetzen", "ziel": _ziel(e),
                          "text": f"„{e['titel']}“ diesmal aussetzen"})
        elif e["art"] == "termin":
            liste.append({"aktion": "loeschen", "ziel": _ziel(e),
                          "text": f"„{e['titel']}“ löschen"})

    w = weichender(db, a, b)
    if w is not None:
        liste.sort(key=lambda x: 0 if x["ziel"]["id"] == w["id"] else 1)

    for e, anderer in ((erster, zweiter), (zweiter, erster)):
        if e["art"] != "sitzung":
            continue
        schaetzung = wohl_verpasst(db, e["id"])
        if schaetzung is None:
            continue
        liste.insert(0, {"aktion": "verpasst", "ziel": _ziel(e),
                         "wahrscheinlichkeit": schaetzung["wahrscheinlichkeit"],
                         "grund": schaetzung["grund"],
                         "text": f"„{e['titel']}“ als verpasst werten, „{anderer['titel']}“ übernimmt die Zeit"})
    return liste


def vorschlag(db: Session, a: dict, b: dict) -> dict:
    w = weichender(db, a, b)
    if w is None:
        return {"weicht": None, "optionen": [], "wege": wege(db, a, b),
                "hinweis": "Zwei feste Termine: bitte selbst entscheiden."}
    minuten = int(_dauer(w) // 60)
    tag = datetime.fromisoformat(w["start"]).date()
    optionen = [{"aktion": "verschieben", **p} for p in freie_plaetze(db, tag, minuten, ausser=w)]
    if w["art"] == "sitzung" or _ist_vorkommen(db, w["id"]):
        optionen.append({"aktion": "aussetzen"})
    return {"weicht": w, "optionen": optionen, "wege": wege(db, a, b)}


AKTIONEN = ("verschieben", "aussetzen", "kuerzen", "loeschen", "verpasst")


def _neue_grenzen(aktion: str, alt_start: datetime, alt_ende: datetime,
                  start: datetime | None, ende: datetime | None) -> tuple[datetime, datetime]:
    """verschieben: Start Pflicht, Dauer bleibt (oder `ende`). kuerzen: Ende Pflicht."""
    if aktion == "verschieben":
        if start is None:
            raise ValueError("verschieben braucht start")
        neu_ende = ende if ende is not None else start + (alt_ende - alt_start)
        neu_start = start
    else:
        if ende is None:
            raise ValueError("kuerzen braucht ende")
        neu_start, neu_ende = (start if start is not None else alt_start), ende
    if neu_ende <= neu_start:
        raise ValueError("Ende muss nach dem Start liegen")
    return neu_start, neu_ende


def loesen(db: Session, art: str, id_: str, aktion: str,
           start: datetime | None = None, ende: datetime | None = None) -> dict:
    from backend.scheduler import BERLIN, _week_start_from_date, reschedule_week
    from backend.wege import weg_entfernen

    if aktion not in AKTIONEN:
        raise ValueError("aktion muss verschieben, aussetzen, kuerzen, loeschen oder verpasst sein")
    if aktion == "verpasst" and art != "sitzung":
        raise ValueError("verpasst gilt nur fuer Sitzungen")
    betroffen: set[date] = set()

    if art == "sitzung":
        s = db.get(HabitSession, id_)
        if s is None:
            raise LookupError("Sitzung nicht gefunden")
        betroffen.add(s.start.date())
        if aktion == "verpasst":
            schaetzung = wohl_verpasst(db, s.id)
            s.status = "missed"
            if db.query(ZeitRueckfrage).filter(ZeitRueckfrage.session_id == s.id).first() is None:
                db.add(ZeitRueckfrage(session_id=s.id, habit_id=s.habit_id, antwort="nein", minuten=None,
                                      wahrscheinlichkeit=schaetzung["wahrscheinlichkeit"] if schaetzung else 0.0))
        elif aktion in ("aussetzen", "loeschen"):
            s.status = "dismissed"
        else:
            neu_start, neu_ende = _neue_grenzen(aktion, s.start.replace(tzinfo=None),
                                               s.end.replace(tzinfo=None), start, ende)
            s.start = neu_start.replace(tzinfo=BERLIN)
            s.end = neu_ende.replace(tzinfo=BERLIN)
            s.pinned = True  # sonst raeumt der naechste Planlauf sie wieder weg
            betroffen.add(neu_start.date())
    else:
        basis = db.get(Event, _basis(id_))
        if basis is None:
            raise LookupError("Termin nicht gefunden")
        if basis.calendar_id in _GESPERRT:
            raise PermissionError("Feiertage, Tagestypen und erzeugte Eintraege werden hier nicht geaendert")
        if _ist_vorkommen(db, id_):
            datum = id_.split("::")[1][:10]
            alt = [x for x in (basis.recurrence_exdates or "").split(",") if x]
            basis.recurrence_exdates = ",".join(sorted(set(alt + [datum])))
            betroffen.add(date.fromisoformat(datum))
            if aktion in ("verschieben", "kuerzen"):
                tag = date.fromisoformat(datum)
                alt_start = datetime.combine(tag, basis.start.time())
                alt_ende = alt_start + (basis.end - basis.start)
                neu_start, neu_ende = _neue_grenzen(aktion, alt_start, alt_ende, start, ende)
                db.add(Event(calendar_id=basis.calendar_id, title=basis.title,
                             description=basis.description, location=basis.location,
                             start=neu_start, end=neu_ende, all_day=basis.all_day,
                             projekt=basis.projekt,
                             reminder_minutes=basis.reminder_minutes,
                             activity_type=basis.activity_type,
                             lat=basis.lat, lon=basis.lon, travel_mode=basis.travel_mode))
                betroffen.add(neu_start.date())
        else:
            if aktion == "aussetzen":
                raise ValueError("Ein Einzeltermin wird verschoben oder geloescht, nicht ausgesetzt")
            betroffen.add(basis.start.date())
            if aktion == "loeschen":
                # In den Papierkorb wie DELETE /api/events (30 Tage zurueckholbar).
                if basis.owner_sub:
                    korb.ablegen(db, Papierkorb, owner_sub=basis.owner_sub, art="termin", alte_id=basis.id,
                                 titel=basis.title, daten={"zeile": korb.zeile_als_dict(basis)})
                weg_entfernen(db, basis.id)
                db.delete(basis)
            else:
                neu_start, neu_ende = _neue_grenzen(aktion, basis.start, basis.end, start, ende)
                basis.start = neu_start
                basis.end = neu_ende
                betroffen.add(neu_start.date())
    db.commit()
    for woche in {_week_start_from_date(d) for d in betroffen}:
        reschedule_week(db, woche)
    return {"ok": True, "aktion": aktion}
