import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.suchmuster import ESCAPE, enthaelt
from backend import papierkorb_mechanik as korb
from backend.models import Calendar, Event, Papierkorb
from backend.recurrence import add_exdate, expand_events, set_until
from backend.scheduler import (
    _ensure_aware,
    _week_start_from_date,
    check_conflicts_after_event_change,
    reschedule_week,
)
from backend.schemas import EventCreate, EventResponse, EventUpdate
from backend.system_calendars import DAYTYPE_CALENDARS, GENERATED_CALENDAR_IDS, WEGE_CALENDAR_ID
from backend.wanduhr import als_wanduhr
from backend.wege import tag_planen, weg_aktualisieren, weg_entfernen

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/events", tags=["events"])

GESPERRTE_KALENDER = GENERATED_CALENDAR_IDS | set(DAYTYPE_CALENDARS.values())

_SPERRGRUND = {
    **{cal: "Feiertage und Geburtstage werden erzeugt: Einträge dort gingen beim "
            "nächsten Start verloren." for cal in GENERATED_CALENDAR_IDS},
    **{cal: "Tagestypen werden über POST /api/day-type/set gesetzt, nicht als Termin "
            "angelegt, sonst wird der Tag mehrdeutig." for cal in DAYTYPE_CALENDARS.values()},
    # Eigener Grund statt der Feiertags-Begründung von oben: die stimmte für
    # diesen Kalender inhaltlich nicht und hätte beim Lesen in die Irre geführt.
    WEGE_CALENDAR_ID: "Wege werden aus dem Ort des Zieltermins berechnet. Ein von "
                      "Hand angelegter Eintrag würde beim nächsten Speichern des "
                      "Termins überschrieben. Ort am Termin setzen statt hier.",
}


def _kalender_pruefen(calendar_id: str) -> None:
    """Wehrt Schreibzugriffe auf erzeugte und auf Steuer-Kalender ab."""
    if calendar_id in GESPERRTE_KALENDER:
        raise HTTPException(status_code=403, detail=_SPERRGRUND[calendar_id])


def _schreibschutz(event: Event) -> None:
    """Verweigert Änderung/Löschung an Zeilen, die dem Aufrufer nicht gehören.

    Zwei Faelle, beide vor 2026-08-24 offen (gemessen in scripts/simulieren.py,
    Sonde „Schutz der globalen Feiertage"):

    1. **Erzeugte Kalender.** Anlegen war mit 403 gesperrt, Ändern und Löschen
       nicht, die Sperre sass allein im Erzeugungspfad.
    2. **Zeilen ohne Besitzer.** Feiertags-Events sind die einzigen, die *jeder*
       Mandant sieht (``owner_sub IS NULL``, siehe backend/tenant.py). Genau
       deshalb liess sich der 25.12. von einem beliebigen Mandanten fuer **alle**
       loeschen: samt Tagestyp, an dem Heiz- und Weckautomatik haengen.
    """
    if event.calendar_id in GESPERRTE_KALENDER:
        raise HTTPException(status_code=403, detail=_SPERRGRUND[event.calendar_id])
    if event.owner_sub is None:
        raise HTTPException(
            status_code=403,
            detail="Systemzeilen ohne Besitzer sind für alle Mandanten sichtbar und "
                   "können nicht geändert werden.",
        )


@router.get("", response_model=list[EventResponse])
def list_events(
    calendar_id: str | None = Query(None),
    start: datetime | None = Query(None),
    end: datetime | None = Query(None),
    projekt: str | None = Query(None, max_length=4000),
    db: Session = Depends(get_db),
):
    # Fenstergrenzen zuerst auf die Hauskonvention bringen (Berliner Wanduhr,
    # zonenlos: siehe backend/wanduhr.py). Das Frontend schickt sie als
    # `Date.toISOString()`, also `…T22:00:00.000Z` fuer Mitternacht Berlin.
    # Ungerechnet verglichen lag das Fenster um den UTC-Versatz daneben: Termine
    # nach 22:00 am letzten Tag der Ansicht fehlten und erschienen am Folgetag.
    if start is not None:
        start = als_wanduhr(start)
    if end is not None:
        end = als_wanduhr(end)

    base = db.query(Event)
    if calendar_id:
        base = base.filter(Event.calendar_id == calendar_id)
    if projekt:
        base = base.filter(Event.projekt.in_([s for s in projekt.split(",") if s]))

    # Ohne Fenster keine Recurrence-Expansion (sonst unbegrenzt): Basis-Events roh.
    if start is None or end is None:
        q = base
        if start:
            q = q.filter(Event.end >= start)
        if end:
            q = q.filter(Event.start <= end)
        return q.order_by(Event.start).all()

    # Mit Fenster: einmalige Events per DB filtern, wiederkehrende separat holen
    # (Basisstart kann vor dem Fenster liegen, recurst aber hinein) und expandieren.
    one_off = base.filter(
        Event.recurrence_rule.is_(None),
        Event.end >= start,
        Event.start <= end,
    ).all()
    recurring = base.filter(
        Event.recurrence_rule.isnot(None),
        Event.start <= end,
    ).all()
    return expand_events(one_off + recurring, start, end)


