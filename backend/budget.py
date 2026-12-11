"""Zeitbudget: freie Zeit messen und nach Vorrang auf Gewohnheiten verteilen.

Entscheide 2026-11-08 (drei Fragerunden „statische Zahlen rechnen lassen"):

- **Wochenstunden** einer Gewohnheit kommen aus Zielen und freier Zeit, nicht aus
  einer festen Zahl. Das Feld `target_hours_per_week` bleibt als WUNSCH stehen
  (Regler im Zeitbudget), die Rechnung entscheidet, was davon in die Woche passt.
- **Tageskappen** sind die freie Zeit des Tages, ohne Luft: „zuerst das erledigen,
  was am wichtigsten ist, und wenn ich keine Lust mehr habe, faellt das ganz hinten
  weg". Der Planer legt deshalb nach Vorrang, das Wichtigste zuerst in den Abend.
- **Vorrang**: Pflanzen (feste Serie, belegt ohnehin), Pruefungsziele (`lernziele`),
  Sport, dann der Rest. Reicht die Zeit nicht: erst den Rest kuerzen, Sport hoechstens
  auf die Haelfte, und bleibt das Ziel dann unerfuellt, warnen
  (`lernziele.plan` nennt den fruehesten machbaren Termin).
- **Zeitfenster** sind die ganze freie Zeit (Feierabend bis Bettvorbereitung).
- **Sitzungslaenge** aus gemessenen Timer-Zeiten (Median, ab 3 Messungen, 15-120 min).

Diese Datei rechnet nur; der Planer liest ihre Zahlen (`ziel_minuten`,
`sitzungslaenge`, `tagesfenster`, `freie_minuten`).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from backend.system_calendars import DAYTYPE_CALENDARS

VORRANG_LERNZIEL = 1
VORRANG_SPORT = 2
VORRANG_REST = 3
SPORT_MINDESTANTEIL = 0.5
HOBBY_ABEND_MINUTEN = 180
ERSATZ_HEIMWEG_MINUTEN = 30
SITZUNG_MIN, SITZUNG_MAX, SITZUNG_PROBEN = 15, 120, 3
PAUSE_ANTEIL = 4
PAUSE_MIN, PAUSE_MAX = 5, 30
PAUSE_SPORT_ZUSCHLAG = 15
PAUSE_FEIERABEND = 30
PAUSE_NACH_WEG = 5
ART_SPORT, ART_FEIERABEND, ART_WEG = "sport", "feierabend", "weg"
ESSEN_MINUTEN = 20
RUHIGE_ZEIT_MINUTEN = 90
AUSKLANG_MINUTEN = RUHIGE_ZEIT_MINUTEN
# Um diese Kategorien gleitet das Essen (Filmabend 17-19 Uhr, Essen danach).
ESSEN_WEICHT_AUS = {"hobby"}
LANGE_STRECKE_MINUTEN = 180
GROSSE_PAUSE_MINUTEN = 60

_ARBEIT_SCHULE = {DAYTYPE_CALENDARS["arbeit"], DAYTYPE_CALENDARS["schule"]}

FUELLGRAD_SCHLUESSEL = "fuellgrad_freie_tage"
FUELLGRAD_VORGABE = 70
FREIE_TAGESTYPEN = ("wochenende", "urlaub", "feiertag")


def pause_nach(minuten: float, art: str | None = None) -> int:
    """Minuten Pause nach einem Block von `minuten` Laenge der Art `art`."""
    if art == ART_FEIERABEND:
        return PAUSE_FEIERABEND
    if art == ART_WEG:
        return PAUSE_NACH_WEG
    # Kaufmaennisch auf 5 min: `round` rundet 4,5 auf 4 (90 min ergaebe 20, 70 min 20).
    pause = 5 * int(max(0.0, minuten) / PAUSE_ANTEIL / 5 + 0.5)
    pause = max(PAUSE_MIN, min(PAUSE_MAX, pause))
    if art == ART_SPORT:
        pause += PAUSE_SPORT_ZUSCHLAG
    return pause


def art_von_termin(kalender: str | None, weg_art: str | None = None,
                   aktivitaet: str | None = None) -> str | None:
    """Pausen-Art eines Termins: Heimweg und Arbeit/Schule sind Feierabend."""
    from backend.system_calendars import WEGE_CALENDAR_ID

    if kalender == WEGE_CALENDAR_ID:
        return ART_FEIERABEND if weg_art == "heim" else ART_WEG
    if kalender in _ARBEIT_SCHULE:
        return ART_FEIERABEND
    if aktivitaet == "sport":
        return ART_SPORT
    return None


def art_von_gewohnheit(habit) -> str | None:
    return ART_SPORT if getattr(habit, "category", None) == "sport" else None


def mit_pause(start: datetime, ende: datetime, art: str | None = None) -> tuple[datetime, datetime]:
    """Belegung samt ihrer Pause danach, als ein Intervall."""
    minuten = (ende - start).total_seconds() / 60
    return start, ende + timedelta(minutes=pause_nach(minuten, art))


def _cache(db: Session) -> dict:
    return db.info.setdefault("_budget", {})


def cache_leeren(db: Session) -> None:
    db.info.pop("_budget", None)


def _wanduhr(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


# ── freie Zeit ──────────────────────────────────────────────────────────

def tagesfenster(db: Session, tag: date, ausklang: bool = True) -> tuple[datetime, datetime]:
    """Von Aufstehen + Fertigmachen bis zur Bettvorbereitung (Wanduhr, zonenlos),
    mit `ausklang` ohne die ruhige Zeit davor (RUHIGE_ZEIT_MINUTEN)."""
    from backend import schlafplan

    plan = schlafplan.tag(db, tag)
    h, m = (int(x) for x in plan["aufstehen"].split(":"))
    beginn = datetime.combine(tag, time(h, m)) + timedelta(minutes=schlafplan.MORGEN_MINUTEN)
    ende = min(datetime.fromisoformat(plan["vorbereiten"]), datetime.combine(tag + timedelta(days=1), time.min))
    if ausklang:
        ende -= timedelta(minutes=AUSKLANG_MINUTEN)
    return beginn, max(beginn, ende)


def _belegt(db: Session, tag: date) -> list[tuple[datetime, datetime]]:
    """Feste Belegung des Tages samt Pause danach: alle Termine (auch Aktivitaeten),
    Arbeit/Schule samt Heimweg. Gewohnheits-Sitzungen NICHT: fuer die wird ja gerechnet."""
    from backend import schlafplan

    belegt = []
    eintraege = [e for e in schlafplan._eintraege_aus_db(db, tag, tag)
                 if not e.all_day and _wanduhr(e.start).date() == tag]
    hat_heimweg = any(e.weg_art == "heim" for e in eintraege)
    for e in eintraege:
        start = _wanduhr(e.start)
        ende = _wanduhr(e.ende) if e.ende else start
        if e.kalender in _ARBEIT_SCHULE and not hat_heimweg:
            ende += timedelta(minutes=ERSATZ_HEIMWEG_MINUTEN)
        if e.kalender in set(DAYTYPE_CALENDARS.values()) - _ARBEIT_SCHULE:
            continue  # Urlaub/Krank beschreiben den Tag, sie belegen ihn nicht
        if e.kalender in _ARBEIT_SCHULE:
            belegt.append((datetime.combine(tag, time.min), start))
        belegt.append(mit_pause(start, ende, art_von_termin(e.kalender, e.weg_art, e.art)))
    return belegt + mahlzeiten(db, tag, belegt)


class Mahlzeit(tuple):
    """(start, ende) einer Mahlzeit, erkennbar fuer Planer und Tagesdecke; `art`
    ist ``mittag`` oder ``abend``."""

    def __new__(cls, start: datetime, ende: datetime, art: str):
        t = super().__new__(cls, (start, ende))
        t.art = art
        return t


def _hobby_sitzungen(db: Session, tag: date) -> list[tuple[datetime, datetime]]:
    """Hobby-Sitzungen des Tages samt Pause: um sie gleitet das Essen (Owner
    2026-11-09: Filmabend 17-19 Uhr, Abendessen danach statt Film am Nachmittag)."""
    from backend.models import Habit, HabitSession

    beginn = datetime.combine(tag, time.min)
    db.flush()
    zeilen = (db.query(HabitSession.start, HabitSession.end)
              .join(Habit, HabitSession.habit_id == Habit.id)
              .filter(Habit.category.in_(ESSEN_WEICHT_AUS),
                      HabitSession.start >= beginn, HabitSession.start < beginn + timedelta(days=1),
                      HabitSession.status.notin_(["dismissed", "overridden"]))
              .all())
    return [mit_pause(_wanduhr(a), _wanduhr(b)) for a, b in zeilen]


def mahlzeiten(db: Session, tag: date, fest: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Mittag- und Abendessen des Tages, gleitend um die feste Belegung.

    Fenster und Wunschzeit sind die der Tagesdecke (eine Quelle). Die Dauer ist
    die Kochzeit des in MealPrep geplanten Gerichts plus ESSEN_MINUTEN, ohne
    Gericht oder ohne MealPrep die Vorgabe der Tagesdecke. Plant MealPrep nur
    ein mitgenommenes Mittagessen, entfaellt die Mittagspause. Passt eine
    Mahlzeit in ihr Fenster nicht mehr, entfaellt sie (lieber keine als eine
    um halb neun morgens). Die Mahlzeit ist selbst die Pause, sie traegt keine.
    Hobby-Sitzungen gelten hier als fest, das Essen weicht ihnen aus.
    """
    from backend import cross_app, tagesdecke

    fest = list(fest) + _hobby_sitzungen(db, tag)
    c = _cache(db).setdefault("essen", {})
    schluessel = (tag, tuple(fest))
    if schluessel in c:
        return c[schluessel]
    probe = db.info.get("_mahlzeiten_probe")
    if probe is not None:
        gerichte = probe
    else:
        try:
            from backend.tenant import _session_sub
            gerichte = cross_app.get_mahlzeiten(tag, _session_sub(db)) or {}
        except Exception:
            gerichte = {}
    beginn, ende = tagesfenster(db, tag, ausklang=False)
    luecken = _ohne(beginn, ende, fest)
    out = []
    for art, fenster, wunsch, vorgabe in (
        ("mittag", tagesdecke.MITTAG_FENSTER, tagesdecke.MITTAG_WUNSCH, tagesdecke.MITTAGESSEN_MINUTEN),
        ("abend", tagesdecke.ABEND_FENSTER, tagesdecke.ABEND_WUNSCH, tagesdecke.ABENDESSEN_MINUTEN),
    ):
        eintrag = gerichte.get(art, {})
        if eintrag is None:
            continue  # MealPrep: kein Essen zu Hause (mitgenommenes Mittag)
        koch = eintrag.get("kochzeit")
        dauer = koch + ESSEN_MINUTEN if koch else vorgabe
        ziel = datetime.combine(tag, wunsch)
        beste = None
        for l_start, l_ende in luecken:
            anker = tagesdecke._ankerzeit(l_start, l_ende, fenster, wunsch, dauer)
            if anker is not None and (beste is None or abs(anker - ziel) < abs(beste - ziel)):
                beste = anker
        if beste is not None:
            out.append(Mahlzeit(beste, beste + timedelta(minutes=dauer), art))
            luecken = _ohne(beginn, ende, fest + out)
    c[schluessel] = out
    return out


