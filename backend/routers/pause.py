"""Pausen und Lagebild fuer Chat, App und Web (JWT). Logik in `backend/pause.py`.

* `POST /api/zeit/pause`: „ich rauche gerade" aus dem Chat oder per Knopf.
* `POST /api/zeit/pause/aktion`: die Folgeknoepfe (verlaengern, naechste Gewohnheit
  schieben, Timer anhalten). Nichts davon passiert ohne Klick.
* `GET /api/zeit/zustand`: zuhause, schlaeft, laufende Pause, was jetzt dran ist.
  Der Chat gibt das dem Modell mit, damit es nicht „Lesen ist jetzt dran" sagt,
  waehrend jemand raucht oder schlaeft.

Die Variante fuer Home Assistant (Sprachsatz, Melder-Token) steht in
`routers/anwesenheit.py`.
"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend import anwesenheit, handzeit, pause, schlaf
from backend.database import get_db
from backend.tenant import _session_sub

router = APIRouter(prefix="/api/zeit", tags=["pause"])


def _sub(db: Session) -> str:
    sub = _session_sub(db)
    if not sub:
        raise HTTPException(503, "Kein Mandant")
    return sub


class PausenMeldung(BaseModel):
    art: str = Field(default="rauchen", pattern=r"^(rauchen|pause)$")
    minuten: int = Field(default=pause.MIN_MINUTEN, ge=pause.MIN_MINUTEN, le=pause.MAX_MINUTEN)
    quelle: str = Field(default="chat", pattern=r"^(chat|knopf)$")


class PausenAktion(BaseModel):
    aktion: str = Field(..., pattern=r"^(verlaengern|schieben|timer_anhalten)$")
    minuten: int | None = Field(default=None, ge=1, le=pause.MAX_MINUTEN)
    session_id: str | None = Field(default=None, max_length=36)


@router.post("/pause", status_code=201)
def pause_melden(data: PausenMeldung, db: Session = Depends(get_db)):
    try:
        return pause.melden(db, _sub(db), handzeit.jetzt(), art=data.art,
                            minuten=data.minuten, quelle=data.quelle)
    except pause.PauseFehler as exc:
        raise HTTPException(422, str(exc))


@router.post("/pause/aktion")
def pause_aktion(data: PausenAktion, db: Session = Depends(get_db)):
    sub = _sub(db)
    try:
        if data.aktion == "verlaengern":
            return pause.verlaengern(db, sub, handzeit.jetzt(), data.minuten or 5)
        if data.aktion == "schieben":
            if not data.session_id or not data.minuten:
                raise HTTPException(422, "schieben braucht session_id und minuten")
            return pause.schieben(db, data.session_id, data.minuten)
        return pause.timer_anhalten(db, sub)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except pause.PauseFehler as exc:
        raise HTTPException(409, str(exc))


def _erkannt(db: Session, sub: str, jetzt) -> dict | None:
    """Die eine erkannte Taetigkeit (`backend/jetzt.py`), fail-soft."""
    from backend import jetzt as jetzt_modul

    try:
        return jetzt_modul.als_antwort(jetzt_modul.erkennen(db, sub, jetzt))
    except Exception:
        return None


def zustand(db: Session, sub: str) -> dict:
    """Lagebild jetzt. Eine Funktion, damit der Chat dasselbe sieht wie die App."""
    from backend.models import HabitSession

    jetzt = handzeit.jetzt()
    anw = anwesenheit.zustand_lesen(db, sub)
    letzter = anw["wechsel"][-1] if anw["wechsel"] else None
    stumm = (anw["gemeldet"] is None
             or jetzt - anwesenheit._t(anw["gemeldet"]) > anwesenheit.STUMM_NACH)
    jetzt_dran = (
        db.query(HabitSession)
        .filter(HabitSession.status.in_(pause.OFFEN), HabitSession.start <= jetzt,
                HabitSession.end > jetzt)
        .order_by(HabitSession.start)
        .first()
    )
    naechste = pause.naechste_sitzung(db, jetzt)
    return {
        "jetzt": pause._s(jetzt),
        "zuhause": None if (stumm or not letzter) else letzter["z"],
        "zuhause_seit": letzter["t"] if letzter else None,
        "schlaf": schlaf.stand(db, sub, jetzt),
        "pause": pause.stand(db, sub, jetzt),
        "timer": handzeit.als_antwort(handzeit.laufender(db)),
        "jetzt_dran": ({"session_id": jetzt_dran.id, "titel": pause._titel(jetzt_dran),
                        "start": pause._s(pause._naiv(jetzt_dran.start)),
                        "ende": pause._s(pause._naiv(jetzt_dran.end))} if jetzt_dran else None),
        "erkannt": _erkannt(db, sub, jetzt),
        "naechste": ({"session_id": naechste.id, "titel": pause._titel(naechste),
                      "start": pause._s(pause._naiv(naechste.start))} if naechste else None),
    }


@router.get("/zustand")
def zustand_lesen(db: Session = Depends(get_db)):
    return zustand(db, _sub(db))