def _tag_nachplanen(db: Session, *tage) -> None:
    """Heimweg (und Arbeitsweg) der betroffenen Tage nachziehen, fail-soft.

    Der Termin ist dann schon gespeichert und committet: ein Fehler hier darf ihn
    nicht kosten. Ein Weg ist nie wichtiger als der Termin, zu dem er fuehrt.
    """
    for tag in {t for t in tage if t is not None}:
        try:
            tag_planen(db, tag)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Wege fuer %s nicht nachgeplant", tag)


def _mit_schluessel(db: Session, schluessel: str) -> Event | None:
    """Der schon angelegte Termin zu diesem Anlege-Auftrag (Scoping ueber get_db)."""
    return db.query(Event).filter(Event.anlege_schluessel == schluessel).first()


@router.post("", response_model=EventResponse, status_code=201)
def create_event(data: EventCreate, antwort: Response, db: Session = Depends(get_db)):
    """Termin anlegen.

    Derselbe ``anlege_schluessel`` ein zweites Mal (Antwort abgerissen, die
    Warteschlange der App schickt nochmal): der schon angelegte Termin, 200.
    """
    if data.anlege_schluessel and (schon := _mit_schluessel(db, data.anlege_schluessel)):
        antwort.status_code = 200
        return schon
    cal = db.query(Calendar).filter(Calendar.id == data.calendar_id).first()
    if not cal:
        raise HTTPException(status_code=404, detail="Calendar not found")
    _kalender_pruefen(data.calendar_id)
    event = Event(**data.model_dump())
    db.add(event)
    try:
        db.flush()          # braucht die id, bevor der Weg auf sie zeigen kann
    except IntegrityError:
        # Zwei gleiche Auftraege zugleich: der zweite trifft den Index.
        db.rollback()
        schon = data.anlege_schluessel and _mit_schluessel(db, data.anlege_schluessel)
        if not schon:
            raise
        antwort.status_code = 200
        return schon
    weg_aktualisieren(db, event)
    db.commit()
    db.refresh(event)
    _tag_nachplanen(db, event.start.date())
    db.refresh(event)
    check_conflicts_after_event_change(db, event)
    return event


def _resolve_base(event_id: str, db: Session) -> Event:
    """Akzeptiert Reihen-ID oder Instanz-ID ('{base}::{date}') und liefert das Basis-Event."""
    base_id = event_id.split("::", 1)[0]
    event = db.query(Event).filter(Event.id == base_id).first()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


