"""Schlafplan: wann aufstehen, wann ins Bett, ab wann Bettvorbereitung.

Vorgabe 2026-11-08.

Die Rechnung je Tag:

    los       = fruehester fester Termin des Tages, als Abfahrt
    aufstehen = los - MORGEN_MINUTEN
    bett(D)   = aufstehen(D+1) - SCHLAF_MINUTEN
    vorbereiten(D) = bett(D) - VORBEREITUNG_MINUTEN

**Die Bettzeit eines Abends haengt am NAECHSTEN Morgen**, nicht am
Tagestyp des laufenden Tages. Vorher stand sie in `sleep_schedule` je Tagestyp:
ein Sonntag vor einem Arbeitstag ging als `wochenende` mit Bett 0:00 durch, und
der Planer legte Gewohnheiten bis 22:00.

Was ein fester Termin ist:

- ein berechneter Hinweg (`wege.py`): seine Abfahrt ist `los`;
- Arbeit und Schule (Tagestyp-Ereignis), ohne eigenen Weg mit
  ANFAHRT_ERSATZ_MINUTEN Vorlauf;
- ein Termin ohne `activity_type`: mit Ort ohne berechneten Weg ebenfalls mit
  Vorlauf, ohne Ort ab Beginn. Aktivitaeten (Lernen, Sport, Filmabend) sind
  verschiebbar und bestimmen keinen Wecker, ebenso Gewohnheits-Sitzungen.

Ohne festen Termin gilt die Aufstehzeit des Tagestyps aus `sleep_schedule`.
Mit Termin wird nie spaeter als SPAETESTES_AUFSTEHEN gerechnet: ein Termin um
14 Uhr ist kein Grund, bis 12:30 zu schlafen.

Diese Datei LIEST nur. Sie schreibt keine Ereignisse; `events` traegt die
Tagestypen, an denen die Weckkette haengt (vgl. Tagesdecke).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from backend.system_calendars import (
    DAYTYPE_CALENDARS,
    FEIERTAG_CALENDAR_ID,
    GEBURTSTAGE_CALENDAR_ID,
    WEGE_CALENDAR_ID,
)

SCHLAF_MINUTEN = 8 * 60
MORGEN_MINUTEN = 60
VORBEREITUNG_MINUTEN = 30
ANFAHRT_ERSATZ_MINUTEN = 30
SPAETESTES_AUFSTEHEN = time(8, 0)
GLEICHZEITIG_MINUTEN = 15

_ARBEIT_SCHULE = {DAYTYPE_CALENDARS["arbeit"], DAYTYPE_CALENDARS["schule"]}
_KEIN_TERMIN = {
    DAYTYPE_CALENDARS["urlaub"],
    DAYTYPE_CALENDARS["krank"],
    FEIERTAG_CALENDAR_ID,
    GEBURTSTAGE_CALENDAR_ID,
}


@dataclass(frozen=True)
class Eintrag:
    """Was die Rechnung von einem Termin braucht, egal ob ORM-Zeile oder Instanz."""
    id: str
    start: datetime
    kalender: str
    all_day: bool = False
    art: str | None = None
    ort: str | None = None
    weg_fuer: str | None = None
    weg_art: str | None = None
    ende: datetime | None = None


@dataclass(frozen=True)
class Morgen:
    aufstehen: datetime
    los: datetime | None
    grund: str | None


def _wanduhr(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


def _abfahrten(eintraege: list[Eintrag], tag: date,
               des_tages: list[Eintrag] | None = None) -> list[tuple[datetime, Eintrag]]:
    """[des_tages]: die Eintraege genau dieses Tages, falls schon sortiert (`_nach_tag`)."""
    tag_eintraege = [e for e in (des_tages if des_tages is not None else eintraege)
                     if not e.all_day and _wanduhr(e.start).date() == tag]
    mit_weg = {e.weg_fuer for e in tag_eintraege
               if e.kalender == WEGE_CALENDAR_ID and e.weg_fuer and e.weg_art != "heim"}
    # Beginn der Termine, zu denen ein Weg berechnet ist. Ein Arbeits- oder
    # Schultag, der (fast) gleichzeitig beginnt, ist derselbe Gang: am Pruefungstag
    # traegt der Tagestyp „Schule“ nur den Wecker, der echte Weg gehoert zur Pruefung.
    weg_ziele = [_wanduhr(e.start) for e in tag_eintraege if e.id in mit_weg]
    los = []
    for e in tag_eintraege:
        start = _wanduhr(e.start)
        if e.kalender == WEGE_CALENDAR_ID:
            if e.weg_fuer and e.weg_art != "heim":
                los.append((start, e))
            continue
        if e.kalender in _KEIN_TERMIN or e.art:
            continue
        if e.id in mit_weg:
            # Der Weg steht schon in der Liste und traegt die echte Abfahrt.
            continue
        if e.kalender in _ARBEIT_SCHULE and any(
                abs((ziel - start).total_seconds()) <= GLEICHZEITIG_MINUTEN * 60 for ziel in weg_ziele):
            continue
        if e.kalender in _ARBEIT_SCHULE or e.ort:
            los.append((start - timedelta(minutes=ANFAHRT_ERSATZ_MINUTEN), e))
        else:
            los.append((start, e))
    return los


def morgen_aus(eintraege: list[Eintrag], tag: date, tagestyp: str,
               des_tages: list[Eintrag] | None = None) -> Morgen:
    """Aufstehzeit eines Tages aus seinen Eintraegen (rein, ohne Datenbank)."""
    from backend.sleep_schedule import get_schedule

    los = _abfahrten(eintraege, tag, des_tages)
    if not los:
        h, m = get_schedule(tagestyp)["wake"]
        return Morgen(datetime.combine(tag, time(h, m)), None, None)
    zeit, eintrag = min(los, key=lambda x: x[0])
    aufstehen = zeit - timedelta(minutes=MORGEN_MINUTEN)
    spaetestens = datetime.combine(tag, SPAETESTES_AUFSTEHEN)
    if aufstehen >= spaetestens:
        # Ein Termin am Nachmittag bestimmt den Morgen nicht. Als Grund stuende
        # sonst „18:00 Tasche packen“ neben einer Aufstehzeit von 08:00.
        h, m = get_schedule(tagestyp)["wake"]
        return Morgen(min(datetime.combine(tag, time(h, m)), spaetestens), None, None)
    return Morgen(aufstehen, zeit, _grund(eintrag, eintraege))


def _grund(eintrag: Eintrag, eintraege: list[Eintrag]) -> str:
    T = DAYTYPE_CALENDARS
    ziel = eintrag
    if eintrag.kalender == WEGE_CALENDAR_ID:
        ziel = next((e for e in eintraege if e.id == eintrag.weg_fuer), eintrag)
    namen = {T["arbeit"]: "Arbeit", T["schule"]: "Schule"}
    titel = namen.get(ziel.kalender) or getattr(ziel, "titel", None) or "Termin"
    return f"{_wanduhr(ziel.start):%H:%M} {titel}"


def _nach_tag(eintraege: list[Eintrag]) -> dict[date, list[Eintrag]]:
    """Eintraege je Kalendertag ihres Beginns.

    Seit 2026-11-21 (tests/test_ladezeit.py): ohne diese Sortierung lief
    `_abfahrten` fuer jeden Tag des Bereichs ueber ALLE Eintraege des Bereichs,
    beim App-Start 95 Tage mal einige hundert Termine, und das war rund die
    Haelfte der Zeit des Bootstraps.
    """
    tage: dict[date, list[Eintrag]] = {}
    for e in eintraege:
        tage.setdefault(_wanduhr(e.start).date(), []).append(e)
    return tage


def _eintraege_aus_db(db: Session, von: date, bis: date) -> list[Eintrag]:
    """Alle Termine von `von` bis einschliesslich `bis`, Serien expandiert."""
    from backend.models import Event
    from backend.recurrence import expand_events
    from backend.scheduler import BERLIN

    beginn = datetime.combine(von, time.min)
    ende = datetime.combine(bis + timedelta(days=1), time.min)
    einzelne = (db.query(Event)
                .filter(Event.recurrence_rule.is_(None), Event.all_day == False,  # noqa: E712
                        Event.start >= beginn, Event.start < ende)
                .all())
    serien = db.query(Event).filter(Event.recurrence_rule.isnot(None), Event.start < ende).all()
    instanzen = expand_events(einzelne + serien,
                              beginn.replace(tzinfo=BERLIN), ende.replace(tzinfo=BERLIN))
    return [aus_instanz(i) for i in instanzen]


def aus_instanz(i: dict) -> "_EintragMitTitel":
    """Aus einer expandierten Instanz (`recurrence.expand_events`)."""
    start = i["start"]
    if isinstance(start, str):
        start = datetime.fromisoformat(start)
    return _EintragMitTitel(
        id=str(i.get("id", "")).split("::")[0],
        start=start,
        kalender=i.get("calendar_id") or "",
        all_day=bool(i.get("all_day")),
        art=i.get("activity_type"),
        ort=i.get("location"),
        weg_fuer=i.get("travel_for_event_id"),
        weg_art=i.get("travel_kind"),
        ende=datetime.fromisoformat(i["end"]) if isinstance(i.get("end"), str) else i.get("end"),
        titel=i.get("title"),
    )


@dataclass(frozen=True)
class _EintragMitTitel(Eintrag):
    titel: str | None = None


RHYTHMUS_SPANNE_TAGE = 7
SOZIALER_JETLAG_MINUTEN = 60
SCHLAF_SCHLUESSEL = "schlaf_minuten"


def schlaf_minuten(db: Session) -> int:
    """Schlafdauer des Mandanten (Regler im Zeitbudget), 6 bis 10 h, Vorgabe 8 h."""
    from backend.mandant_einstellungen import wert_lesen
    from backend.tenant import _session_sub

    probe = db.info.get("_schlaf_probe")
    if probe is not None:
        # Zeitbudget-Vorschau: Reglerwert gilt nur fuer diese Rechnung.
        return max(360, min(600, int(probe)))
    try:
        wert = wert_lesen(db, _session_sub(db), SCHLAF_SCHLUESSEL)
        return max(360, min(600, int(wert))) if wert else SCHLAF_MINUTEN
    except Exception:
        return SCHLAF_MINUTEN


def _rhythmus(morgen: dict, typen: dict, tag: date) -> datetime | None:
    """Mittlere Aufstehzeit der Arbeits-/Schultage um `tag` herum (Median, +-7 Tage)."""
    zeiten = sorted(
        m.aufstehen.hour * 60 + m.aufstehen.minute
        for d, m in morgen.items()
        if abs((d - tag).days) <= RHYTHMUS_SPANNE_TAGE and m.grund and typen.get(d) in ("arbeit", "schule")
    )
    if not zeiten:
        return None
    mitte = zeiten[len(zeiten) // 2]
    return datetime.combine(tag, time(mitte // 60, mitte % 60))


def schlafplan_bereich(db: Session, von: date, tage: int,
                       eintraege: list[Eintrag] | None = None) -> list[dict]:
    """Je Tag Aufstehen, Bett und Vorbereitung, in EINER Abfrage fuer den Bereich.

    Freie Tage (ohne festen Termin) richten sich nach dem Rhythmus der Woche:
    hoechstens SOZIALER_JETLAG_MINUTEN spaeter als der Median der Arbeits- und
    Schultage ringsum (Owner-Wahl 08.11. statt fest 08:00). Dafuer rechnet der
    Bereich je RHYTHMUS_SPANNE_TAGE Tage davor und danach mit.
    """
    from backend.routers.daytype import _daytypes_display_bereich

    rand = RHYTHMUS_SPANNE_TAGE
    start = von - timedelta(days=rand)
    bis = von + timedelta(days=tage + rand)
    if eintraege is None:
        eintraege = _eintraege_aus_db(db, start, bis)
    else:
        mitte_ende = von + timedelta(days=tage)
        eintraege = (list(eintraege)
                     + [e for e in _eintraege_aus_db(db, start, von - timedelta(days=1))
                        if _wanduhr(e.start).date() < von]
                     + [e for e in _eintraege_aus_db(db, mitte_ende + timedelta(days=1), bis)
                        if _wanduhr(e.start).date() > mitte_ende])
    anzahl = (bis - start).days + 1
    typen = _daytypes_display_bereich(db, start, anzahl)
    je_tag = _nach_tag(eintraege)
    morgen = {start + timedelta(days=i): morgen_aus(eintraege, start + timedelta(days=i),
                                                     typen[start + timedelta(days=i)],
                                                     je_tag.get(start + timedelta(days=i), []))
              for i in range(anzahl)}
    for d, m in list(morgen.items()):
        if m.grund is None:
            r = _rhythmus(morgen, typen, d)
            if r is not None:
                spaet = r + timedelta(minutes=SOZIALER_JETLAG_MINUTEN)
                if spaet < m.aufstehen:
                    morgen[d] = Morgen(spaet, None, None)
    schlaf = schlaf_minuten(db)
    plan = []
    for i in range(tage):
        tag = von + timedelta(days=i)
        folge = morgen[tag + timedelta(days=1)]
        bett = folge.aufstehen - timedelta(minutes=schlaf)
        plan.append({
            "datum": tag.isoformat(),
            "aufstehen": morgen[tag].aufstehen.strftime("%H:%M"),
            "los": morgen[tag].los.strftime("%H:%M") if morgen[tag].los else None,
            "grund": morgen[tag].grund,
            "bett": bett.isoformat(timespec="minutes"),
            "vorbereiten": (bett - timedelta(minutes=VORBEREITUNG_MINUTEN)).isoformat(timespec="minutes"),
            "morgen_grund": folge.grund,
            "morgen_aufstehen": folge.aufstehen.strftime("%H:%M"),
            "schlaf_minuten": schlaf,
        })
    return plan


def tag(db: Session, d: date) -> dict:
    """Der Schlafplan eines Tages (Cache je Session, der Planer fragt oft)."""
    cache = db.info.setdefault("_schlafplan", {})
    if d not in cache:
        cache[d] = schlafplan_bereich(db, d, 1)[0]
    return cache[d]


def cache_leeren(db: Session) -> None:
    db.info.pop("_schlafplan", None)


def abendgrenze(db: Session, d: date) -> str:
    """Bis wann an `d` noch geplant werden darf, als HH:MM fuer die Habit-Fenster.

    Liegt die Vorbereitung nach Mitternacht, gilt 23:59: ein Fenster endet am Tag.
    """
    vorbereiten = datetime.fromisoformat(tag(db, d)["vorbereiten"])
    if vorbereiten.date() > d:
        return "23:59"
    return vorbereiten.strftime("%H:%M")
