from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.birthday_utils import regenerate_birthday_events
from backend.config import settings
from backend.database import get_db
from backend.mandant_einstellungen import stand_vorruecken
from backend.models import Contact
from backend.schemas import ContactAbgleich, ContactCreate, ContactResponse, ContactUpdate

router = APIRouter(prefix="/api/contacts", tags=["contacts"])

# Schluessel in `mandant_einstellungen`: Stand des zuletzt angewendeten Abgleichs.
ABGLEICH_STAND = "kontakte_abgleich_stand"


@router.get("", response_model=list[ContactResponse])
def list_contacts(db: Session = Depends(get_db)):
    return db.query(Contact).order_by(Contact.name).all()


@router.post("", response_model=ContactResponse, status_code=201)
def create_contact(data: ContactCreate, db: Session = Depends(get_db)):
    contact = Contact(**data.model_dump())
    db.add(contact)
    db.commit()
    db.refresh(contact)
    regenerate_birthday_events(db)
    return contact


@router.put("/abgleich")
def abgleich(data: ContactAbgleich, db: Session = Depends(get_db)) -> dict:
    """Ersetzt die Kontakte des Mandanten durch den Stand aus kontakte-api.

    Seit 2026-11-07 ist Saganta Kontakte die Quelle; hier liegt nur noch der
    Spiegel der Daten, die der Kalender braucht: eine Zeile je Geburtstag oder
    Jahrestag. Ersetzt wird in einer Transaktion, damit ein abgebrochener
    Abgleich keinen halben Bestand hinterlaesst. Die Session ist auf den
    Mandanten gescoped, das Loeschen trifft also nur seine Zeilen.

    Mit ``stand`` wird ein verspaeteter aelterer Vollabgleich verworfen
    (``veraltet: true``), sonst ersetzte er einen neueren, etwa ein korrigiertes
    Geburtsdatum durch das alte. Ohne ``stand`` (alte Clients) wie bisher.
    """
    sub = db.info.get("owner_sub") or settings.DEFAULT_OWNER_SUB
    if data.stand is not None and sub:
        if not stand_vorruecken(db, sub, ABGLEICH_STAND, data.stand):
            db.rollback()
            return {"ok": True, "veraltet": True, "anzahl": 0}
    db.query(Contact).delete(synchronize_session=False)
    for e in data.eintraege:
        db.add(Contact(
            id=e.id,
            name=e.name,
            birthday=e.birthday,
            art=None if e.art == "geburtstag" else e.art,
        ))
    db.commit()
    regenerate_birthday_events(db)
    return {"ok": True, "anzahl": len(data.eintraege)}


@router.get("/{contact_id}", response_model=ContactResponse)
def get_contact(contact_id: str, db: Session = Depends(get_db)):
    contact = db.query(Contact).filter(Contact.id == contact_id).first()
    if not contact:
        raise HTTPException(status_code=404, detail="Kontakt nicht gefunden")
    return contact


@router.put("/{contact_id}", response_model=ContactResponse)
def update_contact(contact_id: str, data: ContactUpdate, db: Session = Depends(get_db)):
    contact = db.query(Contact).filter(Contact.id == contact_id).first()
    if not contact:
        raise HTTPException(status_code=404, detail="Kontakt nicht gefunden")
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(contact, key, value)
    db.commit()
    db.refresh(contact)
    regenerate_birthday_events(db)
    return contact


@router.delete("/{contact_id}", status_code=204)
def delete_contact(contact_id: str, db: Session = Depends(get_db)):
    contact = db.query(Contact).filter(Contact.id == contact_id).first()
    if not contact:
        raise HTTPException(status_code=404, detail="Kontakt nicht gefunden")
    db.delete(contact)
    db.commit()
    regenerate_birthday_events(db)
