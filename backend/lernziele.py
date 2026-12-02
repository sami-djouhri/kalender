"""Lernziele: Pruefung mit Termin und Stundenbedarf, daraus das Wochenpensum.

Owner 2026-11-08: mehrere CompTIA-Zertifikate nacheinander (A+ Core 1/2,
Network+, Security+), Termin jetzt eintragen, der Kalender plant die Zeit bis
dahin. Ziele derselben Gewohnheit laufen NACHEINANDER: das aktuelle ist das
frueheste offene, und seine gelernte Zeit zaehlt ab dem Termin des Vorgaengers.

    rest      = Bedarf - vorher Gelerntes - seither Gelerntes
    lernwochen = offene Tage bis zur Pruefung / 7 (Tage einer Fokusphase zaehlen nicht)
    pensum    = rest / lernwochen - was verknuepfte Serien diese Woche ohnehin abdecken

Termin folgt (2026-11-25): eine Pruefung, deren Datum noch nicht feststeht
(praktische IHK-Pruefung nach der schriftlichen). Bis dahin gilt ein festes
Pensum `wochen_stunden` (hoechstens der Rest), und eine Wochenserie
„Prüfungstermin erfragen“ erinnert, bis das Datum eingetragen ist. Ab dann
rechnet das Ziel wie jedes andere. Ziele ohne Termin stehen hinter allen
datierten derselben Gewohnheit.

Gelernt zaehlt: abgehakte Sitzungen der Gewohnheit und vergangene Vorkommen der
verknuepften Serien (CompTIA-Abend, TryHackMe). Eine Probepruefungs-Rueckmeldung
aus der Lernplattform ist vorgesehen (Owner-Wahl), aber noch nicht angebunden.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from backend.models import Event, HabitSession, Lernziel
from backend.system_calendars import TERMINE_CAL_ID


def _cache(db: Session) -> dict:
    return db.info.setdefault("_lernziele", {})


def cache_leeren(db: Session) -> None:
    db.info.pop("_lernziele", None)


def _reihenfolge(z: Lernziel) -> tuple:
    return (z.pruefung is None, z.pruefung or date.max, z.created_at or datetime.min)


def _alle(db: Session) -> list[Lernziel]:
    c = _cache(db)
    if "alle" not in c:
        c["alle"] = sorted(db.query(Lernziel).all(), key=_reihenfolge)
    return c["alle"]


def offen(db: Session, habit_id: str | None = None) -> list[Lernziel]:
    heute = date.today()
    return [z for z in _alle(db)
            if not z.erledigt and (z.pruefung is None or z.pruefung >= heute) and (habit_id is None or z.habit_id == habit_id)]


def aktuelles(db: Session, habit_id: str) -> Lernziel | None:
    liste = offen(db, habit_id)
    return liste[0] if liste else None


def _beginn(db: Session, ziel: Lernziel) -> date:
    """Ab wann Gelerntes diesem Ziel gehoert: Tag nach der Vorgaenger-Pruefung.

    Ein Ziel ohne Termin steht hinter allen datierten derselben Gewohnheit."""
    vorher = [z.pruefung for z in _alle(db)
              if z.habit_id == ziel.habit_id and z.id != ziel.id and z.pruefung is not None
              and (ziel.pruefung is None or z.pruefung < ziel.pruefung)]
    if vorher:
        return max(vorher) + timedelta(days=1)
    return (ziel.created_at.date() if ziel.created_at else date.today())


def _serien_intervalle(db: Session, ziel: Lernziel, von: datetime, bis: datetime) -> list[tuple[datetime, datetime]]:
    from backend.recurrence import expand_event
    from backend.scheduler import BERLIN

    teile = []
    for sid in json.loads(ziel.serien or "[]"):
        serie = db.get(Event, sid)
        if serie is None:
            continue
        for i in expand_event(serie, von.replace(tzinfo=BERLIN), bis.replace(tzinfo=BERLIN)):
            s = i["start"].replace(tzinfo=None) if i["start"].tzinfo else i["start"]
            e = i["end"].replace(tzinfo=None) if i["end"].tzinfo else i["end"]
            if von <= s < bis:
                teile.append((s, e))
    return teile


def _serien_minuten(db: Session, ziel: Lernziel, von: datetime, bis: datetime) -> float:
    return sum((e - s).total_seconds() / 60 for s, e in _serien_intervalle(db, ziel, von, bis))


def gelernt_minuten(db: Session, ziel: Lernziel, jetzt: datetime | None = None) -> float:
    """Vorher Gelerntes plus abgehakte Sitzungen, gemessene Zeit und vergangene
    Serien-Vorkommen seit dem Beginn des Ziels.

    Seit 2026-11-15 zaehlt gemessene Zeit mit (Melder ueber `HabitQuelle`), und
    die drei Arten werden VEREINIGT statt addiert: wer waehrend des CompTIA-Abends
    in der Lernplattform uebt, hat eine Stunde gelernt und nicht zwei.
    """
    from backend import wochenbilanz
    from backend.scheduler import BERLIN

    jetzt = jetzt or datetime.now(BERLIN).replace(tzinfo=None)
    beginn = datetime.combine(_beginn(db, ziel), time.min)
    minuten = (ziel.stunden_vorher or 0) * 60
    serien = _serien_intervalle(db, ziel, beginn, jetzt)
    if ziel.habit_id:
        return minuten + wochenbilanz.getan_minuten(
            db, ziel.habit_id, beginn, max(jetzt, beginn), weitere=serien)
    return minuten + wochenbilanz.vereinigt_minuten(serien)


def _offene_tage(db: Session, ziel: Lernziel, ab: date) -> int:
    from backend import fokus

    tage = 0
    d = ab
    while d < ziel.pruefung:
        if not ziel.habit_id or not fokus.ruht(db, ziel.habit_id, d):
            tage += 1
        d += timedelta(days=1)
    return tage


def rechnung(db: Session, ziel: Lernziel, ab: date | None = None, bedarf_stunden: float | None = None) -> dict:
    """Rest, Lernwochen und Pensum eines Ziels (ohne die Serien der Woche abzuziehen)."""
    ab = max(ab or date.today(), _beginn(db, ziel))
    bedarf = (bedarf_stunden if bedarf_stunden is not None else ziel.stunden_bedarf) * 60
    gelernt = gelernt_minuten(db, ziel)
    rest = max(0.0, bedarf - gelernt)
    if ziel.pruefung is None:
        return {"rest_minuten": rest, "gelernt_minuten": gelernt, "lerntage": None,
                "pensum_minuten": min(rest, (ziel.wochen_stunden or 0) * 60)}
    tage = _offene_tage(db, ziel, ab)
    wochen = max(tage / 7, 1 / 7)
    return {"rest_minuten": rest, "gelernt_minuten": gelernt, "lerntage": tage,
            "pensum_minuten": rest / wochen}


def wochenbedarf_minuten(db: Session, habit_id: str, woche_start: date) -> float:
    """Was die Gewohnheit diese Woche zusaetzlich zu den verknuepften Serien braucht."""
    ziel = aktuelles(db, habit_id)
    if ziel is None:
        return 0.0
    pensum = rechnung(db, ziel, ab=max(date.today(), woche_start))["pensum_minuten"]
    von = datetime.combine(max(date.today(), woche_start), time.min)
    bis = datetime.combine(woche_start + timedelta(days=7), time.min)
    serien = _serien_minuten(db, ziel, von, bis)
    # Nur der Teil der Woche, der noch offen ist und nicht in einer Fokusphase liegt.
    from backend import fokus
    offen = sum(1 for i in range(7) if (woche_start + timedelta(days=i)) >= date.today()
                and not fokus.ruht(db, habit_id, woche_start + timedelta(days=i)))
    return max(0.0, pensum * offen / 7 - serien)


ERGEBNISSE = ("bestanden", "nicht_bestanden")
ERINNERUNG_MINUTEN = 15


def _zeile(db: Session, z: Lernziel, bedarf_stunden: float | None,
           kapazitaet_minuten_woche: float | None) -> dict:
    r = rechnung(db, z, bedarf_stunden=bedarf_stunden)
    machbar = kapazitaet_minuten_woche is None or r["pensum_minuten"] <= kapazitaet_minuten_woche + 1
    fruehestens = None
    if not machbar and kapazitaet_minuten_woche and z.pruefung is not None:
        wochen = r["rest_minuten"] / kapazitaet_minuten_woche
        fruehestens = (date.today() + timedelta(days=int(wochen * 7) + 1)).isoformat()
    return {
        "id": z.id, "titel": z.titel,
        "pruefung": z.pruefung.isoformat() if z.pruefung else None,
        "termin_offen": z.pruefung is None,
        "wochen_stunden": z.wochen_stunden,
        "stunden_bedarf": bedarf_stunden if bedarf_stunden is not None else z.stunden_bedarf,
        "stunden_vorher": z.stunden_vorher or 0,
        "gelernt_stunden": round(r["gelernt_minuten"] / 60, 1),
        "rest_stunden": round(r["rest_minuten"] / 60, 1),
        "pensum_stunden_woche": round(r["pensum_minuten"] / 60, 1),
        "lerntage": r["lerntage"], "machbar": machbar, "fruehestens": fruehestens,
        "habit_id": z.habit_id, "serien": json.loads(z.serien or "[]"),
        "erinnerung": z.erinnerung_id is not None,
        "erledigt": bool(z.erledigt), "ergebnis": z.ergebnis,
    }


def plan(db: Session, bedarf: dict[str, float] | None = None,
         kapazitaet_minuten_woche: float | None = None) -> list[dict]:
    """Alle offenen Ziele mit Pensum und Machbarkeit (fuer Liste und Regler).

    `bedarf` (ziel_id -> Stunden) rechnet Reglerstellungen, ohne zu speichern.
    Ist das Pensum groesser als die Kapazitaet, nennt `fruehestens` den
    Termin, der mit der verfuegbaren Zeit machbar waere (Owner-Wahl: erst
    Unwichtiges kuerzen, dann warnen; das Kuerzen macht budget.woche).
    """
    return [_zeile(db, z, (bedarf or {}).get(z.id), kapazitaet_minuten_woche) for z in offen(db)]


def abgeschlossen(db: Session) -> list[dict]:
    """Erledigte und vergangene Ziele, juengste zuerst (Seite „Lernen“)."""
    offene = {z.id for z in offen(db)}
    fertig = [z for z in _alle(db) if z.id not in offene]
    fertig.sort(key=lambda z: z.pruefung or date.min, reverse=True)
    return [_zeile(db, z, None, None) for z in fertig]


def _erinnerung_anlegen(db: Session, ziel: Lernziel, ab: datetime | None, wochen: int) -> None:
    from backend.scheduler import BERLIN

    if ab is None:
        morgen = datetime.now(BERLIN).replace(tzinfo=None).date() + timedelta(days=1)
        ab = datetime.combine(morgen, time(15, 0))
    regel = "FREQ=WEEKLY" + (f";INTERVAL={wochen}" if wochen > 1 else "")
    ev = Event(calendar_id=TERMINE_CAL_ID, title=f"Prüfungstermin erfragen: {ziel.titel}",
               description="Vom Lernziel angelegt; endet, sobald der Termin eingetragen ist.",
               start=ab, end=ab + timedelta(minutes=ERINNERUNG_MINUTEN), all_day=False,
               recurrence_rule=regel)
    db.add(ev)
    db.flush()
    ziel.erinnerung_id = ev.id


def _erinnerung_beenden(db: Session, ziel: Lernziel) -> None:
    """Die Serie endet heute; vergangene Vorkommen bleiben im Kalender stehen."""
    from backend.recurrence import set_until
    from backend.scheduler import BERLIN

    if not ziel.erinnerung_id:
        return
    ev = db.get(Event, ziel.erinnerung_id)
    ziel.erinnerung_id = None
    if ev is None:
        return
    jetzt = datetime.now(BERLIN).replace(tzinfo=None)
    if ev.start >= jetzt:
        db.delete(ev)
    else:
        ev.recurrence_rule = set_until(ev.recurrence_rule or "FREQ=WEEKLY", jetzt)


def _pruefungstermin(db: Session, ziel: Lernziel) -> None:
    """Ganztagstermin am Pruefungstag anlegen oder verschieben."""
    ev = db.get(Event, ziel.termin_id) if ziel.termin_id else None
    if ev is None:
        ev = Event(calendar_id=TERMINE_CAL_ID, title=f"Prüfung: {ziel.titel} (Zieltermin)",
                   description="Vom Lernziel angelegt; Datum anpassen, sobald gebucht.",
                   all_day=True, start=datetime.combine(ziel.pruefung, time.min),
                   end=datetime.combine(ziel.pruefung + timedelta(days=1), time.min))
        db.add(ev)
        db.flush()
        ziel.termin_id = ev.id
        return
    ev.start = datetime.combine(ziel.pruefung, time.min)
    ev.end = datetime.combine(ziel.pruefung + timedelta(days=1), time.min)


def anlegen(db: Session, titel: str, pruefung: date | None, stunden_bedarf: float,
            habit_id: str | None, serien: list[str] | None = None,
            stunden_vorher: float = 0.0, termin: bool = True,
            wochen_stunden: float | None = None, erinnerung_wochen: int | None = 1,
            erinnerung_ab: datetime | None = None) -> Lernziel:
    """Ohne `pruefung` ist es ein Ziel mit Termin folgt: Pensum `wochen_stunden`,
    dazu (wenn `erinnerung_wochen`) die Serie „Prüfungstermin erfragen“."""
    if pruefung is None and not wochen_stunden:
        raise ValueError("Ohne Prüfungstermin braucht das Ziel Stunden pro Woche.")
    ziel = Lernziel(titel=titel, pruefung=pruefung, stunden_bedarf=stunden_bedarf,
                    stunden_vorher=stunden_vorher, habit_id=habit_id,
                    serien=json.dumps(serien or []), wochen_stunden=wochen_stunden)
    if pruefung is not None and termin:
        _pruefungstermin(db, ziel)
    if pruefung is None and erinnerung_wochen:
        _erinnerung_anlegen(db, ziel, erinnerung_ab, erinnerung_wochen)
    db.add(ziel)
    db.commit()
    cache_leeren(db)
    return ziel


def _termin_zuruecknehmen(db: Session, ziel: Lernziel, erinnerung_wochen: int) -> None:
    """Datum weg, zurueck zu Termin folgt: Wochenpensum statt Hochrechnung.

    Der vom Ziel angelegte Pruefungstermin faellt mit, sonst stuende ein Tag im
    Kalender, der nicht mehr gilt. Die Erinnerungsserie kommt wieder, wenn sie
    nicht ohnehin laeuft.
    """
    if not ziel.wochen_stunden:
        raise ValueError("Ohne Prüfungstermin braucht das Ziel Stunden pro Woche.")
    ev = db.get(Event, ziel.termin_id) if ziel.termin_id else None
    if ev is not None:
        db.delete(ev)
    ziel.termin_id = None
    ziel.pruefung = None
    if not ziel.erinnerung_id and not ziel.erledigt:
        _erinnerung_anlegen(db, ziel, None, erinnerung_wochen)


def aendern(db: Session, ziel: Lernziel, **felder) -> Lernziel:
    for k in ("titel", "stunden_bedarf", "stunden_vorher", "wochen_stunden"):
        if felder.get(k) is not None:
            setattr(ziel, k, felder[k])
    if felder.get("serien") is not None:
        ziel.serien = json.dumps(felder["serien"])
    if felder.get("termin_offen") and felder.get("pruefung") is not None:
        raise ValueError("Entweder ein Datum oder Termin folgt, nicht beides.")
    if felder.get("pruefung") is not None:
        ziel.pruefung = felder["pruefung"]
        _pruefungstermin(db, ziel)
        _erinnerung_beenden(db, ziel)
    elif felder.get("termin_offen") and ziel.pruefung is not None:
        _termin_zuruecknehmen(db, ziel, felder.get("erinnerung_wochen") or 1)
    if felder.get("ergebnis") is not None:
        if felder["ergebnis"] not in ERGEBNISSE:
            raise ValueError(f"Ergebnis muss eines von {ERGEBNISSE} sein.")
        ziel.ergebnis = felder["ergebnis"]
        ziel.erledigt = True
    elif felder.get("erledigt") is not None:
        ziel.erledigt = felder["erledigt"]
        if not ziel.erledigt:
            ziel.ergebnis = None
    if ziel.erledigt:
        _erinnerung_beenden(db, ziel)
    db.commit()
    cache_leeren(db)
    return ziel


def loeschen(db: Session, ziel: Lernziel) -> None:
    """Die Erinnerungsserie endet mit; der Pruefungstermin bleibt stehen (wie bisher)."""
    _erinnerung_beenden(db, ziel)
    db.delete(ziel)
    db.commit()
    cache_leeren(db)