@router.get("/vorschlaege")
def vorschlaege(
    art: str = Query("titel", pattern="^(titel|ort)$"),
    q: str = Query("", max_length=100),
    limit: int = Query(8, ge=1, le=20),
    db: Session = Depends(get_db),
):
    """Fruehere Titel bzw. Orte fuer das Anlegen eines Termins.

    ``titel``: je Titel (ohne Gross/Klein) das juengste Vorkommen mit Dauer, Ort,
    Kalender, Projekt und Erinnerung, damit ein Tipp den Termin vorbefuellt.
    ``ort``: benutzte Orte, die haeufigsten zuerst. Erzeugte Kalender (Wege,
    Feiertage, Geburtstage, Tagestypen) zaehlen nicht, sonst stuenden
    „Weg zu …" und Feiertage in der Liste.
    """
    term = q.strip().lower()
    basis = db.query(Event).filter(
        Event.calendar_id.notin_(GESPERRTE_KALENDER),
        Event.travel_for_event_id.is_(None),
        Event.owner_sub.isnot(None),
    )
    if art == "ort":
        spalte = func.lower(Event.location)
        abfrage = basis.with_entities(Event.location, func.count(Event.id), func.max(Event.start)).filter(
            Event.location.isnot(None), Event.location != "",
        )
        if term:
            abfrage = abfrage.filter(spalte.like(enthaelt(term), escape=ESCAPE))
        zeilen = (
            abfrage.group_by(spalte)
            .order_by(func.count(Event.id).desc(), func.max(Event.start).desc())
            .limit(limit)
            .all()
        )
        return {"orte": [ort.strip() for ort, _, _ in zeilen]}

    if term:
        basis = basis.filter(func.lower(Event.title).like(enthaelt(term), escape=ESCAPE))
    gesehen: set[str] = set()
    aus: list[dict] = []
    # Juengste zuerst; 500 Zeilen reichen, um auch bei Serien genug verschiedene
    # Titel zu finden, ohne den ganzen Bestand zu lesen.
    for e in basis.order_by(Event.start.desc()).limit(500):
        schluessel = e.title.strip().lower()
        if not schluessel or schluessel in gesehen:
            continue
        gesehen.add(schluessel)
        dauer = int((e.end - e.start).total_seconds() // 60) if e.start and e.end else None
        aus.append({
            "title": e.title.strip(),
            "dauer_min": dauer if dauer and dauer > 0 else None,
            "all_day": bool(e.all_day),
            "location": e.location or None,
            "calendar_id": e.calendar_id,
            "projekt": e.projekt or None,
            "reminder_minutes": e.reminder_minutes,
        })
        if len(aus) >= limit:
            break
    # Titel, die mit der Eingabe ANFANGEN, vor denen, die sie nur enthalten.
    if term:
        aus.sort(key=lambda v: not v["title"].lower().startswith(term))
    return {"titel": aus}


@router.get("/{event_id}", response_model=EventResponse)
def get_event(event_id: str, db: Session = Depends(get_db)):
    return _resolve_base(event_id, db)


@router.put("/{event_id}", response_model=EventResponse)
def update_event(event_id: str, data: EventUpdate, db: Session = Depends(get_db)):
    event = _resolve_base(event_id, db)
    _schreibschutz(event)
    if data.calendar_id is not None:
        # Sonst waere das Verschieben der Schleichweg in einen gesperrten Kalender:
        # anlegen im Termine-Kalender, dann per PUT in den Feiertagskalender ziehen.
        _kalender_pruefen(data.calendar_id)
    alter_tag = event.start.date()
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(event, key, value)
    weg_aktualisieren(db, event)
    db.commit()
    db.refresh(event)
    _tag_nachplanen(db, alter_tag, event.start.date())
    db.refresh(event)
    check_conflicts_after_event_change(db, event)
    return event


def _reschedule_around(db: Session, evt_start: datetime, evt_end: datetime) -> None:
    start_date = _ensure_aware(evt_start).date()
    end_date = (_ensure_aware(evt_end) - timedelta(seconds=1)).date()
    reschedule_week(db, start_date)
    if _week_start_from_date(end_date) != _week_start_from_date(start_date):
        reschedule_week(db, end_date)


@router.delete("/{event_id}", status_code=204)
def delete_event(event_id: str, db: Session = Depends(get_db)):
    """Löscht das gesamte Event bzw. die ganze Reihe (Basis-ID oder Instanz-ID)."""
    event = _resolve_base(event_id, db)
    _schreibschutz(event)
    evt_start, evt_end = event.start, event.end
    if event.owner_sub:
        korb.ablegen(db, Papierkorb, owner_sub=event.owner_sub, art="termin", alte_id=event.id,
                     titel=event.title, daten={"zeile": korb.zeile_als_dict(event)})
    # Erst der Weg, dann der Termin: sonst bliebe ein „Weg zu X" stehen, dessen
    # Ziel es nicht mehr gibt, und niemand fuehle sich dafuer zustaendig.
    weg_entfernen(db, event.id)
    db.delete(event)
    db.commit()
    _tag_nachplanen(db, evt_start.date())
    _reschedule_around(db, evt_start, evt_end)


@router.delete("/{event_id}/instances/{occ_date}", status_code=204)
def delete_event_instance(event_id: str, occ_date: str, db: Session = Depends(get_db)):
    """'Nur dieser Termin': Einzelinstanz per EXDATE aus der Reihe nehmen."""
    event = _resolve_base(event_id, db)
    _schreibschutz(event)
    if not event.recurrence_rule:
        raise HTTPException(status_code=400, detail="Event is not recurring")
    try:
        day = datetime.fromisoformat(occ_date[:10]).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid occurrence date")
    if event.owner_sub:
        korb.ablegen(db, Papierkorb, owner_sub=event.owner_sub, art="ausnahme", alte_id=event.id,
                     titel=f"{event.title} (am {day.strftime('%d.%m.%Y')})",
                     daten={"event_id": event.id, "tag": day.isoformat(), "vorher": event.recurrence_exdates})
    event.recurrence_exdates = add_exdate(event.recurrence_exdates, day.isoformat())
    db.commit()


@router.post("/{event_id}/truncate", status_code=204)
def truncate_series(event_id: str, occ_date: str = Query(...), db: Session = Depends(get_db)):
    """'Diese und folgende': Reihe per UNTIL vor der Instanz abschneiden."""
    event = _resolve_base(event_id, db)
    _schreibschutz(event)
    if not event.recurrence_rule:
        raise HTTPException(status_code=400, detail="Event is not recurring")
    try:
        day = datetime.fromisoformat(occ_date[:10]).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid occurrence date")
    # UNTIL eine Sekunde vor der abzuschneidenden Instanz → sie und alle späteren
    # entfallen. Gerechnet wird in Wanduhrzeit (event.start liegt bereits so vor),
    # damit UNTIL und die Serienstarts derselben Zeitrechnung folgen.
    until = als_wanduhr(event.start).replace(
        year=day.year, month=day.month, day=day.day
    ) - timedelta(seconds=1)
    if event.owner_sub:
        korb.ablegen(db, Papierkorb, owner_sub=event.owner_sub, art="abschnitt", alte_id=event.id,
                     titel=f"{event.title} (ab {day.strftime('%d.%m.%Y')})",
                     daten={"event_id": event.id, "tag": day.isoformat(), "vorher": event.recurrence_rule})
    event.recurrence_rule = set_until(event.recurrence_rule, until)
    db.commit()
