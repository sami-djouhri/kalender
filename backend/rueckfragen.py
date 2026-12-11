"""Rueckfragen: hat die geplante Gewohnheit stattgefunden, obwohl nichts sie gemessen hat?

Auftrag 04.12.: Bloecke laufen parallel (Sport mit Fitness-App, Spiel am
Laptop mit YouTube, Browser beim Lernen); nur zwei exklusive Taetigkeiten
widersprechen sich (Schach und Buch). Der Kalender soll mit einer
Wahrscheinlichkeit entscheiden und hoechstens ein, zwei Mal beim Oeffnen der App
nachfragen. Gewaehlt im Menue: nur die letzten 48 Stunden, nur Fenster mit Plan,
nur bei 20 bis 80 Prozent, hoechstens zwei Fragen je Abruf.

Wie geschaetzt wird (regelbasiert, kein Modell)
-----------------------------------------------
Fuer jede vergangene, nicht abgehakte Sitzung:

* **Basis** aus frueheren Antworten zu diesem Ziel: (ja + halbe teils + 1) /
  (Antworten + 2). Ohne Antworten 0,5, denn der Plan allein ist kaum belegt
  (gemessen 04.12.: 0 von 54 Sitzungen der letzten 30 Tage abgehakt). Die
  Antworten sind die erste Wahrheit, an der sich die Schaetzung ausrichtet.
* **Stoerung**: was in dem Fenster sonst gemessen wurde, gewichtet nach
  Aufmerksamkeit (`gewicht`). Video, Spiele und Homelab-Arbeit am Handy sind
  exklusiv, soziale Apps und Nachrichten halb, Musik und Karten nebenbei,
  Werkzeuge beim Lernen gar nicht. Eine Messung eines ANDEREN Ziels (Schach-Melder
  waehrend Lesen) ist exklusiv. Dazu ein Zuschlag, wenn das Handy zerstueckelt
  genutzt wurde (viele Wechsel je Stunde).
* **Bildschirm aus** spricht leicht fuer das Geplante: ein Buch liest man nicht
  am Handy.

p = Basis x (1 - Stoerung) x (0,7 + 0,3 x Anteil Bildschirm aus)

Gefragt wird nur zwischen `UNTEN` und `OBEN`. Darueber und darunter wird
NICHTS geschrieben: die Autoerledigung ist seit 2026-11-07 abgeschafft, und eine
Schaetzung, die still Haken setzt, waere genau das wieder. Was ueber 80 % liegt,
bleibt offen und abhakbar wie bisher.

Hat das Ziel im Fenster schon eigene Messung oder einen Haken (Melder, Timer,
zugeordnete App), wird nicht gefragt: die Messung hat geantwortet.

Die Antwort steht in `ZeitRueckfrage`, nie in `ZeitIst.bestaetigt` (jede
Handy-Synchronisation ueberschreibt jene Spalte). Ihre Wirkung laeuft ueber die
vorhandenen Wege: ja und teils sind ein Haken auf der Sitzung
(`handzeit.abhaken`), nein setzt sie auf verpasst.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from backend import handzeit
from backend.models import Habit, HabitQuelle, HabitSession, ZeitIst, ZeitRueckfrage
from backend.wochenbilanz import ZAEHLENDE_STAENDE, getan_minuten
from backend.zeit_ingest import IngestFehler
from backend.zeitschnitt import vereinigen

FENSTER_STUNDEN = 48
UNTEN = 0.2
OBEN = 0.8
HOECHSTENS = 2
MINDEST_FENSTER_MINUTEN = 15
# Ab so vielen Handy-Abschnitten je Stunde gilt die Aufmerksamkeit als zerstueckelt.
ZERSTUECKELT_JE_STUNDE = 15
ZERSTUECKELT_ZUSCHLAG = 0.1
ANTWORTEN = ("ja", "teils", "nein", "unklar")
OFFENE_STAENDE = ("pending", "accepted", "missed")

# Aufmerksamkeit je Handy-Kategorie: 1 exklusiv, 0,5 lenkt ab, 0 nebenbei.
_HANDY_GEWICHT = {
    "spiel": 1.0, "video": 1.0, "homelab": 1.0,
    "social": 0.5, "news": 0.5, "bild": 0.5, "sonstige": 0.5,
    "produktiv": 0.5,
    "audio": 0.0, "karten": 0.0,
}


def _kategorie(zeile: ZeitIst) -> str:
    """Die Aufmerksamkeitsklasse einer Handy-Zeile aus Kennung oder Art.

    Benannte Apps kommen mit Paketnamen; fuer sie spricht nur die Art, die der
    Owner beim Benennen gewaehlt hat.
    """
    kennung = zeile.taetigkeit or ""
    if kennung.startswith("kategorie:"):
        return kennung.split(":", 1)[1]
    if kennung == "homelab":
        return "homelab"
    return {"spiel": "spiel", "lernen": "produktiv", "fix": "produktiv"}.get(zeile.art, "sonstige")


def gewicht(habit_kategorie: str, handy_kategorie: str) -> float:
    """Wie sehr eine Handy-Nutzung gegen das geplante Ziel spricht.

    Sport vertraegt fast alles (Fitness-App, Musik, ein Trainingsvideo), nur
    Spielen und Homelab-Arbeit nicht. Beim Lernen sind Werkzeuge (Browser, Chat,
    Wörterbuch) Teil der Arbeit.
    """
    if habit_kategorie == "sport":
        return 1.0 if handy_kategorie in ("spiel", "homelab") else 0.0
    if habit_kategorie == "lernen" and handy_kategorie == "produktiv":
        return 0.0
    return _HANDY_GEWICHT.get(handy_kategorie, 0.5)


def _ohne_zone(t: datetime) -> datetime:
    return t.replace(tzinfo=None) if t.tzinfo else t


def _minuten(intervalle) -> float:
    return sum((e - s).total_seconds() for s, e in vereinigen(intervalle)) / 60


def basis(db: Session, habit_id: str) -> float:
    """Wie oft dieses Ziel laut frueheren Antworten stattfand (Laplace-geglaettet)."""
    werte = {"ja": 1.0, "teils": 0.5, "nein": 0.0}
    antworten = [werte[r.antwort] for r in
                 db.query(ZeitRueckfrage).filter(ZeitRueckfrage.habit_id == habit_id).all()
                 if r.antwort in werte]
    return (sum(antworten) + 1) / (len(antworten) + 2)


def einschaetzen(db: Session, sitzung: HabitSession, habit: Habit, zeilen, ziel_je_quelle) -> dict | None:
    """Schaetzung fuer eine Sitzung, oder `None`, wenn die Messung schon spricht."""
    von, bis = _ohne_zone(sitzung.start), _ohne_zone(sitzung.end)
    fenster = (bis - von).total_seconds() / 60
    if fenster < MINDEST_FENSTER_MINUTEN:
        return None
    if getan_minuten(db, habit.id, von, bis) * 2 >= fenster:
        return None

    def im_fenster(z):
        s, e = max(_ohne_zone(z.start), von), min(_ohne_zone(z.end), bis)
        return (s, e) if e > s else None

    handy_an: list = []
    abschnitte = 0
    stoerer: dict[str, dict] = {}
    for z in zeilen:
        spanne = im_fenster(z)
        if spanne is None:
            continue
        ziel = ziel_je_quelle.get((z.quelle, z.taetigkeit or ""))
        if ziel == habit.id:
            continue  # eigene Messung: Bestaetigung, kein Widerspruch
        if z.quelle == "handy":
            handy_an.append(spanne)
            abschnitte += 1
            g = gewicht(habit.category, _kategorie(z))
        else:
            # Ein Melder oder Timer fuer etwas anderes: dort war die Aufmerksamkeit.
            g = 1.0
        if g <= 0:
            continue
        name = z.titel or z.taetigkeit or "Anderes"
        eintrag = stoerer.setdefault(name, {"titel": name, "gewicht": g, "spannen": []})
        eintrag["spannen"].append(spanne)

    for e in stoerer.values():
        e["minuten"] = _minuten(e.pop("spannen"))
    stoerung = min(1.0, sum(e["gewicht"] * e["minuten"] for e in stoerer.values()) / fenster)
    an_minuten = _minuten(handy_an)
    zerstueckelt = abschnitte / (fenster / 60) >= ZERSTUECKELT_JE_STUNDE
    gesamt = min(1.0, stoerung + (ZERSTUECKELT_ZUSCHLAG if zerstueckelt else 0.0))
    aus = 1 - min(1.0, an_minuten / fenster)
    b = basis(db, habit.id)
    p = b * (1 - gesamt) * (0.7 + 0.3 * aus)

    liste = sorted(stoerer.values(), key=lambda e: -e["minuten"])
    if an_minuten < 1:
        grund = "Handy war aus"
    else:
        grund = f"Handy {int(round(an_minuten))} min an"
        wichtig = [e for e in liste if e["minuten"] >= 1][:2]
        if wichtig:
            grund += ", davon " + ", ".join(f"{e['titel']} {int(round(e['minuten']))} min" for e in wichtig)
    if zerstueckelt:
        grund += ", oft gewechselt"
    return {
        "session_id": sitzung.id,
        "habit_id": habit.id,
        "habit_name": habit.name,
        "start": von.isoformat(timespec="minutes"),
        "ende": bis.isoformat(timespec="minutes"),
        "minuten": int(fenster),
        "wahrscheinlichkeit": round(p, 2),
        "grund": grund,
        "stoerer": [{"titel": e["titel"], "minuten": int(round(e["minuten"]))} for e in liste[:3]],
        "vorschlag_minuten": max(5, min(int(fenster), int(round(fenster * (1 - stoerung))))),
    }


def schaetzung_fuer(db: Session, sitzung: HabitSession) -> dict | None:
    """Die Schaetzung fuer EINE Sitzung aus den Handy-Zeilen ihres Fensters.

    Fuer den Konflikt-Loeser (Weg „verpasst“): `None`, wenn die Messung schon
    spricht oder die Gewohnheit fehlt; sonst dieselbe Form wie in `offene`.
    """
    if sitzung.habit is None:
        return None
    von, bis = _ohne_zone(sitzung.start), _ohne_zone(sitzung.end)
    zeilen = (
        db.query(ZeitIst)
        .filter(
            ZeitIst.date >= (von - timedelta(days=1)).date(),
            ZeitIst.date <= bis.date(),
            ZeitIst.bestaetigt.in_(ZAEHLENDE_STAENDE),
        )
        .all()
    )
    return einschaetzen(db, sitzung, sitzung.habit, zeilen, _ziel_je_quelle(db))


def _ziel_je_quelle(db: Session) -> dict:
    return {(q.dienst, q.kennung): q.habit_id for q in db.query(HabitQuelle).all()}


def offene(db: Session, jetzt: datetime | None = None, alle: bool = False) -> list[dict]:
    """Die Fragen, die jetzt gestellt werden: unsicher, unbeantwortet, juengste zuerst.

    `alle` liefert jede Schaetzung im Fenster, auch die sicheren (zum Nachrechnen).
    """
    jetzt = _ohne_zone(jetzt or handzeit.jetzt())
    ab = jetzt - timedelta(hours=FENSTER_STUNDEN)
    beantwortet = {r.session_id for r in db.query(ZeitRueckfrage.session_id).all()}
    sitzungen = [
        s for s in db.query(HabitSession).filter(HabitSession.status.in_(OFFENE_STAENDE)).all()
        if ab <= _ohne_zone(s.end) <= jetzt and s.id not in beantwortet
    ]
    if not sitzungen:
        return []
    erster = min(_ohne_zone(s.start) for s in sitzungen)
    zeilen = (
        db.query(ZeitIst)
        .filter(
            ZeitIst.date >= (erster - timedelta(days=1)).date(),
            ZeitIst.date <= jetzt.date(),
            ZeitIst.bestaetigt.in_(ZAEHLENDE_STAENDE),
        )
        .all()
    )
    ziel = _ziel_je_quelle(db)
    fragen = []
    for s in sitzungen:
        if s.habit is None or not s.habit.active:
            continue
        f = einschaetzen(db, s, s.habit, zeilen, ziel)
        if f is None:
            continue
        if alle or UNTEN <= f["wahrscheinlichkeit"] <= OBEN:
            fragen.append(f)
    # Am unsichersten zuerst, bei Gleichstand das juengste Fenster: daran erinnert
    # man sich noch.
    fragen.sort(key=lambda f: f["start"], reverse=True)
    fragen.sort(key=lambda f: round(abs(f["wahrscheinlichkeit"] - 0.5), 1))
    return fragen if alle else fragen[:HOECHSTENS]


def beantworten(db: Session, session_id: str, antwort: str, minuten: int | None = None,
                jetzt: datetime | None = None) -> dict:
    """Die Antwort festhalten und wirken lassen (Haken oder verpasst)."""
    if antwort not in ANTWORTEN:
        raise IngestFehler(f"Antwort muss eine von {', '.join(ANTWORTEN)} sein")
    sitzung = db.query(HabitSession).filter(HabitSession.id == session_id).first()
    if sitzung is None or sitzung.habit is None:
        raise LookupError("Sitzung nicht gefunden")
    if db.query(ZeitRueckfrage).filter(ZeitRueckfrage.session_id == session_id).first():
        raise ValueError("Schon beantwortet")
    jetzt = _ohne_zone(jetzt or handzeit.jetzt())
    von, bis = _ohne_zone(sitzung.start), _ohne_zone(sitzung.end)
    if bis > jetzt:
        raise IngestFehler("Das Fenster ist noch nicht vorbei")
    habit = sitzung.habit
    schaetzung = einschaetzen(
        db, sitzung, habit,
        db.query(ZeitIst).filter(
            ZeitIst.date >= (von - timedelta(days=1)).date(), ZeitIst.date <= bis.date(),
            ZeitIst.bestaetigt.in_(ZAEHLENDE_STAENDE)).all(),
        _ziel_je_quelle(db),
    )
    fenster = int((bis - von).total_seconds() // 60)
    if antwort == "ja":
        minuten = fenster
    elif antwort == "teils":
        vorschlag = schaetzung["vorschlag_minuten"] if schaetzung else fenster // 2
        minuten = int(minuten or vorschlag)
        if not 1 <= minuten <= fenster:
            raise IngestFehler(f"'minuten' muss zwischen 1 und {fenster} liegen")
    else:
        minuten = None
    db.add(ZeitRueckfrage(
        session_id=sitzung.id, habit_id=habit.id, antwort=antwort, minuten=minuten,
        wahrscheinlichkeit=schaetzung["wahrscheinlichkeit"] if schaetzung else 1.0,
    ))
    db.flush()
    if minuten:
        handzeit.abhaken(
            db, titel=habit.name, start=von, ende=von + timedelta(minutes=minuten),
            bezug_typ="session", bezug_id=sitzung.id,
        )
    else:
        if antwort == "nein" and sitzung.status in ("pending", "accepted"):
            sitzung.status = "missed"
        db.commit()
    return {"antwort": antwort, "minuten": minuten}
