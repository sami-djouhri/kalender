"""Zeit von Hand ueber HTTP: Timer und Haken. Die Logik steht in `backend/handzeit.py`.

Neben `/api/zeit/ingest` (Melder, eigener Token) und bewusst NICHT darin: hier
schreibt ein angemeldeter Mensch, also gilt die normale Anmeldung samt Mandant.
"""
from datetime import date as date_type, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend import handyzeit, handzeit, rueckfragen, zeitstatistik
from backend.database import get_db
from backend.zeit_ingest import IngestFehler, _als_zeitpunkt

router = APIRouter(prefix="/api/zeit", tags=["zeit"])


class TimerStart(BaseModel):
    titel: str = Field(..., min_length=1, max_length=300)
    art: str | None = None
    bezug_typ: str | None = Field(default=None, pattern=r"^(session|habit|event|todo)$")
    bezug_id: str | None = Field(default=None, max_length=200)
    # „laeuft seit": wer erst nach zehn Minuten daran denkt, traegt den Beginn nach.
    seit: str | None = None


class TimerStopp(BaseModel):
    ende: str | None = None


class Haken(BaseModel):
    titel: str = Field(..., min_length=1, max_length=300)
    start: str
    ende: str
    art: str | None = None
    bezug_typ: str | None = Field(default=None, pattern=r"^(session|event|todo)$")
    bezug_id: str | None = Field(default=None, max_length=200)


def _fehler(exc: Exception):
    if isinstance(exc, LookupError):
        raise HTTPException(404, str(exc))
    raise HTTPException(422, str(exc))


@router.get("/timer")
def timer(db: Session = Depends(get_db)):
    """Der laufende Timer oder `null`. Die App fragt das beim Oeffnen."""
    return {"laeuft": handzeit.als_antwort(handzeit.laufender(db))}


@router.post("/timer/start")
def timer_start(data: TimerStart, db: Session = Depends(get_db)):
    try:
        seit = _als_zeitpunkt(data.seit, "seit") if data.seit else None
        zeile = handzeit.starten(
            db, titel=data.titel, art=data.art,
            bezug_typ=data.bezug_typ, bezug_id=data.bezug_id, seit=seit,
        )
    except (IngestFehler, LookupError) as exc:
        _fehler(exc)
    return {"laeuft": handzeit.als_antwort(zeile)}


@router.post("/timer/stopp")
def timer_stopp(data: TimerStopp | None = None, db: Session = Depends(get_db)):
    try:
        ende = _als_zeitpunkt(data.ende, "ende") if data and data.ende else None
        ergebnis = handzeit.stoppen(db, ende=ende)
    except IngestFehler as exc:
        _fehler(exc)
    if ergebnis is None:
        raise HTTPException(409, "Es laeuft kein Timer")
    return ergebnis


@router.post("/haken", status_code=201)
def haken(data: Haken, db: Session = Depends(get_db)):
    try:
        return handzeit.abhaken(
            db, titel=data.titel, start=data.start, ende=data.ende, art=data.art,
            bezug_typ=data.bezug_typ, bezug_id=data.bezug_id,
        )
    except (IngestFehler, LookupError) as exc:
        _fehler(exc)


class Nachtrag(BaseModel):
    habit_id: str = Field(..., min_length=1, max_length=36)
    start: str
    ende: str
    titel: str | None = Field(default=None, max_length=300)


@router.post("/nachtragen", status_code=201)
def nachtragen(data: Nachtrag, db: Session = Depends(get_db)):
    """Zeit fuer eine Gewohnheit ohne geplante Sitzung (`handzeit.nachtragen`)."""
    try:
        return handzeit.nachtragen(
            db, habit_id=data.habit_id, start=data.start, ende=data.ende, titel=data.titel,
        )
    except (IngestFehler, LookupError) as exc:
        _fehler(exc)


class Einplanen(BaseModel):
    habit_id: str = Field(..., min_length=1, max_length=36)
    start: str
    ende: str


@router.post("/einplanen", status_code=201)
def einplanen(data: Einplanen, db: Session = Depends(get_db)):
    """Gewohnheit in eine freie Luecke legen (`handzeit.einplanen`, seit 2026-12-09)."""
    try:
        return handzeit.einplanen(db, habit_id=data.habit_id, start=data.start, ende=data.ende)
    except (IngestFehler, LookupError) as exc:
        _fehler(exc)


