"""Papierkorb der Termine (seit 2026-11-21): 30 Tage, auch fuer Reihen.

Entscheid 2026-11-06: Loeschen heisst in allen Saganta-Apps
„Rueckgaengig-Leiste plus 30 Tage Papierkorb". Abgelegt wird in
``routers/events.py`` an den drei Loeschstellen; hier liegt das Zurueckholen.

* ``termin``: die Zeile kommt mit derselben Kennung zurueck (Notizen und
  ProjectDeck zeigen ueber sie auf den Termin), danach Weg, Tag und Woche wie
  beim Anlegen.
* ``ausnahme`` / ``abschnitt``: der vorige EXDATE- bzw. RRULE-Wert wird
  zurueckgesetzt. Hat jemand die Reihe seither geloescht, gibt es nichts
  zurueckzusetzen (409).

Mandantentrennung macht der globale Scope (``backend/tenant.py``, Papierkorb ist
STRICT); die Abfragen hier filtern zusaetzlich nichts von Hand.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend import papierkorb_mechanik as korb
from backend.database import get_db
from backend.models import Event, Papierkorb
from backend.routers.events import _reschedule_around, _tag_nachplanen
from backend.scheduler import check_conflicts_after_event_change
from backend.wege import weg_aktualisieren

router = APIRouter(prefix="/api/papierkorb", tags=["papierkorb"])


class PapierkorbAus(BaseModel):
    id: int
    art: str
    alte_id: str
    titel: str
    geloescht_am: datetime
    endgueltig_am: datetime


def _eintrag(db: Session, eintrag_id: int) -> Papierkorb:
    e = db.query(Papierkorb).filter(Papierkorb.id == eintrag_id).first()
    if e is None:
        raise HTTPException(status_code=404, detail="Nicht im Papierkorb")
    return e


@router.get("", response_model=list[PapierkorbAus])
def liste(db: Session = Depends(get_db)):
    zeilen = db.query(Papierkorb).order_by(Papierkorb.geloescht_am.desc()).all()
    return [
        PapierkorbAus(id=z.id, art=z.art, alte_id=z.alte_id, titel=z.titel,
                      geloescht_am=z.geloescht_am, endgueltig_am=korb.frist_ende(z))
        for z in zeilen
    ]


@router.post("/{eintrag_id}/wiederherstellen")
def wiederherstellen(eintrag_id: int, db: Session = Depends(get_db)) -> dict:
    e = _eintrag(db, eintrag_id)
    daten = korb.daten_von(e)
    if e.art == "termin":
        zeile = dict(daten.get("zeile") or {})
        if zeile.get("owner_sub") != e.owner_sub:
            raise HTTPException(status_code=404, detail="Nicht im Papierkorb")
        if db.get(Event, zeile.get("id")) is not None:
            raise HTTPException(status_code=409, detail="Den Termin gibt es schon")
        event = korb.dict_als_zeile(Event, zeile)
        db.add(event)
        db.delete(e)
        db.flush()
        weg_aktualisieren(db, event)
        db.commit()
        db.refresh(event)
        _tag_nachplanen(db, event.start.date())
        _reschedule_around(db, event.start, event.end)
        db.refresh(event)
        check_conflicts_after_event_change(db, event)
        return {"art": e.art, "event_id": event.id}

    event = db.query(Event).filter(Event.id == daten.get("event_id")).first()
    if event is None:
        raise HTTPException(status_code=409, detail="Die Reihe gibt es nicht mehr")
    if e.art == "ausnahme":
        event.recurrence_exdates = daten.get("vorher")
    elif e.art == "abschnitt":
        event.recurrence_rule = daten.get("vorher")
    else:
        raise HTTPException(status_code=400, detail=f"Unbekannte Art {e.art}")
    db.delete(e)
    db.commit()
    tag = datetime.fromisoformat(daten["tag"]).date() if daten.get("tag") else event.start.date()
    _tag_nachplanen(db, tag)
    return {"art": e.art, "event_id": event.id}


@router.delete("/{eintrag_id}", status_code=204)
def endgueltig(eintrag_id: int, db: Session = Depends(get_db)) -> None:
    db.delete(_eintrag(db, eintrag_id))
    db.commit()
