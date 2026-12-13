"""Was der Owner gerade macht, und wie sich die Vorschläge danach richten.

Seit 2026-12-13. Vorher kannte die Vorschlags-Engine (`suggestions.py`) nur den
Plan: freie Zeit, Tagestyp, Kapazität, Quoten. Sie schlug ein Buch vor, während
der Owner unterwegs war, Sport um Mitternacht nach drei Stunden am Handy, und
Lesen, während er gerade las. Die Signale dafür lagen alle schon im Kalender:

* Schlaf und Anwesenheit meldet Home Assistant (`schlaf.py`, `anwesenheit.py`),
* Pause und Timer meldet der Owner selbst (`pause.py`, `handzeit.py`),
* die Handy-Nutzung schickt die App (`handyzeit.py`, Quelle `handy`),
* Termine und geplante Sitzungen stehen im Kalender.

Zwei Teile, bewusst getrennt:

* `erkennen()` liest die Signale und legt EINE Tätigkeit fest, mit Quelle und
  Sicherheit (`gemessen` schlägt `geplant`). Dazu ein kleiner Kontext
  (zuhause seit, Handyminuten der letzten zwei Stunden, heute Gemessenes je
  Gewohnheit), den die Regeln brauchen.
* `anpassen()` gewichtet die Kandidaten danach, regelbasiert und ohne DB,
  damit jede Regel einzeln testbar ist und der Grund am Vorschlag steht.

Handy-Messungen kommen in Stapeln (gemessen 13.12.: bis zu zwei Stunden
Verzug). „Gerade am Handy" gilt deshalb nur, wenn der letzte Abschnitt höchstens
`HANDY_GERADE` alt ist; ältere Messungen zählen nur als Kontext, nie als
Tätigkeit. Wer das weglässt, meldet nachmittags „am Handy", weil der letzte
Stapel vom Vormittag kam.

Alle Zeiten hier sind Berliner Wanduhr ohne Zone, wie in `zeit_ist` und
`handzeit.jetzt()`. Die Vorschläge rechnen mit zonierter Zeit; die Umrechnung
macht `wanduhr_aus()` an genau einer Stelle.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

BERLIN = ZoneInfo("Europe/Berlin")

#: So alt darf der letzte Handy-Abschnitt sein, damit er als „gerade" zählt.
HANDY_GERADE = timedelta(minutes=10)
#: Fenster für „viel am Handy".
HANDY_FENSTER = timedelta(hours=2)
#: Ab so vielen Handyminuten im Fenster schlägt die Regel Bewegung vor.
HANDY_VIEL_MIN = 60
#: So lange nach der Heimkehr gilt man als „gerade angekommen".
FRISCH_HEIM = timedelta(minutes=20)
HEUTE_BEDIENT_MIN = 30
#: Ab hier ist es spät: nichts Anstrengendes mehr, Bildschirm weg.
SPAET_AB_STUNDE = 22
FRUEH_BIS_STUNDE = 5

#: Was man nur zuhause tut (unterwegs gedämpft).
_ZUHAUSE_ARTEN = {"lesen", "hobby"}
#: Was unterwegs ohnehin passt.
_UNTERWEGS_ARTEN = {"einkauf"}
#: Diskretionäre Arten (wie suggestions._DISCRETIONARY), die eine laufende
#: Tätigkeit nicht unterbrechen sollen.
_FREIWILLIG = {"sport", "hobby", "lesen", "erholung"}


def wanduhr_aus(now: datetime) -> datetime:
    """Zonierte oder naive Zeit als Berliner Wanduhr ohne Zone, auf die Minute."""
    if now.tzinfo is not None:
        now = now.astimezone(BERLIN).replace(tzinfo=None)
    return now.replace(second=0, microsecond=0)


def _iso(t: datetime | None) -> str | None:
    return t.isoformat(timespec="minutes") if t else None


def _ohne_zone(t: datetime) -> datetime:
    return t.replace(tzinfo=None) if t.tzinfo else t


def _minuten(a: datetime, b: datetime) -> int:
    return max(0, int((b - a).total_seconds() // 60))


# ── Erkennen ──


def _handy_lage(db: Session, jetzt: datetime) -> dict:
    """Handyminuten im Fenster, der jüngste Abschnitt und heute Gemessenes je Gewohnheit."""
    from backend.handyzeit import QUELLE as HANDY
    from backend.models import Habit, HabitQuelle, ZeitIst
    from backend.wochenbilanz import ZAEHLENDE_STAENDE

    tagbeginn = jetzt.replace(hour=0, minute=0)
    von = min(tagbeginn, jetzt - HANDY_FENSTER)
    zeilen = (
        db.query(ZeitIst)
        .filter(ZeitIst.end > von, ZeitIst.start <= jetzt,
                ZeitIst.bestaetigt.in_(ZAEHLENDE_STAENDE))
        .all()
    )
    zuordnung = {
        (q.dienst, q.kennung): (h.id, h.name)
        for q, h in db.query(HabitQuelle, Habit).join(Habit, Habit.id == HabitQuelle.habit_id).all()
    }
    fenster_ab = jetzt - HANDY_FENSTER
    handy_min = 0.0
    juengster = None
    heute: dict[str, dict] = {}
    for z in zeilen:
        s, e = _ohne_zone(z.start), min(_ohne_zone(z.end), jetzt)
        if e <= s:
            continue
        if z.quelle == HANDY:
            ueberlapp = (e - max(s, fenster_ab)).total_seconds() / 60
            if ueberlapp > 0:
                handy_min += ueberlapp
            if juengster is None or e > _ohne_zone(juengster.end):
                juengster = z
        habit = zuordnung.get((z.quelle, z.taetigkeit or ""))
        if habit and e > tagbeginn:
            eintrag = heute.setdefault(habit[0], {"name": habit[1], "minuten": 0.0})
            eintrag["minuten"] += (e - max(s, tagbeginn)).total_seconds() / 60
    gerade = None
    if juengster is not None and jetzt - min(_ohne_zone(juengster.end), jetzt) <= HANDY_GERADE:
        habit = zuordnung.get((HANDY, juengster.taetigkeit or ""))
        gerade = {
            "art": juengster.art,
            "titel": (habit[1] if habit else None) or juengster.titel or "Handy",
            "habit_id": habit[0] if habit else None,
            "seit": _ohne_zone(juengster.start),
        }
    return {
        "minuten_fenster": int(round(handy_min)),
        "letzte_messung": _iso(_ohne_zone(juengster.end)) if juengster is not None else None,
        "gerade": gerade,
        "heute_je_gewohnheit": {k: int(round(v["minuten"])) for k, v in heute.items()},
        "heute_namen": {k: v["name"] for k, v in heute.items()},
    }


def _sitzung_jetzt(db: Session, jetzt: datetime):
    from backend.models import HabitSession
    from backend.pause import OFFEN

    return (
        db.query(HabitSession)
        .filter(HabitSession.status.in_(OFFEN), HabitSession.start <= jetzt,
                HabitSession.end > jetzt)
        .order_by(HabitSession.start)
        .first()
    )


def erkennen(db: Session, sub: str | None, jetzt: datetime) -> dict:
    """Die eine Tätigkeit jetzt, mit Quelle und Sicherheit, plus Kontext für die Regeln.

    Reihenfolge: Schlaf > Pause > Timer > gerade am Handy (alles gemessen) >
    Termin > geplante Sitzung (geplant) > unterwegs (gemessen) > zuhause frei.
    Gemessenes schlägt Geplantes: wer während einer geplanten Lesestunde am Handy
    spielt, liest gerade nicht.
    """
    from backend import anwesenheit, handzeit, pause, schlaf

    jetzt = wanduhr_aus(jetzt)
    lage: dict = {"jetzt": _iso(jetzt), "taetigkeit": None, "titel": None, "seit": None,
                  "quelle": None, "sicher": None, "art": None, "habit_id": None}

    # Anwesenheit: stumm = unbekannt, nie geraten.
    anw = anwesenheit.zustand_lesen(db, sub)
    letzter = anw["wechsel"][-1] if anw["wechsel"] else None
    stumm = anw["gemeldet"] is None or jetzt - anwesenheit._t(anw["gemeldet"]) > anwesenheit.STUMM_NACH
    zuhause = None if (stumm or not letzter) else bool(letzter["z"])
    seit = anwesenheit._t(letzter["t"]) if letzter else None
    lage["zuhause"] = zuhause
    lage["zuhause_seit_min"] = _minuten(seit, jetzt) if (zuhause and seit) else None
    lage["weg_seit_min"] = _minuten(seit, jetzt) if (zuhause is False and seit) else None

    handy = _handy_lage(db, jetzt)
    lage["handy_minuten_2h"] = handy["minuten_fenster"]
    lage["handy_letzte_messung"] = handy["letzte_messung"]
    lage["heute_je_gewohnheit"] = handy["heute_je_gewohnheit"]
    lage["heute_namen"] = handy["heute_namen"]
    lage["spaet"] = jetzt.hour >= SPAET_AB_STUNDE or jetzt.hour < FRUEH_BIS_STUNDE

    def setzen(taetigkeit, titel, seit_, quelle, sicher, art=None, habit_id=None):
        lage.update(taetigkeit=taetigkeit, titel=titel, seit=_iso(seit_) if isinstance(seit_, datetime) else seit_,
                    quelle=quelle, sicher=sicher, art=art, habit_id=habit_id)

    s = schlaf.stand(db, sub, jetzt)
    p = pause.stand(db, sub, jetzt)
    timer = handzeit.laufender(db)
    if s["schlaeft"]:
        setzen("schlaf", "Schlaf", s["seit"], "schlaf", "gemessen")
    elif p:
        setzen("pause", p["titel"] or "Pause", p["start"], "pause", "gemessen", art=p["art"])
    elif timer is not None:
        bezug_typ, _, bezug_id = (timer.verweis or "").partition(":")
        setzen("timer", timer.titel or "Timer", _ohne_zone(timer.start), "timer", "gemessen",
               art=timer.art, habit_id=bezug_id if bezug_typ == "habit" else None)
    elif handy["gerade"]:
        g = handy["gerade"]
        setzen("handy", g["titel"], g["seit"], "handy", "gemessen", art=g["art"], habit_id=g["habit_id"])
    else:
        termine = pause._termine_jetzt(db, jetzt, jetzt + timedelta(minutes=1))
        sitzung = _sitzung_jetzt(db, jetzt)
        if termine:
            setzen("termin", termine[0]["titel"], termine[0]["start"], "kalender", "geplant", art="fix")
        elif sitzung is not None:
            setzen("sitzung", pause._titel(sitzung), _ohne_zone(sitzung.start), "kalender", "geplant",
                   art=sitzung.habit.category if sitzung.habit else None, habit_id=sitzung.habit_id)
        elif zuhause is False:
            setzen("unterwegs", "Unterwegs", seit, "anwesenheit", "gemessen")
        elif zuhause:
            setzen("frei", "Zuhause", seit, "anwesenheit", "gemessen")
    return lage


# ── Anpassen ──


def _grund(c: dict, text: str) -> None:
    c["reason"] = (text + " · " + c["reason"]).strip(" ·") if c.get("reason") else text


def ruhe(lage: dict) -> str | None:
    """Ein Grund, gar nichts vorzuschlagen, oder None."""
    if lage.get("taetigkeit") == "schlaf":
        return "du schläfst"
    return None


def anpassen(kandidaten: list[dict], lage: dict) -> list[dict]:
    """Gewichtet die Kandidaten nach der erkannten Lage. Rein, ohne DB.

    Entfernt nur, was sicher nicht passt (läuft gerade, heute schon gemessen);
    alles andere wird gehoben oder gedämpft, der Grund steht vorn am Vorschlag.
    """
    if ruhe(lage):
        return []
    taetigkeit = lage.get("taetigkeit")
    habit_jetzt = lage.get("habit_id")
    heute = lage.get("heute_je_gewohnheit") or {}
    raus: set[str] = set()

    for c in kandidaten:
        kind = c["kind"]
        habit_id = (c.get("action") or {}).get("habit_id")

        # Läuft gerade: nicht noch einmal vorschlagen.
        if habit_id and habit_id == habit_jetzt:
            raus.add(c["id"])
            continue
        if habit_id and heute.get(habit_id, 0) >= HEUTE_BEDIENT_MIN:
            raus.add(c["id"])
            continue

        if taetigkeit in ("pause", "timer", "termin", "sitzung") and kind in _FREIWILLIG:
            c["score"] -= 15
            _grund(c, f"danach, gerade {lage.get('titel') or 'beschäftigt'}")

        if lage.get("zuhause") is False:
            if kind in _UNTERWEGS_ARTEN:
                c["score"] += 25
                _grund(c, "du bist eh unterwegs")
            elif kind in _ZUHAUSE_ARTEN or kind == "sport":
                c["score"] -= 25
                _grund(c, "erst wenn du zuhause bist")
        elif lage.get("zuhause_seit_min") is not None and lage["zuhause_seit_min"] < FRISCH_HEIM.total_seconds() / 60:
            if kind == "erholung":
                c["score"] += 15
                _grund(c, "gerade heimgekommen, erst ankommen")
            elif kind == "sport":
                c["score"] -= 10

        viel_handy = (lage.get("handy_minuten_2h") or 0) >= HANDY_VIEL_MIN
        if viel_handy:
            minuten = lage["handy_minuten_2h"]
            if kind == "sport" or kind == "lesen":
                c["score"] += 12
                _grund(c, f"{minuten} min Handy in 2 h, mal weg vom Bildschirm")
            elif kind == "erholung":
                c["score"] += 8
                c["subtitle"] = "Handy weglegen: Buch, Fenster auf, kurz raus"
                _grund(c, f"{minuten} min Handy in 2 h")

        if lage.get("spaet"):
            if kind == "sport":
                c["score"] -= 30
                _grund(c, "spät für Sport")
            elif kind == "erholung":
                c["score"] += 10
                if viel_handy:
                    c["subtitle"] = "Handy weg, runterfahren"

        c["score"] = round(c["score"], 1)

    return [c for c in kandidaten if c["id"] not in raus]


def als_antwort(lage: dict) -> dict:
    """Die Felder, die nach außen gehen (App, Web, Chat). Ohne interne Hilfswerte."""
    return {
        "taetigkeit": lage.get("taetigkeit"),
        "titel": lage.get("titel"),
        "seit": lage.get("seit"),
        "quelle": lage.get("quelle"),
        "sicher": lage.get("sicher"),
        "zuhause": lage.get("zuhause"),
        "handy_minuten_2h": lage.get("handy_minuten_2h"),
        "handy_letzte_messung": lage.get("handy_letzte_messung"),
    }