@router.get("/belege")
def belege(
    von: date_type = Query(...),
    bis: date_type = Query(...),
    db: Session = Depends(get_db),
):
    """Hand-Messungen mit Bezug im Zeitraum, woran eine Oberflaeche „erledigt" zeigt."""
    if (bis - von).days > 120:
        raise HTTPException(400, "Zeitraum hoechstens 120 Tage")
    return {"belege": handzeit.belege(db, von, bis), "laeuft": handzeit.als_antwort(handzeit.laufender(db))}


@router.get("/statistik")
def statistik(week: str | None = Query(None), db: Session = Depends(get_db)):
    """Wohin die Zeit geht: Woche gegen Vorwoche, geplant gegen getan (`backend/zeitstatistik.py`)."""
    from backend.routers.habits import _parse_week_param

    woche_start, _ = _parse_week_param(week)
    return zeitstatistik.woche(db, woche_start, handzeit.jetzt())


class HandyEintrag(BaseModel):
    taetigkeit: str = Field(..., min_length=1, max_length=100)
    start: str
    ende: str
    extern_id: str = Field(..., min_length=1, max_length=200)
    art: str | None = Field(default=None, max_length=20)
    titel: str | None = Field(default=None, max_length=300)
    genau: bool = False


class HandyStapel(BaseModel):
    eintraege: list[HandyEintrag] = Field(default_factory=list, max_length=handyzeit.MAX_EINTRAEGE)
    # Beides gesetzt: der Stapel ist der ganze Stand dieses Zeitraums (`handyzeit.aufnehmen`).
    fenster_von: str | None = None
    fenster_bis: str | None = None


@router.post("/handy")
def handy(data: HandyStapel, db: Session = Depends(get_db)):
    """Bildschirmzeit der Kalender-App (`backend/handyzeit.py`), Quelle fest `handy`."""
    eintraege = [e.model_dump() for e in data.eintraege]
    try:
        try:
            return handyzeit.aufnehmen(db, eintraege, data.fenster_von, data.fenster_bis)
        except IntegrityError:
            # Zwei Abgleiche zugleich (Handy wiederholt, waehrend der erste noch
            # schreibt): der zweite traf auf die eben committeten Zeilen. Einmal
            # neu, dann findet er sie und aktualisiert, statt mit 500 zu enden.
            db.rollback()
            return handyzeit.aufnehmen(db, eintraege, data.fenster_von, data.fenster_bis)
    except IngestFehler as exc:
        _fehler(exc)


@router.get("/ist")
def ist(
    von: date_type = Query(...),
    bis: date_type = Query(...),
    db: Session = Depends(get_db),
):
    """Gemessene Bloecke im Zeitraum, zugeschnitten wie die Bilanz: das Ist im Raster."""
    if bis < von:
        raise HTTPException(400, "'bis' liegt vor 'von'")
    if (bis - von).days > 62:
        raise HTTPException(400, "Zeitraum hoechstens 62 Tage")
    return {"bloecke": handyzeit.ist_bloecke(db, von, bis)}


@router.get("/rueckfragen")
def rueckfragen_offen(alle: bool = Query(False), db: Session = Depends(get_db)):
    """Hoechstens zwei Rueckfragen zu geplanten Fenstern (`backend/rueckfragen.py`).

    `alle=true` zeigt jede Schaetzung der letzten 48 h, auch die sicheren.
    """
    return {"fragen": rueckfragen.offene(db, alle=alle)}


class Rueckantwort(BaseModel):
    antwort: str = Field(..., pattern=r"^(ja|teils|nein|unklar)$")
    minuten: int | None = Field(default=None, ge=1, le=24 * 60)


@router.post("/rueckfragen/{session_id}")
def rueckfrage_beantworten(session_id: str, data: Rueckantwort, db: Session = Depends(get_db)):
    try:
        return rueckfragen.beantworten(db, session_id, data.antwort, data.minuten)
    except ValueError as exc:
        if isinstance(exc, IngestFehler):
            _fehler(exc)
        raise HTTPException(409, str(exc))
    except LookupError as exc:
        _fehler(exc)
