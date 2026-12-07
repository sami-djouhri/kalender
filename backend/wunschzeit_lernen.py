"""Gelernte Wunschzeit: wann eine Gewohnheit tatsaechlich gemacht wird.

Seit 2026-11-21 kennt der Planer eine Wunschzeit je Gewohnheit
(`Habit.wunschzeit`, morgens/mittags/nachmittags/abends). Gesetzt hat sie der
Owner bisher nicht. Seit 2026-12-05 leitet der Dienst sie selbst ab, wenn sie
fehlt: aus der gemessenen Zeit (Handy, Melder) und den erledigten Sitzungen der
letzten vier Wochen. Laeuft Duolingo meist abends, plant der Planer „Sprachen"
abends.

Regeln, bewusst einfach und ohne LLM:

* Jeder Tag hat eine Stimme: das Fenster mit den meisten Minuten an diesem Tag.
  Eine lange Sitzung an einem Tag wiegt so nicht mehr als drei kurze an dreien.
* Gelernt wird erst ab [MIN_TAGE] verschiedenen Tagen und wenn ein Fenster
  mindestens [MIN_ANTEIL] der Stimmen hat. Sonst gibt es keine gelernte Zeit,
  und der Planer nimmt wie bisher die frueheste Luecke.
* Der Owner-Wert gewinnt immer. Gelernt wird nur fuer Gewohnheiten ohne
  `wunschzeit`; gespeichert wird nichts, die Ableitung laeuft bei jedem Lauf neu.

Mandanten: alle Abfragen laufen ueber die Sitzung und erben deren Mandanten-
filter (`backend/tenant.py`), wie `wochenbilanz`.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from backend.models import Habit, HabitQuelle, HabitSession, ZeitIst

BERLIN = ZoneInfo("Europe/Berlin")

FENSTER_TAGE = 28
MIN_TAGE = 3
MIN_ANTEIL = 0.6

ERLEDIGT = ("completed", "accepted")
#: Bestaetigungsstaende einer Messung, die aufs Ziel zaehlen (wie wochenbilanz).
ZAEHLEND = ("automatisch", "manuell")


def _wand(dt: datetime) -> datetime:
    """Wanduhr Berlin; naive Werte sind schon Wanduhr (`wanduhr.als_wanduhr`)."""
    return dt.astimezone(BERLIN).replace(tzinfo=None) if dt.tzinfo else dt


def fenster_von(beginn: datetime) -> str | None:
    """Das Wunschzeit-Fenster, in dem dieser Beginn liegt."""
    from backend.scheduler import WUNSCHZEITEN

    minute = beginn.hour * 60 + beginn.minute
    for name, ((vh, vm), (bh, bm)) in WUNSCHZEITEN.items():
        if vh * 60 + vm <= minute < bh * 60 + bm:
            return name
    return None


def aus_spannen(spannen: list[tuple[datetime, datetime]]) -> str | None:
    """Die gelernte Wunschzeit aus (Beginn, Ende) in Wanduhr, oder None."""
    je_tag: dict[date, Counter] = defaultdict(Counter)
    for von, bis in spannen:
        von, bis = _wand(von), _wand(bis)
        fenster = fenster_von(von)
        if fenster is None:
            continue
        je_tag[von.date()][fenster] += max(1, int((bis - von).total_seconds() // 60))
    if len(je_tag) < MIN_TAGE:
        return None
    # Bei Gleichstand an einem Tag gewinnt das fruehere Fenster (Counter behaelt
    # die Einfuegereihenfolge, most_common ist stabil); sortiert, damit das
    # nicht von der Reihenfolge der Zeilen abhaengt.
    stimmen = Counter(
        min(c.items(), key=lambda kv: (-kv[1], kv[0]))[0] for c in je_tag.values()
    )
    sieger, anzahl = min(stimmen.items(), key=lambda kv: (-kv[1], kv[0]))
    return sieger if anzahl / len(je_tag) >= MIN_ANTEIL else None


def gelernte(db: Session, habits: list[Habit], heute: date) -> dict[str, str]:
    """Je Gewohnheit ohne Wunschzeit die gelernte, soweit es eine gibt."""
    offen = [h for h in habits if not (h.wunschzeit or "")]
    if not offen:
        return {}
    ids = [h.id for h in offen]
    von = heute - timedelta(days=FENSTER_TAGE)
    spannen: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)

    for s in (
        db.query(HabitSession)
        .filter(HabitSession.habit_id.in_(ids), HabitSession.status.in_(ERLEDIGT),
                HabitSession.start >= datetime.combine(von, datetime.min.time()))
        .all()
    ):
        spannen[s.habit_id].append((s.start, s.end))

    quellen = db.query(HabitQuelle).filter(HabitQuelle.habit_id.in_(ids)).all()
    if quellen:
        ziel_je_paar: dict[tuple[str, str], list[str]] = defaultdict(list)
        for q in quellen:
            ziel_je_paar[(q.dienst, q.kennung or "")].append(q.habit_id)
        for z in (
            db.query(ZeitIst)
            .filter(ZeitIst.date >= von, ZeitIst.date <= heute,
                    ZeitIst.quelle.in_({q.dienst for q in quellen}),
                    ZeitIst.bestaetigt.in_(ZAEHLEND))
            .all()
        ):
            for habit_id in ziel_je_paar.get((z.quelle, z.taetigkeit or ""), ()):
                spannen[habit_id].append((z.start, z.end))

    ergebnis = {}
    for habit_id, liste in spannen.items():
        fenster = aus_spannen(liste)
        if fenster:
            ergebnis[habit_id] = fenster
    return ergebnis


def anheften(db: Session, habits: list[Habit], heute: date | None = None) -> None:
    """Haengt die gelernte Wunschzeit als `wunschzeit_gelernt` an die Objekte.

    Kein gemapptes Feld: es wird nie gespeichert und bei jedem Lauf neu
    abgeleitet. Planer (`scheduler._wunschfenster`) und Antwort
    (`HabitResponse.wunschzeit_gelernt`) lesen es per getattr.
    """
    heute = heute or datetime.now(BERLIN).date()
    gelernt = gelernte(db, habits, heute)
    for h in habits:
        h.wunschzeit_gelernt = gelernt.get(h.id)
