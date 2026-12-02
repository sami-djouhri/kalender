"""Wohin die Zeit geht: eine Woche gegen die Vorwoche, geplant gegen getan.

Zweiter Zweck der Zeitmessung neben dem Beleg fuers Wochenziel (Owner 2026-10-25:
nicht nur ob das Ziel erreicht wurde, sondern was beim Planen hilft). Das Modul
rechnet nur und schreibt nichts.

Zwei Blicke auf dieselbe Woche:

* **Arten**: alle zaehlenden Messungen (`wochenbilanz.ZAEHLENDE_STAENDE`),
  zugeschnitten wie in der Bilanz, gruppiert nach `ZeitIst.art` und darunter
  nach Taetigkeit. Die Taetigkeit heisst wie das Wochenziel, an dem ihre Quelle
  haengt; ohne Ziel wie ihr Titel, sonst wie die Quelle.
* **Ziele**: je aktivem Wochenziel das Soll, was der Planer gelegt hat, was davon
  vorbei und nicht getan ist, und was getan wurde (`wochenbilanz.getan_minuten`,
  also gemessen und abgehakt ohne Doppelzaehlung).

Gemessen wird gegen dieselben Funktionen wie Bilanz und Planer. Eine eigene
Zaehlung hier waere eine dritte Antwort auf die Frage „wie viel war es".
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from backend.models import Habit, HabitQuelle, HabitSession, ZeitIst
from backend.tagesdecke import ARTEN
from backend.wochenbilanz import ZAEHLENDE_STAENDE, getan_minuten
from backend.zeitschnitt import zuschneiden

# Was der Planer gelegt hat und nicht verworfen wurde.
GEPLANTE_STAENDE = ("pending", "accepted", "completed", "missed")


def _iso(d: date) -> str:
    j, w, _ = d.isocalendar()
    return f"{j}-W{w:02d}"


def _ohne_zone(t: datetime) -> datetime:
    return t.replace(tzinfo=None) if t.tzinfo else t


def _namen(db: Session) -> dict[tuple[str, str], str]:
    """(dienst, kennung) -> Name des Wochenziels, an dem die Quelle haengt."""
    habits = {h.id: h.name for h in db.query(Habit).all()}
    return {(q.dienst, q.kennung or ""): habits[q.habit_id]
            for q in db.query(HabitQuelle).all() if q.habit_id in habits}


def _arten(db: Session, von: date, bis: date, namen: dict) -> dict[str, dict[str, int]]:
    """art -> {taetigkeit: minuten} fuer [von, bis]."""
    zeilen = (db.query(ZeitIst)
              .filter(ZeitIst.date >= von, ZeitIst.date <= bis,
                      ZeitIst.bestaetigt.in_(ZAEHLENDE_STAENDE))
              .all())
    titel = {}
    for z in zeilen:
        titel.setdefault((z.quelle, z.taetigkeit or ""), z.titel)
    ergebnis: dict[str, dict[str, int]] = {}
    for s in zuschneiden(zeilen):
        schluessel = (s.quelle, s.taetigkeit or "")
        name = namen.get(schluessel) or titel.get(schluessel) or s.quelle
        zeile = ergebnis.setdefault(s.art, {})
        zeile[name] = zeile.get(name, 0) + s.minuten
    return ergebnis


def _ziel(db: Session, habit: Habit, von: date, jetzt: datetime) -> dict:
    beginn = datetime.combine(von, datetime.min.time())
    ende = beginn + timedelta(days=7)
    sitzungen = (db.query(HabitSession)
                 .filter(HabitSession.habit_id == habit.id, HabitSession.week_iso == _iso(von),
                         HabitSession.status.in_(GEPLANTE_STAENDE))
                 .all())

    def dauer(s):
        return (_ohne_zone(s.end) - _ohne_zone(s.start)).total_seconds() / 60

    geplant = sum(dauer(s) for s in sitzungen)
    liegen_geblieben = sum(dauer(s) for s in sitzungen
                           if s.status in ("pending", "missed") and _ohne_zone(s.end) <= jetzt)
    vorwoche = getan_minuten(db, habit.id, beginn - timedelta(days=7), beginn)
    return {
        "habit_id": habit.id,
        "name": habit.name,
        "farbe": habit.color,
        "art": habit.category,
        "ziel_minuten": round(habit.target_hours_per_week * 60),
        "geplant_minuten": round(geplant),
        "liegen_geblieben_minuten": round(liegen_geblieben),
        "getan_minuten": round(getan_minuten(db, habit.id, beginn, ende)),
        "vorwoche_getan_minuten": round(vorwoche),
    }


def woche(db: Session, woche_start: date, jetzt: datetime) -> dict:
    """Die Statistik einer Woche (Montag `woche_start`), `jetzt` als Wanduhr."""
    jetzt = _ohne_zone(jetzt)
    namen = _namen(db)
    diese = _arten(db, woche_start, woche_start + timedelta(days=6), namen)
    vorige = _arten(db, woche_start - timedelta(days=7), woche_start - timedelta(days=1), namen)

    arten = []
    for art in sorted(set(diese) | set(vorige)):
        jetzt_t, vor_t = diese.get(art, {}), vorige.get(art, {})
        taetigkeiten = [{"name": n, "minuten": jetzt_t.get(n, 0), "vorwoche_minuten": vor_t.get(n, 0)}
                        for n in set(jetzt_t) | set(vor_t)]
        taetigkeiten.sort(key=lambda t: (-t["minuten"], -t["vorwoche_minuten"], t["name"]))
        arten.append({"art": art, "name": ARTEN.get(art, art),
                      "minuten": sum(jetzt_t.values()), "vorwoche_minuten": sum(vor_t.values()),
                      "taetigkeiten": taetigkeiten})
    arten.sort(key=lambda a: (-a["minuten"], -a["vorwoche_minuten"], a["name"]))

    habits = db.query(Habit).filter(Habit.active == True).all()  # noqa: E712
    ziele = [_ziel(db, h, woche_start, jetzt) for h in habits if h.target_hours_per_week]
    ziele.sort(key=lambda z: (-z["ziel_minuten"], z["name"]))

    return {
        "woche": _iso(woche_start),
        "von": woche_start.isoformat(),
        "bis": (woche_start + timedelta(days=6)).isoformat(),
        "vorwoche": _iso(woche_start - timedelta(days=7)),
        "minuten": sum(a["minuten"] for a in arten),
        "vorwoche_minuten": sum(a["vorwoche_minuten"] for a in arten),
        "arten": arten,
        "ziele": ziele,
    }