def _ohne(beginn: datetime, ende: datetime, belegt: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    luecken = [(beginn, ende)]
    for b_start, b_ende in sorted(belegt):
        neu = []
        for s, e in luecken:
            if b_ende <= s or b_start >= e:
                neu.append((s, e))
                continue
            if b_start > s:
                neu.append((s, b_start))
            if b_ende < e:
                neu.append((b_ende, e))
        luecken = neu
    return luecken


def freie_intervalle(db: Session, tag: date) -> list[tuple[datetime, datetime]]:
    c = _cache(db).setdefault("frei", {})
    if tag in c:
        return c[tag]
    beginn, ende = tagesfenster(db, tag)
    luecken = _ohne(beginn, ende, _belegt(db, tag))
    c[tag] = [(s, e) for s, e in luecken if (e - s).total_seconds() >= 15 * 60]
    return c[tag]


def freie_minuten(db: Session, tag: date) -> int:
    return int(sum((e - s).total_seconds() for s, e in freie_intervalle(db, tag)) // 60)


def fuellgrad(db: Session) -> int:
    """Prozent der freien Zeit, bis zu dem freie Tage gefuellt werden (0-100)."""
    from backend.mandant_einstellungen import wert_lesen
    from backend.tenant import _session_sub

    probe = db.info.get("_fuellgrad_probe")
    if probe is not None:
        return max(0, min(100, int(probe)))
    try:
        wert = wert_lesen(db, _session_sub(db), FUELLGRAD_SCHLUESSEL)
        return max(0, min(100, int(wert))) if wert else FUELLGRAD_VORGABE
    except Exception:
        return FUELLGRAD_VORGABE


# ── Vorrang und Verteilung ──────────────────────────────────────────────

def vorrang(db: Session, habit) -> int:
    from backend import lernziele

    if lernziele.aktuelles(db, habit.id) is not None:
        return VORRANG_LERNZIEL
    name = (habit.name or "").lower()
    if habit.category == "sport" or "sport" in name:
        return VORRANG_SPORT
    return VORRANG_REST


def woche(db: Session, woche_start: date, wuensche: dict[str, float] | None = None) -> dict:
    """Verteilt die freie Zeit der Woche (ab heute) nach Vorrang.

    `wuensche` (habit_id -> Wochenminuten) ueberschreibt die gespeicherten Wuensche:
    damit rechnet die Zeitbudget-Vorschau mit Reglerstellungen, ohne zu speichern.
    Rueckgabe: {"frei": min, "zuteilung": {habit_id: min}, "bedarf": {...},
    "warnungen": [...]}.
    """
    from backend import fokus, lernziele
    from backend.models import Habit

    schluessel = (woche_start, tuple(sorted((wuensche or {}).items())))
    c = _cache(db).setdefault("woche", {})
    if schluessel in c:
        return c[schluessel]

    heute = date.today()
    tage = [woche_start + timedelta(days=i) for i in range(7)]
    tage = [t for t in tage if t >= heute]
    frei = sum(freie_minuten(db, t) for t in tage)

    habits = [h for h in db.query(Habit).filter(Habit.active == True).all()]  # noqa: E712
    bedarf: dict[str, float] = {}
    prio: dict[str, int] = {}
    for h in habits:
        offene_tage = [t for t in tage if not fokus.ruht(db, h.id, t)]
        if not offene_tage:
            continue
        anteil = len(offene_tage) / 7
        prio[h.id] = vorrang(db, h)
        if prio[h.id] == VORRANG_LERNZIEL:
            bedarf[h.id] = lernziele.wochenbedarf_minuten(db, h.id, woche_start)
        else:
            wunsch = (wuensche or {}).get(h.id, h.target_hours_per_week * 60)
            bedarf[h.id] = wunsch * anteil
            getan = getan_fuer_planung(db, h.id, woche_start)
            if getan > 0:
                bedarf[h.id] = min(bedarf[h.id], max(0.0, wunsch - getan))

    rest = float(frei)
    zuteilung: dict[str, float] = {}
    warnungen: list[str] = []
    sport = [hid for hid, p in prio.items() if p == VORRANG_SPORT]
    sport_reserve = sum(bedarf[h] * SPORT_MINDESTANTEIL for h in sport)
    for hid in [h for h, p in prio.items() if p == VORRANG_LERNZIEL]:
        zuteilung[hid] = min(bedarf[hid], max(0.0, rest - sport_reserve))
        rest -= zuteilung[hid]
        if zuteilung[hid] + 1 < bedarf[hid]:
            warnungen.append(f"lernziel:{hid}")
    for hid in sport:
        zuteilung[hid] = min(bedarf[hid], max(0.0, rest))
        rest -= zuteilung[hid]
    uebrige = [h for h, p in prio.items() if p == VORRANG_REST]
    summe = sum(bedarf[h] for h in uebrige)
    hobby_abend = lernziele.datiertes_ziel_offen(db)
    deckel = rest
    if hobby_abend and summe > HOBBY_ABEND_MINUTEN:
        deckel = min(rest, float(HOBBY_ABEND_MINUTEN))
        warnungen.append("hobby_abend")
    faktor = 1.0 if summe <= deckel or summe == 0 else max(0.0, deckel) / summe
    for hid in uebrige:
        zuteilung[hid] = bedarf[hid] * faktor
    if faktor < 1.0 and "hobby_abend" not in warnungen:
        warnungen.append("rest_gekuerzt")

    ergebnis = {"frei": frei, "zuteilung": zuteilung, "bedarf": bedarf,
                "vorrang": prio, "warnungen": warnungen,
                "hobby_abend_tag": _hobby_abend_tag(db, tage) if hobby_abend else None}
    c[schluessel] = ergebnis
    return ergebnis


def _hobby_abend_tag(db: Session, tage: list[date]) -> date | None:
    """Der Tag der Woche fuer den Hobby-Abend: ein freier Tag mit der meisten
    freien Zeit, sonst der Werktag mit der meisten; krank nie."""
    from backend.routers.daytype import _get_daytype_display

    beste = None
    for t in tage:
        typ = _get_daytype_display(db, t)
        if typ == "krank":
            continue
        rang = (1 if typ in FREIE_TAGESTYPEN else 0, freie_minuten(db, t), -t.toordinal())
        if beste is None or rang > beste[0]:
            beste = (rang, t)
    return beste[1] if beste else None


def hobby_abend_tag(db: Session, woche_start: date) -> date | None:
    """Siehe HOBBY_ABEND_MINUTEN; None, wenn kein datiertes Lernziel offen ist."""
    return woche(db, woche_start).get("hobby_abend_tag")


def ziel_minuten(db: Session, habit, woche_start: date) -> float:
    """Was der Planer fuer diese Gewohnheit in dieser Woche einplanen soll.

    Die Zuteilung gilt fuer die Tage ab heute; der Planer zieht alle Sitzungen der
    Woche ab, also kommt das schon Geschehene hier wieder dazu.
    """
    return (woche(db, woche_start)["zuteilung"].get(habit.id, 0.0)
            + schon_erledigt_minuten(db, habit.id, woche_start))


def sitzungslaenge(db: Session, habit) -> int:
    """Median der gemessenen Timer-Zeiten dieser Gewohnheit, sonst das Feld."""
    from backend.models import ZeitIst

    c = _cache(db).setdefault("laenge", {})
    if habit.id in c:
        return c[habit.id]
    laengen = []
    try:
        for z in (db.query(ZeitIst)
                  .filter(ZeitIst.taetigkeit == habit.id, ZeitIst.quelle == "timer")
                  .order_by(ZeitIst.start.desc()).limit(20).all()):
            minuten = (_wanduhr(z.end) - _wanduhr(z.start)).total_seconds() / 60
            if minuten >= 5:
                laengen.append(minuten)
    except Exception:
        laengen = []
    if len(laengen) >= SITZUNG_PROBEN:
        laengen.sort()
        wert = int(max(SITZUNG_MIN, min(SITZUNG_MAX, laengen[len(laengen) // 2])))
    else:
        wert = habit.session_duration_minutes
    c[habit.id] = wert
    return wert


# ── Bruecke zum Planer ─────────────────────────────────────────────────

def fenster_hhmm(db: Session, tag: date, ausklang: bool = True) -> tuple[str, str]:
    """Tagesfenster als HH:MM fuer `scheduler._find_free_slots`."""
    beginn, ende = tagesfenster(db, tag, ausklang)
    bis = "23:59" if ende.date() > tag else ende.strftime("%H:%M")
    return beginn.strftime("%H:%M"), bis


def arbeit_belegt(db: Session, tag: date) -> list[tuple[datetime, datetime]]:
    """Arbeit/Schule samt (Ersatz-)Heimweg und Pause als zonenbehaftete Belegung fuer den Planer.

    Bis 2026-11-08 zaehlte die Arbeitszeit im Habit-Planer nicht, weil jede
    Gewohnheit ein eigenes Fenster nach Feierabend hatte. Mit dem ganzen Tag als
    Fenster muss sie als belegt gelten, sonst laege Sport um 10 Uhr im Buero.
    """
    from backend.scheduler import BERLIN

    out = []
    for x in _belegt(db, tag):
        s, e = x[0].replace(tzinfo=BERLIN), x[1].replace(tzinfo=BERLIN)
        out.append(Mahlzeit(s, e, x.art) if isinstance(x, Mahlzeit) else (s, e))
    return out


def getan_fuer_planung(db: Session, habit_id: str, woche_start: date) -> float:
    """Was diese Woche schon getan ist und den Bedarf der Resttage senkt.

    Gemessene Stuecke und abgehakte Sitzungen der Woche (Ueberdeckung einmal),
    OHNE die heute abgehakten: die zieht der Planer selbst ab (er rechnet alle
    Sitzungen der Woche gegen das Ziel und gibt nur die vor heute zurueck,
    `schon_erledigt_minuten`). Sonst zaehlte eine heute abgehakte Stunde doppelt.
    """
    from backend import wochenbilanz

    beginn = datetime.combine(woche_start, time.min)
    ende = beginn + timedelta(days=7)
    heute = datetime.combine(date.today(), time.min)
    gesamt = wochenbilanz.getan_minuten(db, habit_id, beginn, ende)
    if gesamt <= 0:
        return 0.0
    heute_abgehakt = wochenbilanz.vereinigt_minuten(
        wochenbilanz.abgehakte_intervalle(db, habit_id, max(heute, beginn), ende))
    return max(0.0, gesamt - heute_abgehakt)


def schon_erledigt_minuten(db: Session, habit_id: str, woche_start: date) -> float:
    """Sitzungsminuten dieser Woche vor heute (nicht abgesagt): zaehlen zum Ziel."""
    from backend.models import HabitSession
    from backend.scheduler import BERLIN

    beginn = datetime.combine(woche_start, time.min).replace(tzinfo=BERLIN)
    heute = datetime.combine(max(date.today(), woche_start), time.min).replace(tzinfo=BERLIN)
    if heute <= beginn:
        return 0.0
    return sum(
        (s.end - s.start).total_seconds() / 60
        for s in db.query(HabitSession).filter(
            HabitSession.habit_id == habit_id, HabitSession.start >= beginn,
            HabitSession.start < heute, HabitSession.status != "dismissed").all()
    )
