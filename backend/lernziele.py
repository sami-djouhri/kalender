"""Lernziele: Pruefung mit Termin und Stundenbedarf, daraus das Wochenpensum.

Owner 2026-11-08: mehrere CompTIA-Zertifikate nacheinander (A+ Core 1/2,
Network+, Security+), Termin jetzt eintragen, der Kalender plant die Zeit bis
dahin. Ziele derselben Gewohnheit laufen NACHEINANDER: das aktuelle ist das
frueheste offene, und seine gelernte Zeit zaehlt ab dem Termin des Vorgaengers.

    rest      = Bedarf - vorher Gelerntes - seither Gelerntes
    lernwochen = offene Tage bis zur Pruefung / 7 (Tage einer Fokusphase zaehlen nicht)
    pensum    = rest / lernwochen - was verknuepfte Serien diese Woche ohnehin abdecken

Termin folgt (2026-11-25): eine Pruefung, deren Datum noch nicht feststeht
(praktische IHK-Pruefung nach der schriftlichen). Bis dahin gilt ein festes
Pensum `wochen_stunden` (hoechstens der Rest), und eine Wochenserie
„Prüfungstermin erfragen“ erinnert, bis das Datum eingetragen ist. Ab dann
rechnet das Ziel wie jedes andere. Ziele ohne Termin stehen hinter allen
datierten derselben Gewohnheit.

Termine dicht hintereinander (2026-12-06): A+ Core 1 am 31.01., Core 2 am
01.02. Nacheinander gerechnet blieb fuer Core 2 kein einziger Lerntag, das
Pensum wurde 50 h x 7 pro Woche und die App meldete „Mehr, als in eine Woche
passt“. Seither rechnet eine Gewohnheit ihre datierten Ziele als KETTE (Vorgehen
wie Earliest Deadline First): bis zu jedem Termin muss alles fertig sein, was
bis dahin faellig ist, also

    kette_rest(i) = Summe Bedarf der Ziele bis i - alles seit Beginn der Kette Gelernte
    pensum(i)     = kette_rest(i) / Lernwochen bis Termin i
    Wochenbedarf  = groesstes pensum(i) der Kette

Gelerntes faellt in Reihenfolge der Termine auf die Ziele, ein Ueberschuss beim
ersten zaehlt fuer das naechste. Ein Ziel ohne Termin rechnet wie bisher.

Gelernt zaehlt: abgehakte Sitzungen der Gewohnheit und vergangene Vorkommen der
verknuepften Serien (CompTIA-Abend, TryHackMe).

Mehr Lernen in der freien Zeit (Owner 2026-12-07, vier Auswahlrunden):

- **Geplantes Pensum** = gerechnetes Pensum mal `PENSUM_PUFFER` (20 % Luft),
  nie unter `PENSUM_MINDEST_MINUTEN` (10 h), solange ein datiertes Ziel offen
  ist (`pensum_geplant_minuten`). Das gerechnete Pensum bleibt sichtbar
  (`pensum_stunden_woche`), geplant wird `pensum_geplant_stunden_woche`.
- **Pruefungsphase** (`pruefungsphase_sichern`): zu jeder Gewohnheit mit
  datiertem Ziel haelt der Dienst eine Fokusphase von heute bis zur naechsten
  Pruefung mit ihr als Fuell-Gewohnheit vor. Freie Tage bekommen so
  zuerst Lernbloecke (`scheduler._freie_tage_fuellen`). Nichts ruht dabei.
  Verschiebt sich der Termin, waechst die Phase mit; angelegt wird sie beim
  Anlegen und Aendern eines Ziels und in jeder Wochenplanung.
- **Hobby-Abend**: solange ein datiertes Ziel offen ist, bekommen die
  uebrigen Gewohnheiten (nicht Sport) zusammen hoechstens `budget.HOBBY_ABEND_MINUTEN`
  je Woche, an einem Tag (`budget.hobby_abend_tag`).
- **Lernstand aus der Lernplattform** (`lernstand_setzen`/`lernstand_fuer`):
  die Lernstufe schickt mit den Lernminuten ihre Einschaetzung je Kurs
  (Reife in Prozent, geschaetzter Rest in Minuten). Der Reiter Lernen zeigt
  sie neben dem eingetragenen Bedarf; uebernommen wird nur per Knopf
  (`bedarf_vorschlag_stunden`), nie von selbst.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from backend.models import Event, Fokusphase, HabitQuelle, HabitSession, Lernziel
from backend.system_calendars import TERMINE_CAL_ID

PENSUM_PUFFER = 1.2
PENSUM_MINDEST_MINUTEN = 600
PRUEFUNGSPHASE_PRAEFIX = "Prüfungsphase: "
LERNSTAND_SCHLUESSEL = "lernstand"


def _cache(db: Session) -> dict:
    return db.info.setdefault("_lernziele", {})


def cache_leeren(db: Session) -> None:
    db.info.pop("_lernziele", None)


def _reihenfolge(z: Lernziel) -> tuple:
    return (z.pruefung is None, z.pruefung or date.max, z.created_at or datetime.min)


def _alle(db: Session) -> list[Lernziel]:
    c = _cache(db)
    if "alle" not in c:
        c["alle"] = sorted(db.query(Lernziel).all(), key=_reihenfolge)
    return c["alle"]


def offen(db: Session, habit_id: str | None = None) -> list[Lernziel]:
    heute = date.today()
    return [z for z in _alle(db)
            if not z.erledigt and (z.pruefung is None or z.pruefung >= heute) and (habit_id is None or z.habit_id == habit_id)]


def aktuelles(db: Session, habit_id: str) -> Lernziel | None:
    liste = offen(db, habit_id)
    return liste[0] if liste else None


def _beginn(db: Session, ziel: Lernziel) -> date:
    """Ab wann Gelerntes diesem Ziel gehoert: Tag nach der Vorgaenger-Pruefung.

    Ein Ziel ohne Termin steht hinter allen datierten derselben Gewohnheit."""
    vorher = [z.pruefung for z in _alle(db)
              if z.habit_id == ziel.habit_id and z.id != ziel.id and z.pruefung is not None
              and (ziel.pruefung is None or z.pruefung < ziel.pruefung)]
    if vorher:
        return max(vorher) + timedelta(days=1)
    return (ziel.created_at.date() if ziel.created_at else date.today())


def _serien_intervalle(db: Session, ziel: Lernziel, von: datetime, bis: datetime) -> list[tuple[datetime, datetime]]:
    from backend.recurrence import expand_event
    from backend.scheduler import BERLIN

    teile = []
    for sid in json.loads(ziel.serien or "[]"):
        serie = db.get(Event, sid)
        if serie is None:
            continue
        for i in expand_event(serie, von.replace(tzinfo=BERLIN), bis.replace(tzinfo=BERLIN)):
            s = i["start"].replace(tzinfo=None) if i["start"].tzinfo else i["start"]
            e = i["end"].replace(tzinfo=None) if i["end"].tzinfo else i["end"]
            if von <= s < bis:
                teile.append((s, e))
    return teile


def _serien_minuten(db: Session, ziel: Lernziel, von: datetime, bis: datetime) -> float:
    return sum((e - s).total_seconds() / 60 for s, e in _serien_intervalle(db, ziel, von, bis))


def gelernt_minuten(db: Session, ziel: Lernziel, jetzt: datetime | None = None) -> float:
    """Vorher Gelerntes plus abgehakte Sitzungen, gemessene Zeit und vergangene
    Serien-Vorkommen seit dem Beginn des Ziels.

    Seit 2026-11-15 zaehlt gemessene Zeit mit (Melder ueber `HabitQuelle`), und
    die drei Arten werden VEREINIGT statt addiert: wer waehrend des CompTIA-Abends
    in der Lernplattform uebt, hat eine Stunde gelernt und nicht zwei.
    """
    from backend import wochenbilanz
    from backend.scheduler import BERLIN

    jetzt = jetzt or datetime.now(BERLIN).replace(tzinfo=None)
    beginn = datetime.combine(_beginn(db, ziel), time.min)
    minuten = (ziel.stunden_vorher or 0) * 60
    serien = _serien_intervalle(db, ziel, beginn, jetzt)
    if ziel.habit_id:
        return minuten + wochenbilanz.getan_minuten(
            db, ziel.habit_id, beginn, max(jetzt, beginn), weitere=serien)
    return minuten + wochenbilanz.vereinigt_minuten(serien)


def _offene_tage(db: Session, ziel: Lernziel, ab: date) -> int:
    from backend import fokus

    tage = 0
    d = ab
    while d < ziel.pruefung:
        if not ziel.habit_id or not fokus.ruht(db, ziel.habit_id, d):
            tage += 1
        d += timedelta(days=1)
    return tage


def _kette(db: Session, ziel: Lernziel) -> list[Lernziel]:
    """Offene datierte Ziele derselben Gewohnheit bis einschliesslich `ziel`."""
    if ziel.pruefung is None or not ziel.habit_id:
        return [ziel]
    return [z for z in offen(db, ziel.habit_id)
            if z.pruefung is not None and (z.pruefung, z.created_at or datetime.min)
            <= (ziel.pruefung, ziel.created_at or datetime.min)] or [ziel]


def rechnung(db: Session, ziel: Lernziel, ab: date | None = None, bedarf_stunden: float | None = None,
             bedarf: dict[str, float] | None = None) -> dict:
    """Rest, Lernwochen und Pensum eines Ziels (ohne die Serien der Woche abzuziehen).

    `bedarf` (ziel_id -> Stunden) ersetzt den Bedarf einzelner Ziele der Kette
    (Regler), `bedarf_stunden` den dieses Ziels."""
    ueber = dict(bedarf or {})
    if bedarf_stunden is not None:
        ueber[ziel.id] = bedarf_stunden

    def _bedarf(z: Lernziel) -> float:
        return ueber.get(z.id, z.stunden_bedarf) * 60

    if ziel.pruefung is None:
        ab = max(ab or date.today(), _beginn(db, ziel))
        gelernt = gelernt_minuten(db, ziel)
        rest = max(0.0, _bedarf(ziel) - gelernt)
        return {"rest_minuten": rest, "gelernt_minuten": gelernt, "lerntage": None,
                "pensum_minuten": min(rest, (ziel.wochen_stunden or 0) * 60),
                "kette": 1}
    kette = _kette(db, ziel)
    erstes = kette[0]
    ab = max(ab or date.today(), _beginn(db, erstes))
    # Alles seit Beginn der Kette Gelernte, dazu das vorher Gelernte jedes Ziels.
    topf = gelernt_minuten(db, erstes) + sum((z.stunden_vorher or 0) * 60 for z in kette[1:])
    summe = 0.0
    rest_davor = 0.0
    for z in kette:
        summe += _bedarf(z)
        kette_rest = max(0.0, summe - topf)
        if z is ziel:
            break
        rest_davor = kette_rest
    rest = kette_rest - rest_davor
    tage = _offene_tage(db, ziel, ab)
    wochen = max(tage / 7, 1 / 7)
    return {"rest_minuten": rest, "gelernt_minuten": _bedarf(ziel) - rest, "lerntage": tage,
            "pensum_minuten": kette_rest / wochen, "kette": len(kette)}


def pensum_minuten(db: Session, habit_id: str, ab: date | None = None,
                   bedarf: dict[str, float] | None = None) -> float:
    """Wochenpensum der Gewohnheit: das engste Ziel der Kette entscheidet."""
    ziele = offen(db, habit_id)
    if not ziele:
        return 0.0
    datiert = [z for z in ziele if z.pruefung is not None]
    if not datiert:
        return rechnung(db, ziele[0], ab=ab, bedarf=bedarf)["pensum_minuten"]
    return max(rechnung(db, z, ab=ab, bedarf=bedarf)["pensum_minuten"] for z in datiert)


def pensum_geplant_minuten(db: Session, habit_id: str, ab: date | None = None,
                           bedarf: dict[str, float] | None = None) -> float:
    """Was der Planer anstrebt: Pensum plus Puffer, mindestens PENSUM_MINDEST_MINUTEN.

    Nur fuer datierte Ziele; ein Ziel mit Termin folgt hat ein vom Owner gesetztes
    Wochenpensum, das bleibt, wie es ist. Ohne Rest (alles gelernt) bleibt 0.
    """
    pensum = pensum_minuten(db, habit_id, ab=ab, bedarf=bedarf)
    if pensum <= 0 or not any(z.pruefung is not None for z in offen(db, habit_id)):
        return pensum
    return max(pensum * PENSUM_PUFFER, float(PENSUM_MINDEST_MINUTEN))


def datiertes_ziel_offen(db: Session) -> bool:
    """Gibt es irgendeine Gewohnheit mit datiertem offenem Ziel (Hobby-Abend gilt)?"""
    return any(z.pruefung is not None and z.habit_id for z in offen(db))


def wochenbedarf_minuten(db: Session, habit_id: str, woche_start: date) -> float:
    """Was die Gewohnheit diese Woche zusaetzlich zu den verknuepften Serien braucht."""
    ziel = aktuelles(db, habit_id)
    if ziel is None:
        return 0.0
    pensum = pensum_geplant_minuten(db, habit_id, ab=max(date.today(), woche_start))
    von = datetime.combine(max(date.today(), woche_start), time.min)
    bis = datetime.combine(woche_start + timedelta(days=7), time.min)
    serien = _serien_minuten(db, ziel, von, bis)
    # Nur der Teil der Woche, der noch offen ist und nicht in einer Fokusphase liegt.
    from backend import fokus
    offen = sum(1 for i in range(7) if (woche_start + timedelta(days=i)) >= date.today()
                and not fokus.ruht(db, habit_id, woche_start + timedelta(days=i)))
    return max(0.0, pensum * offen / 7 - serien)


def pruefungsphase_sichern(db: Session) -> list[Fokusphase]:
    """Je Gewohnheit mit datiertem Ziel eine Fokusphase bis zur naechsten Pruefung.

    Legt an oder passt das Ende an, loescht nie und laesst nichts ruhen (gewohnheiten
    und serien leer). Nur `fuell_gewohnheit` ist gesetzt, damit
    `scheduler._freie_tage_fuellen` freie Tage zuerst mit Lernbloecken fuellt.
    Schreibt per flush; der Aufrufer commitet. Gibt die betroffenen Phasen zurueck.

    Bewusst kein `fokus.anlegen`: das plant den Zeitraum sofort neu, und diese
    Funktion laeuft aus der Wochenplanung heraus.
    """
    from backend import fokus

    heute = date.today()
    letzte: dict[str, tuple[date, str]] = {}
    for z in offen(db):
        if z.pruefung is None or not z.habit_id or z.pruefung < heute:
            continue
        bisher = letzte.get(z.habit_id)
        if bisher is None or z.pruefung < bisher[0]:
            letzte[z.habit_id] = (z.pruefung, z.titel)
    if not letzte:
        return []
    phasen = (db.query(Fokusphase)
              .filter(Fokusphase.fuell_gewohnheit.in_(list(letzte)), Fokusphase.bis >= heute)
              .order_by(Fokusphase.von).all())
    je_habit: dict[str, Fokusphase] = {}
    for p in phasen:
        je_habit.setdefault(p.fuell_gewohnheit, p)
    ergebnis = []
    geaendert = False
    for habit_id, (bis, titel) in letzte.items():
        p = je_habit.get(habit_id)
        if p is None:
            p = Fokusphase(titel=f"{PRUEFUNGSPHASE_PRAEFIX}{titel}", von=heute, bis=bis,
                           gewohnheiten="[]", serien="[]", gesetzte_exdates="{}",
                           fuell_gewohnheit=habit_id)
            db.add(p)
            geaendert = True
        elif p.bis != bis:
            p.bis = bis
            if p.titel.startswith(PRUEFUNGSPHASE_PRAEFIX):
                p.titel = f"{PRUEFUNGSPHASE_PRAEFIX}{titel}"
            geaendert = True
        ergebnis.append(p)
    if geaendert:
        db.flush()
        fokus.cache_leeren(db)
    return ergebnis


def lernstand_setzen(db: Session, sub: str, quelle: str, hinweise: list[dict]) -> int:
    """Einschaetzung der Lernplattform je Kurs ablegen (`mandant_einstellungen`).

    Ein Hinweis traegt `kennung` (Kurs), `reife_prozent`, optional
    `bestehensgrenze`, `rest_minuten`, `grund`, `stand`. Ersetzt je Quelle und
    Kurs, andere Quellen bleiben. Gibt die Zahl der abgelegten Kurse zurueck.
    """
    from backend.mandant_einstellungen import wert_lesen, wert_setzen

    try:
        bestand = json.loads(wert_lesen(db, sub, LERNSTAND_SCHLUESSEL) or "{}")
    except ValueError:
        bestand = {}
    je_quelle = bestand.setdefault(quelle, {})
    n = 0
    for h in hinweise:
        kennung = str(h.get("kennung") or "").strip()
        if not kennung:
            continue
        je_quelle[kennung] = {
            "reife_prozent": h.get("reife_prozent"),
            "bestehensgrenze": h.get("bestehensgrenze"),
            "rest_minuten": h.get("rest_minuten"),
            "grund": h.get("grund"),
            "stand": h.get("stand") or datetime.now().isoformat(timespec="minutes"),
        }
        n += 1
    wert_setzen(db, sub, LERNSTAND_SCHLUESSEL, json.dumps(bestand))
    _cache(db).pop("lernstand", None)
    return n


def lernstand_fuer(db: Session, habit_id: str | None) -> dict | None:
    """Der Lernstand zur Gewohnheit ueber ihre Habit-Quellen (dienst, kennung).

    Mehrere Kurse derselben Gewohnheit: der mit dem hoechsten Rest zaehlt, die
    Reife ist der Mittelwert. Ohne Quelle oder ohne Hinweis None.
    """
    if not habit_id:
        return None
    from backend.mandant_einstellungen import wert_lesen
    from backend.tenant import _session_sub

    c = _cache(db)
    if "lernstand" not in c:
        try:
            c["lernstand"] = json.loads(wert_lesen(db, _session_sub(db), LERNSTAND_SCHLUESSEL) or "{}")
        except Exception:
            c["lernstand"] = {}
    bestand = c["lernstand"]
    if not bestand:
        return None
    quellen = db.query(HabitQuelle).filter(HabitQuelle.habit_id == habit_id).all()
    treffer = [(q.dienst, q.kennung, bestand.get(q.dienst, {}).get(q.kennung))
               for q in quellen if bestand.get(q.dienst, {}).get(q.kennung)]
    if not treffer:
        return None
    reifen = [t[2]["reife_prozent"] for t in treffer if t[2].get("reife_prozent") is not None]
    reste = [t[2]["rest_minuten"] for t in treffer if t[2].get("rest_minuten") is not None]
    return {
        "quelle": treffer[0][0],
        "kurse": [t[1] for t in treffer],
        "reife_prozent": round(sum(reifen) / len(reifen)) if reifen else None,
        "bestehensgrenze": treffer[0][2].get("bestehensgrenze"),
        "rest_minuten": max(reste) if reste else None,
        "grund": treffer[0][2].get("grund"),
        "stand": max(t[2].get("stand") or "" for t in treffer) or None,
    }


def _lernstand_zeile(db: Session, z: Lernziel, r: dict) -> dict | None:
    """Lernstand samt Bedarfsvorschlag fuer den Reiter: gelernt + geschaetzter Rest."""
    stand = lernstand_fuer(db, z.habit_id)
    if stand is None:
        return None
    if stand.get("rest_minuten") is not None:
        stand["bedarf_vorschlag_stunden"] = round(
            (r["gelernt_minuten"] + stand["rest_minuten"]) / 60 * 2) / 2
    else:
        stand["bedarf_vorschlag_stunden"] = None
    return stand


ERGEBNISSE = ("bestanden", "nicht_bestanden")
ERINNERUNG_MINUTEN = 15


def _zeile(db: Session, z: Lernziel, bedarf: dict[str, float] | None,
           kapazitaet_minuten_woche: float | None) -> dict:
    """`kapazitaet_minuten_woche` ist, was dieser Gewohnheit bleibt: die freie
    Zeit der Woche abzueglich der Pensen ANDERER Gewohnheiten mit Lernziel."""
    bedarf_stunden = (bedarf or {}).get(z.id)
    r = rechnung(db, z, bedarf=bedarf)
    machbar = kapazitaet_minuten_woche is None or r["pensum_minuten"] <= kapazitaet_minuten_woche + 1
    fruehestens = None
    if not machbar and kapazitaet_minuten_woche and z.pruefung is not None:
        kette_rest = r["pensum_minuten"] * max((r["lerntage"] or 0) / 7, 1 / 7)
        wochen = kette_rest / kapazitaet_minuten_woche
        fruehestens = (date.today() + timedelta(days=int(wochen * 7) + 1)).isoformat()
    return {
        "id": z.id, "titel": z.titel,
        "pruefung": z.pruefung.isoformat() if z.pruefung else None,
        "termin_offen": z.pruefung is None,
        "wochen_stunden": z.wochen_stunden,
        "stunden_bedarf": bedarf_stunden if bedarf_stunden is not None else z.stunden_bedarf,
        "stunden_vorher": z.stunden_vorher or 0,
        "gelernt_stunden": round(r["gelernt_minuten"] / 60, 1),
        "rest_stunden": round(r["rest_minuten"] / 60, 1),
        "pensum_stunden_woche": round(r["pensum_minuten"] / 60, 1),
        # Was der Planer anstrebt (Puffer, Untergrenze), siehe pensum_geplant_minuten.
        "pensum_geplant_stunden_woche": round(
            (pensum_geplant_minuten(db, z.habit_id, bedarf=bedarf) if z.habit_id
             else r["pensum_minuten"]) / 60, 1),
        # >1: das Pensum enthaelt fruehere Ziele derselben Gewohnheit (Kette).
        "kette": r["kette"],
        "lernstand": _lernstand_zeile(db, z, r),
        "kapazitaet_stunden_woche": (round(kapazitaet_minuten_woche / 60, 1)
                                     if kapazitaet_minuten_woche is not None else None),
        "lerntage": r["lerntage"], "machbar": machbar, "fruehestens": fruehestens,
        "habit_id": z.habit_id, "serien": json.loads(z.serien or "[]"),
        "erinnerung": z.erinnerung_id is not None,
        "erledigt": bool(z.erledigt), "ergebnis": z.ergebnis,
    }


def plan(db: Session, bedarf: dict[str, float] | None = None,
         kapazitaet_minuten_woche: float | None = None) -> list[dict]:
    """Alle offenen Ziele mit Pensum und Machbarkeit (fuer Liste und Regler).

    `bedarf` (ziel_id -> Stunden) rechnet Reglerstellungen, ohne zu speichern.
    Ist das Pensum groesser als die Kapazitaet, nennt `fruehestens` den
    Termin, der mit der verfuegbaren Zeit machbar waere (Owner-Wahl: erst
    Unwichtiges kuerzen, dann warnen; das Kuerzen macht budget.woche).
    Mehrere Gewohnheiten mit Lernziel teilen sich die freie Zeit: jedes Ziel
    wird gegen das gemessen, was die anderen uebrig lassen.
    """
    ziele = offen(db)
    pensen: dict[str, float] = {}
    if kapazitaet_minuten_woche is not None:
        for hid in {z.habit_id for z in ziele if z.habit_id}:
            pensen[hid] = pensum_minuten(db, hid, bedarf=bedarf)

    def _rest_kapazitaet(z: Lernziel) -> float | None:
        if kapazitaet_minuten_woche is None:
            return None
        andere = sum(m for hid, m in pensen.items() if hid != z.habit_id)
        return max(0.0, kapazitaet_minuten_woche - andere)

    return [_zeile(db, z, bedarf, _rest_kapazitaet(z)) for z in ziele]


def abgeschlossen(db: Session) -> list[dict]:
    """Erledigte und vergangene Ziele, juengste zuerst (Seite „Lernen“)."""
    offene = {z.id for z in offen(db)}
    fertig = [z for z in _alle(db) if z.id not in offene]
    fertig.sort(key=lambda z: z.pruefung or date.min, reverse=True)
    return [_zeile(db, z, None, None) for z in fertig]


def _erinnerung_anlegen(db: Session, ziel: Lernziel, ab: datetime | None, wochen: int) -> None:
    from backend.scheduler import BERLIN

    if ab is None:
        morgen = datetime.now(BERLIN).replace(tzinfo=None).date() + timedelta(days=1)
        ab = datetime.combine(morgen, time(15, 0))
    regel = "FREQ=WEEKLY" + (f";INTERVAL={wochen}" if wochen > 1 else "")
    ev = Event(calendar_id=TERMINE_CAL_ID, title=f"Prüfungstermin erfragen: {ziel.titel}",
               description="Vom Lernziel angelegt; endet, sobald der Termin eingetragen ist.",
               start=ab, end=ab + timedelta(minutes=ERINNERUNG_MINUTEN), all_day=False,
               recurrence_rule=regel)
    db.add(ev)
    db.flush()
    ziel.erinnerung_id = ev.id


def _erinnerung_beenden(db: Session, ziel: Lernziel) -> None:
    """Die Serie endet heute; vergangene Vorkommen bleiben im Kalender stehen."""
    from backend.recurrence import set_until
    from backend.scheduler import BERLIN

    if not ziel.erinnerung_id:
        return
    ev = db.get(Event, ziel.erinnerung_id)
    ziel.erinnerung_id = None
    if ev is None:
        return
    jetzt = datetime.now(BERLIN).replace(tzinfo=None)
    if ev.start >= jetzt:
        db.delete(ev)
    else:
        ev.recurrence_rule = set_until(ev.recurrence_rule or "FREQ=WEEKLY", jetzt)


def _pruefungstermin(db: Session, ziel: Lernziel) -> None:
    """Ganztagstermin am Pruefungstag anlegen oder verschieben."""
    ev = db.get(Event, ziel.termin_id) if ziel.termin_id else None
    if ev is None:
        ev = Event(calendar_id=TERMINE_CAL_ID, title=f"Prüfung: {ziel.titel} (Zieltermin)",
                   description="Vom Lernziel angelegt; Datum anpassen, sobald gebucht.",
                   all_day=True, start=datetime.combine(ziel.pruefung, time.min),
                   end=datetime.combine(ziel.pruefung + timedelta(days=1), time.min))
        db.add(ev)
        db.flush()
        ziel.termin_id = ev.id
        return
    ev.start = datetime.combine(ziel.pruefung, time.min)
    ev.end = datetime.combine(ziel.pruefung + timedelta(days=1), time.min)


def anlegen(db: Session, titel: str, pruefung: date | None, stunden_bedarf: float,
            habit_id: str | None, serien: list[str] | None = None,
            stunden_vorher: float = 0.0, termin: bool = True,
            wochen_stunden: float | None = None, erinnerung_wochen: int | None = 1,
            erinnerung_ab: datetime | None = None) -> Lernziel:
    """Ohne `pruefung` ist es ein Ziel mit Termin folgt: Pensum `wochen_stunden`,
    dazu (wenn `erinnerung_wochen`) die Serie „Prüfungstermin erfragen“."""
    if pruefung is None and not wochen_stunden:
        raise ValueError("Ohne Prüfungstermin braucht das Ziel Stunden pro Woche.")
    ziel = Lernziel(titel=titel, pruefung=pruefung, stunden_bedarf=stunden_bedarf,
                    stunden_vorher=stunden_vorher, habit_id=habit_id,
                    serien=json.dumps(serien or []), wochen_stunden=wochen_stunden)
    if pruefung is not None and termin:
        _pruefungstermin(db, ziel)
    if pruefung is None and erinnerung_wochen:
        _erinnerung_anlegen(db, ziel, erinnerung_ab, erinnerung_wochen)
    db.add(ziel)
    db.flush()
    cache_leeren(db)
    pruefungsphase_sichern(db)
    db.commit()
    cache_leeren(db)
    return ziel


def _termin_zuruecknehmen(db: Session, ziel: Lernziel, erinnerung_wochen: int) -> None:
    """Datum weg, zurueck zu Termin folgt: Wochenpensum statt Hochrechnung.

    Der vom Ziel angelegte Pruefungstermin faellt mit, sonst stuende ein Tag im
    Kalender, der nicht mehr gilt. Die Erinnerungsserie kommt wieder, wenn sie
    nicht ohnehin laeuft.
    """
    if not ziel.wochen_stunden:
        raise ValueError("Ohne Prüfungstermin braucht das Ziel Stunden pro Woche.")
    ev = db.get(Event, ziel.termin_id) if ziel.termin_id else None
    if ev is not None:
        db.delete(ev)
    ziel.termin_id = None
    ziel.pruefung = None
    if not ziel.erinnerung_id and not ziel.erledigt:
        _erinnerung_anlegen(db, ziel, None, erinnerung_wochen)


def aendern(db: Session, ziel: Lernziel, **felder) -> Lernziel:
    for k in ("titel", "stunden_bedarf", "stunden_vorher", "wochen_stunden"):
        if felder.get(k) is not None:
            setattr(ziel, k, felder[k])
    if felder.get("serien") is not None:
        ziel.serien = json.dumps(felder["serien"])
    if felder.get("termin_offen") and felder.get("pruefung") is not None:
        raise ValueError("Entweder ein Datum oder Termin folgt, nicht beides.")
    if felder.get("pruefung") is not None:
        ziel.pruefung = felder["pruefung"]
        _pruefungstermin(db, ziel)
        _erinnerung_beenden(db, ziel)
    elif felder.get("termin_offen") and ziel.pruefung is not None:
        _termin_zuruecknehmen(db, ziel, felder.get("erinnerung_wochen") or 1)
    if felder.get("ergebnis") is not None:
        if felder["ergebnis"] not in ERGEBNISSE:
            raise ValueError(f"Ergebnis muss eines von {ERGEBNISSE} sein.")
        ziel.ergebnis = felder["ergebnis"]
        ziel.erledigt = True
    elif felder.get("erledigt") is not None:
        ziel.erledigt = felder["erledigt"]
        if not ziel.erledigt:
            ziel.ergebnis = None
    if ziel.erledigt:
        _erinnerung_beenden(db, ziel)
    db.flush()
    cache_leeren(db)
    pruefungsphase_sichern(db)
    db.commit()
    cache_leeren(db)
    return ziel


def loeschen(db: Session, ziel: Lernziel) -> None:
    """Die Erinnerungsserie endet mit; der Pruefungstermin bleibt stehen (wie bisher)."""
    _erinnerung_beenden(db, ziel)
    db.delete(ziel)
    db.commit()
    cache_leeren(db)
