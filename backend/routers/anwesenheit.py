"""Anwesenheit ueber HTTP. Die Logik steht in `backend/anwesenheit.py`.

Zwei Router wie beim Zeit-Eingang:

* `melder_router`: `POST /api/zeit/anwesenheit` fuer Home Assistant, ohne JWT,
  mit Melder-Token der Quelle `anwesenheit` (`X-Zeit-Token`). Ohne eingerichteten
  Token ist der Weg aus (403), wie `/api/zeit/ingest`.
* `router` (JWT): Stand, offene Frage und Antwort fuer App und Web.
"""
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend import anwesenheit, handzeit, pause, schlaf
from backend.database import get_db
from backend.tenant import _session_sub
from backend.zeit_ingest import ingest_erlaubt, pruefe_token, token_bekannt

QUELLE = "anwesenheit"

melder_router = APIRouter(prefix="/api/zeit", tags=["anwesenheit"])
router = APIRouter(prefix="/api/zeit/anwesenheit", tags=["anwesenheit"])


def _sub(db: Session) -> str:
    sub = _session_sub(db)
    if not sub:
        raise HTTPException(503, "Kein Mandant")
    return sub


class Meldung(BaseModel):
    zuhause: bool
    schlaeft: bool | None = None


class PausenMeldung(BaseModel):
    art: str = Field(default="rauchen", pattern=r"^(rauchen|pause)$")
    minuten: int = Field(default=pause.MIN_MINUTEN, ge=pause.MIN_MINUTEN, le=pause.MAX_MINUTEN)


def _melder_pruefen(x_zeit_token: str | None) -> None:
    if not ingest_erlaubt():
        raise HTTPException(403, "Eingang ist nicht eingerichtet (ZEIT_INGEST_TOKENS nicht gesetzt)")
    if not token_bekannt(x_zeit_token) or not pruefe_token(x_zeit_token, QUELLE):
        raise HTTPException(401, f"Token fehlt oder gilt nicht fuer die Quelle '{QUELLE}'")


@melder_router.post("/anwesenheit")
def melden(
    data: Meldung,
    x_zeit_token: str | None = Header(default=None, alias="X-Zeit-Token"),
    db: Session = Depends(get_db),
):
    """Zustand von ``binary_sensor.anwesend``: bei jedem Wechsel und alle 30 min.

    Home Assistant schickt nur ``on``/``off``; ``unknown`` nach einem Neustart
    kommt gar nicht erst an (Bedingung in der Automation).
    """
    _melder_pruefen(x_zeit_token)
    sub = _sub(db)
    jetzt = handzeit.jetzt()
    schlafwechsel = None
    if data.schlaeft is not None:
        schlafwechsel = schlaf.melden(db, sub, data.schlaeft, jetzt)["wechsel"]
    ergebnis = anwesenheit.melden(db, sub, data.zuhause, jetzt)
    neu_gelegt = []
    if ergebnis["heimkehr"]:
        weg_seit, ankunft = ergebnis["heimkehr"]
        neu_gelegt = anwesenheit.heimkehr_verarbeiten(db, sub, weg_seit, ankunft)
    return {"wechsel": ergebnis["wechsel"], "neu_gelegt": neu_gelegt, "schlafwechsel": schlafwechsel}


@melder_router.post("/pause/melden")
def pause_melden(
    data: PausenMeldung,
    x_zeit_token: str | None = Header(default=None, alias="X-Zeit-Token"),
    db: Session = Depends(get_db),
):
    """Sprachsatz in Home Assistant („ich rauche"). Gleicher Melder-Token wie oben."""
    _melder_pruefen(x_zeit_token)
    try:
        return pause.melden(db, _sub(db), handzeit.jetzt(), art=data.art,
                            minuten=data.minuten, quelle="sprache")
    except pause.PauseFehler as exc:
        raise HTTPException(422, str(exc))


@router.get("")
def stand(db: Session = Depends(get_db)):
    """Letzter Zustand, Lebenszeichen und offene Frage (fuer App, Web und Fehlersuche)."""
    sub = _sub(db)
    daten = anwesenheit.zustand_lesen(db, sub)
    letzter = daten["wechsel"][-1] if daten["wechsel"] else None
    return {
        "zuhause": letzter["z"] if letzter else None,
        "seit": letzter["t"] if letzter else None,
        "gemeldet": daten["gemeldet"],
        "frage": anwesenheit.offene_frage(db, sub, handzeit.jetzt()),
    }


@router.get("/frage")
def frage(db: Session = Depends(get_db)):
    """Die offene Frage oder ``null``. Die App fragt das im WLAN alle 15 Minuten."""
    return {"frage": anwesenheit.offene_frage(db, _sub(db), handzeit.jetzt())}


class Antwort(BaseModel):
    art: str = Field(..., pattern=r"^(frueher_schluss|was_ist_heute)$")
    antwort: str = Field(..., pattern=r"^(feierabend|krank|nur_kurz|frei|homeoffice|handy_vergessen)$")
    ankunft: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$")
    ende: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")


@router.post("/antwort")
def antworten(data: Antwort, db: Session = Depends(get_db)):
    try:
        return anwesenheit.beantworten(db, _sub(db), data.art, data.antwort, handzeit.jetzt(),
                                       ankunft=data.ankunft, ende=data.ende)
    except LookupError as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
