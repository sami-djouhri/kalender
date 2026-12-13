"""Planung: Fokusphasen, Lernziele, Zeitbudget (Regler), Konflikte loesen, Lernplan.

Entscheide 2026-11-08, Module in backend/{fokus,lernziele,budget,
konflikt_loesen,lernplan}.py. Dieser Router ist nur die Huelle.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend import budget, fokus, konflikt_loesen, konflikte, lernplan, lernziele, schlafplan
from backend.database import get_db
from backend.models import Fokusphase, Habit, HabitSession, Lernplan, Lernziel

router = APIRouter(prefix="/api/planung", tags=["planung"])


# ── Fokusphasen ────────────────────────────────────────────────────────

class FokusIn(BaseModel):
    titel: str = Field(min_length=1, max_length=200)
    von: date
    bis: date
    gewohnheiten: list[str] = []
    serien: list[str] = []
    fuell_gewohnheit: str | None = None


class FokusAendern(BaseModel):
    fuell_gewohnheit: str | None = None


@router.get("/fokusphasen")
def fokus_liste(db: Session = Depends(get_db)):
    return [fokus.als_dict(p) for p in db.query(Fokusphase).order_by(Fokusphase.von).all()]


@router.post("/fokusphasen", status_code=201)
def fokus_anlegen(daten: FokusIn, db: Session = Depends(get_db)):
    try:
        return fokus.als_dict(fokus.anlegen(db, daten.titel, daten.von, daten.bis,
                                            daten.gewohnheiten, daten.serien,
                                            fuell_gewohnheit=daten.fuell_gewohnheit))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.patch("/fokusphasen/{phase_id}")
def fokus_aendern(phase_id: str, daten: FokusAendern, db: Session = Depends(get_db)):
    """Fuell-Gewohnheit setzen oder leeren (null); plant den Zeitraum neu."""
    p = db.get(Fokusphase, phase_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Fokusphase nicht gefunden")
    if daten.fuell_gewohnheit and db.get(Habit, daten.fuell_gewohnheit) is None:
        raise HTTPException(status_code=404, detail="Gewohnheit nicht gefunden")
    p.fuell_gewohnheit = daten.fuell_gewohnheit or None
    db.commit()
    fokus.neu_planen(db, p.von, p.bis)
    return fokus.als_dict(p)


@router.delete("/fokusphasen/{phase_id}", status_code=204)
def fokus_loeschen(phase_id: str, db: Session = Depends(get_db)):
    p = db.get(Fokusphase, phase_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Fokusphase nicht gefunden")
    fokus.loeschen(db, p)


# ── Lernziele ──────────────────────────────────────────────────────────

class LernzielIn(BaseModel):
    titel: str = Field(min_length=1, max_length=200)
    # Leer = Termin folgt: dann sind `wochen_stunden` Pflicht, und die Erinnerung
    # „Prüfungstermin erfragen“ laeuft alle `erinnerung_wochen` Wochen (0 = keine).
    pruefung: date | None = None
    stunden_bedarf: float = Field(gt=0, le=2000)
    stunden_vorher: float = Field(default=0, ge=0, le=2000)
    habit_id: str | None = None
    serien: list[str] = []
    termin: bool = True
    wochen_stunden: float | None = Field(default=None, gt=0, le=60)
    erinnerung_wochen: int = Field(default=1, ge=0, le=8)
    erinnerung_ab: datetime | None = None


class LernzielAendern(BaseModel):
    titel: str | None = None
    pruefung: date | None = None
    stunden_bedarf: float | None = Field(default=None, gt=0, le=2000)
    stunden_vorher: float | None = Field(default=None, ge=0, le=2000)
    serien: list[str] | None = None
    erledigt: bool | None = None
    wochen_stunden: float | None = Field(default=None, gt=0, le=60)
    ergebnis: Literal["bestanden", "nicht_bestanden"] | None = None
    # Ein eingetragenes Datum wieder auf „Termin folgt“ setzen (abgesagt, verschoben).
    termin_offen: bool | None = None
    erinnerung_wochen: int | None = Field(default=None, ge=1, le=8)


def _kapazitaet(db: Session) -> float:
    """Freie Minuten einer typischen Woche (die naechsten 7 Tage) fuer Lernziele.

    Abzueglich der Haelfte der Sport-Wuensche, die Lernziele nie wegnehmen duerfen.
    """
    heute = date.today()
    frei = sum(budget.freie_minuten(db, heute + timedelta(days=i)) for i in range(7))
    sport = sum(h.target_hours_per_week * 60 * budget.SPORT_MINDESTANTEIL
                for h in db.query(Habit).filter(Habit.active == True).all()  # noqa: E712
                if budget.vorrang(db, h) == budget.VORRANG_SPORT)
    return max(0.0, frei - sport)


@router.get("/lernziele")
def lernziele_liste(abgeschlossen: bool = False, db: Session = Depends(get_db)):
    kapazitaet = _kapazitaet(db)
    antwort = {"ziele": lernziele.plan(db, kapazitaet_minuten_woche=kapazitaet),
               "kapazitaet_stunden_woche": round(kapazitaet / 60, 1)}
    if abgeschlossen:
        antwort["abgeschlossen"] = lernziele.abgeschlossen(db)
    return antwort


@router.post("/lernziele", status_code=201)
def lernziel_anlegen(d: LernzielIn, db: Session = Depends(get_db)):
    if d.pruefung is None and d.wochen_stunden is None:
        raise HTTPException(status_code=422, detail="Ohne Prüfungstermin braucht das Ziel Stunden pro Woche.")
    erinnerung_ab = d.erinnerung_ab
    if erinnerung_ab is not None and erinnerung_ab.tzinfo is not None:
        from backend.scheduler import BERLIN
        erinnerung_ab = erinnerung_ab.astimezone(BERLIN).replace(tzinfo=None)
    z = lernziele.anlegen(db, d.titel, d.pruefung, d.stunden_bedarf, d.habit_id, d.serien,
                          d.stunden_vorher, d.termin, wochen_stunden=d.wochen_stunden,
                          erinnerung_wochen=d.erinnerung_wochen, erinnerung_ab=erinnerung_ab)
    _woche_neu(db)
    return {"id": z.id}


@router.put("/lernziele/{ziel_id}")
def lernziel_aendern(ziel_id: str, d: LernzielAendern, db: Session = Depends(get_db)):
    z = db.get(Lernziel, ziel_id)
    if z is None:
        raise HTTPException(status_code=404, detail="Lernziel nicht gefunden")
    try:
        lernziele.aendern(db, z, **d.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    _woche_neu(db)
    return {"id": z.id}


@router.delete("/lernziele/{ziel_id}", status_code=204)
def lernziel_loeschen(ziel_id: str, db: Session = Depends(get_db)):
    z = db.get(Lernziel, ziel_id)
    if z is None:
        raise HTTPException(status_code=404, detail="Lernziel nicht gefunden")
    lernziele.loeschen(db, z)
    _woche_neu(db)


def _woche_neu(db: Session) -> None:
    from backend.scheduler import _week_start_from_date, reschedule_week

    reschedule_week(db, _week_start_from_date(date.today()))


# ── Zeitbudget (Regler) ────────────────────────────────────────────────

class BudgetIn(BaseModel):
    woche: date | None = None
    wuensche: dict[str, float] = {}       # habit_id -> Wochenminuten
    lernziele: dict[str, float] = {}      # ziel_id -> Stundenbedarf
    schlaf_minuten: int | None = Field(default=None, ge=360, le=600)
    fuellgrad: int | None = Field(default=None, ge=0, le=100)
    laengen: dict[str, int] = {}


def _laengen_setzen(db: Session, laengen: dict[str, int]) -> None:
    for hid, minuten in laengen.items():
        h = db.get(Habit, hid)
        if h is not None:
            h.session_duration_minutes = max(budget.SITZUNG_MIN, min(budget.SITZUNG_MAX, int(minuten)))


def _budget_antwort(db: Session, woche_start: date, wuensche: dict[str, float] | None = None,
                    bedarf: dict[str, float] | None = None, sitzungen: list | None = None) -> dict:
    w = budget.woche(db, woche_start, wuensche or None)
    tage = [woche_start + timedelta(days=i) for i in range(7)]
    fuell = {fokus.fuell_gewohnheit(db, t) for t in tage} - {None}
    geplant = _geplante_minuten(db, woche_start)
    zeilen = []
    # Alle aktiven Gewohnheiten, auch ruhende: sonst verschwinden in einer
    # Fokusphase die Regler genau der Gewohnheiten, die danach wiederkommen.
    for h in db.query(Habit).filter(Habit.active == True).all():  # noqa: E712
        hid = h.id
        gemessen = budget.sitzungslaenge(db, h) != h.session_duration_minutes
        zeilen.append({
            "habit_id": hid, "name": h.name, "farbe": h.color,
            "vorrang": w["vorrang"].get(hid, budget.vorrang(db, h)),
            "wunsch_minuten": round((wuensche or {}).get(hid, h.target_hours_per_week * 60)),
            "bedarf_minuten": round(w["bedarf"].get(hid, 0)),
            "zuteilung_minuten": round(w["zuteilung"].get(hid, 0)),
            # Was wirklich in der Woche liegt, samt Fuellung freier Tage.
            "geplant_minuten": round(geplant.get(hid, 0)),
            "sitzung_minuten": budget.sitzungslaenge(db, h),
            "sitzung_eingestellt": h.session_duration_minutes,
            "sitzung_gemessen": gemessen,
            "ruht": all(fokus.ruht(db, hid, t) for t in tage),
            "fuellt": hid in fuell,
        })
    zeilen.sort(key=lambda z: (z["ruht"] and not z["fuellt"], z["vorrang"], z["name"]))
    antwort = {
        "woche": woche_start.isoformat(),
        "frei_minuten": w["frei"],
        "verplant_minuten": round(sum(w["zuteilung"].values())),
        "gewohnheiten": zeilen,
        "warnungen": w["warnungen"],
        "schlaf_minuten": schlafplan.schlaf_minuten(db),
        "fuellgrad": budget.fuellgrad(db),
        "freie_tage": [t.isoformat() for t in tage
                       if t >= date.today() and _tagestyp(db, t) in budget.FREIE_TAGESTYPEN],
        "lernziele": lernziele.plan(db, bedarf or None, kapazitaet_minuten_woche=_kapazitaet(db)),
    }
    if sitzungen is not None:
        antwort["sitzungen"] = sitzungen
    return antwort


def _geplante_minuten(db: Session, woche_start: date) -> dict[str, float]:
    from backend.scheduler import BERLIN

    anfang = datetime.combine(woche_start, datetime.min.time()).replace(tzinfo=BERLIN)
    ende = anfang + timedelta(days=7)
    out: dict[str, float] = {}
    for s in db.query(HabitSession).filter(
            HabitSession.start >= anfang, HabitSession.start < ende,
            HabitSession.status != "dismissed").all():
        out[s.habit_id] = out.get(s.habit_id, 0) + (s.end - s.start).total_seconds() / 60
    return out


def _tagestyp(db: Session, tag: date) -> str:
    from backend.routers.daytype import _get_daytype_display

    return _get_daytype_display(db, tag)


def _wochenstart(woche: date | None) -> date:
    from backend.scheduler import _week_start_from_date

    return _week_start_from_date(woche or date.today())


def _caches_leeren(db: Session) -> None:
    budget.cache_leeren(db)
    schlafplan.cache_leeren(db)
    lernziele.cache_leeren(db)
    fokus.cache_leeren(db)


@router.get("/zeitbudget")
def zeitbudget(woche: date | None = Query(None), db: Session = Depends(get_db)):
    return _budget_antwort(db, _wochenstart(woche))


@router.post("/zeitbudget/vorschau")
def zeitbudget_vorschau(d: BudgetIn, db: Session = Depends(get_db)):
    """Regler auf Probe: der echte Planer laeuft in einem Savepoint, danach zurueck.

    So sieht die Vorschau genau das, was Speichern ergaebe, ohne eine zweite
    Rechnung, die davon abweichen koennte.
    """
    from backend.scheduler import BERLIN, schedule_week

    start = _wochenstart(d.woche)
    punkt = db.begin_nested()
    try:
        for hid, minuten in d.wuensche.items():
            h = db.get(Habit, hid)
            if h is not None:
                h.target_hours_per_week = max(0.0, minuten) / 60
        for zid, stunden in d.lernziele.items():
            z = db.get(Lernziel, zid)
            if z is not None:
                z.stunden_bedarf = max(1.0, stunden)
        _laengen_setzen(db, d.laengen)
        if d.schlaf_minuten:
            db.info["_schlaf_probe"] = d.schlaf_minuten
        if d.fuellgrad is not None:
            db.info["_fuellgrad_probe"] = d.fuellgrad
        db.flush()
        _caches_leeren(db)
        schedule_week(db, start, festschreiben=False)
        ende = datetime.combine(start + timedelta(days=7), datetime.min.time()).replace(tzinfo=BERLIN)
        anfang = datetime.combine(start, datetime.min.time()).replace(tzinfo=BERLIN)
        sitzungen = [{
            "habit_id": s.habit_id, "name": s.habit.name if s.habit else "",
            "start": s.start.replace(tzinfo=None).isoformat(timespec="minutes"),
            "ende": s.end.replace(tzinfo=None).isoformat(timespec="minutes"),
        } for s in db.query(HabitSession).filter(
            HabitSession.start >= anfang, HabitSession.start < ende,
            HabitSession.status.in_(["pending", "accepted"])).order_by(HabitSession.start).all()]
        antwort = _budget_antwort(db, start, d.wuensche, d.lernziele, sitzungen)
    finally:
        punkt.rollback()
        db.info.pop("_schlaf_probe", None)
        db.info.pop("_fuellgrad_probe", None)
        db.expire_all()
        _caches_leeren(db)
    return antwort


@router.put("/zeitbudget")
def zeitbudget_speichern(d: BudgetIn, db: Session = Depends(get_db)):
    from backend.mandant_einstellungen import wert_setzen
    from backend.scheduler import reschedule_week
    from backend.tenant import _session_sub

    for hid, minuten in d.wuensche.items():
        h = db.get(Habit, hid)
        if h is not None:
            h.target_hours_per_week = max(0.0, minuten) / 60
    for zid, stunden in d.lernziele.items():
        z = db.get(Lernziel, zid)
        if z is not None:
            z.stunden_bedarf = max(1.0, stunden)
    _laengen_setzen(db, d.laengen)
    db.commit()
    if d.schlaf_minuten:
        wert_setzen(db, _session_sub(db), schlafplan.SCHLAF_SCHLUESSEL, str(d.schlaf_minuten))
    if d.fuellgrad is not None:
        wert_setzen(db, _session_sub(db), budget.FUELLGRAD_SCHLUESSEL, str(d.fuellgrad))
    _caches_leeren(db)
    start = _wochenstart(d.woche)
    for i in range(3):
        reschedule_week(db, start + timedelta(days=7 * i))
    return _budget_antwort(db, start)


# ── Konflikte loesen ───────────────────────────────────────────────────

class KonfliktIn(BaseModel):
    a: dict
    b: dict


class LoesenIn(BaseModel):
    art: str = Field(pattern=r"^(termin|sitzung)$")
    id: str
    aktion: str = Field(pattern=r"^(verschieben|aussetzen|kuerzen|loeschen)$")
    start: datetime | None = None
    ende: datetime | None = None


def _wand(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=None) if dt and dt.tzinfo else dt


@router.get("/konflikte")
def konflikte_lesen(von: date = Query(...), bis: date = Query(...), db: Session = Depends(get_db)):
    """Ueberschneidungen von `von` bis `bis` (hoechstens 120 Tage), Serien expandiert.

    Gleicher Inhalt wie `/api/mobile/konflikte`; hier fuer das Web, das die
    Planungsrouten spricht und keine Mobile-Sicht hat.
    """
    if bis < von or (bis - von).days > 120:
        raise HTTPException(status_code=400, detail="bis muss nach von liegen, hoechstens 120 Tage")
    return {"konflikte": konflikte.bereich(db, von, bis)}


@router.post("/konflikt/vorschlag")
def konflikt_vorschlag(d: KonfliktIn, db: Session = Depends(get_db)):
    return konflikt_loesen.vorschlag(db, d.a, d.b)


@router.post("/konflikt/loesen")
def konflikt_loesen_route(d: LoesenIn, db: Session = Depends(get_db)):
    try:
        return konflikt_loesen.loesen(db, d.art, d.id, d.aktion, _wand(d.start), _wand(d.ende))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── Lernplan-Assistent ─────────────────────────────────────────────────

class PruefungIn(BaseModel):
    titel: str = Field(min_length=1, max_length=200)
    start: datetime
    ende: datetime
    ort: str | None = None


class LernplanIn(BaseModel):
    titel: str = Field(min_length=1, max_length=200)
    von: date | None = None
    pruefungen: list[PruefungIn] = Field(min_length=1)
    werktag_minuten: int = Field(default=120, ge=0, le=600)
    wochenende_minuten: int = Field(default=240, ge=0, le=720)
    block_max_minuten: int = Field(default=120, ge=15, le=240)
    probepruefungen: bool = True
    probe_minuten: int = Field(default=180, ge=30, le=300)
    vorabend: bool = True
    tasche: bool = True
    fokus_gewohnheiten: list[str] = []
    fokus_serien: list[str] = []


def _vorgaben(d: LernplanIn) -> lernplan.Vorgaben:
    def wand(dt: datetime) -> datetime:
        return dt.replace(tzinfo=None) if dt.tzinfo else dt

    return lernplan.Vorgaben(
        titel=d.titel, von=d.von or date.today(),
        pruefungen=[lernplan.Pruefung(p.titel, wand(p.start), wand(p.ende), p.ort) for p in d.pruefungen],
        werktag_minuten=d.werktag_minuten, wochenende_minuten=d.wochenende_minuten,
        block_max_minuten=d.block_max_minuten, probepruefungen=d.probepruefungen,
        probe_minuten=d.probe_minuten, vorabend=d.vorabend, tasche=d.tasche,
        fokus_gewohnheiten=d.fokus_gewohnheiten, fokus_serien=d.fokus_serien)


@router.post("/lernplan/vorschau")
def lernplan_vorschau(d: LernplanIn, db: Session = Depends(get_db)):
    try:
        return lernplan.vorschau(db, _vorgaben(d))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/lernplan", status_code=201)
def lernplan_anlegen(d: LernplanIn, db: Session = Depends(get_db)):
    try:
        plan = lernplan.anlegen(db, _vorgaben(d))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"id": plan.id, "termine": len(__import__("json").loads(plan.termine))}


@router.get("/lernplaene")
def lernplaene(db: Session = Depends(get_db)):
    import json
    return [{"id": p.id, "titel": p.titel, "von": p.von.isoformat(), "bis": p.bis.isoformat(),
             "termine": len(json.loads(p.termine or "[]")), "fokusphase_id": p.fokusphase_id}
            for p in db.query(Lernplan).order_by(Lernplan.von).all()]


@router.delete("/lernplaene/{plan_id}", status_code=204)
def lernplan_loeschen(plan_id: str, db: Session = Depends(get_db)):
    p = db.get(Lernplan, plan_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Lernplan nicht gefunden")
    lernplan.loeschen(db, p)


class BelegungEin(BaseModel):
    id: str = Field(..., min_length=1, max_length=200)
    titel: str = Field("", max_length=300)
    start: datetime
    ende: datetime


class BelegungenEin(BaseModel):
    eintraege: list[BelegungEin] = Field(default_factory=list)


@router.put("/belegungen/{quelle}")
def belegungen_abgleichen(quelle: str, daten: BelegungenEin, db: Session = Depends(get_db)):
    """Ganze Liste einer Quelle (heute nur `aufgaben`); ersetzt deren Bestand und
    plant betroffene Wochen neu (`backend/fremde_belegungen.py`)."""
    from backend import fremde_belegungen

    try:
        return fremde_belegungen.abgleichen(db, quelle, [e.model_dump() for e in daten.eintraege])
    except fremde_belegungen.AbgleichFehler as e:
        raise HTTPException(status_code=422, detail=str(e))


class FaelligkeitEin(BaseModel):
    id: str = Field(..., min_length=1, max_length=200)
    titel: str = Field("", max_length=300)
    faellig: date
    ab: date | None = None
    prioritaet: str = Field("mittel", max_length=10)
    energie: str = Field("mittel", max_length=10)
    dauer_min: int | None = Field(None, ge=1, le=1440)


class FaelligkeitenEin(BaseModel):
    eintraege: list[FaelligkeitEin] = Field(default_factory=list)


@router.put("/faelligkeiten/{quelle}")
def faelligkeiten_abgleichen(quelle: str, daten: FaelligkeitenEin, db: Session = Depends(get_db)):
    """Ganze Liste offener Aufgaben mit Frist und ohne Uhrzeit (heute nur `aufgaben`);
    ersetzt deren Bestand. Gelesen von Vorschlaegen und Uebersicht (seit 2026-12-13)."""
    from backend import fremde_belegungen

    try:
        return fremde_belegungen.faelligkeiten_abgleichen(
            db, quelle, [e.model_dump() for e in daten.eintraege])
    except fremde_belegungen.AbgleichFehler as e:
        raise HTTPException(status_code=422, detail=str(e))
