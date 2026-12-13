"""Bildschirmzeit vom Handy und die gemessenen Bloecke fuer die Anzeige.

Die Kalender-App liest am Telefon, welche App wie lange im Vordergrund war
(Android `UsageStatsManager`), und schickt das hierher. Seit 2026-12-04.

Warum ein eigener Eingang neben `/api/zeit/ingest`
--------------------------------------------------
Der Melder-Eingang verlangt einen Token je Quelle, weil ein Geraet ohne Anmeldung
schreibt. Die App ist angemeldet: sie spricht den BFF mit ihrer Sitzung, und der
Mandant kommt signiert an. Ein Melder-Token auf dem Telefon waere ein zweiter
Schluessel neben der Anmeldung, und zwar einer, der nicht ablaeuft. Hier gilt
deshalb die normale Anmeldung, und die Quelle ist fest `handy`: wer angemeldet
ist, schreibt seine eigene Bildschirmzeit und nichts anderes.

Was das Telefon verlaesst (Entscheid 04.12.)
--------------------------------------------------
Mit Namen nur Apps, die der Owner in der App ausdruecklich benennt oder einer
Gewohnheit zuordnet; alle uebrigen nur als Android-Kategorie
(`kategorie:video`). Die Liste der installierten Apps kommt so nie auf den
Server. Das entscheidet das Telefon, hier wird nur die Form geprueft: eine
Kennung, die weder Paketname noch Kategorie noch eine der festen Regeln ist,
wird abgelehnt statt still gespeichert.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from backend.models import Habit, HabitQuelle, ZeitIst
from backend.tagesdecke import ARTEN
from backend.wanduhr import als_wanduhr
from backend.wochenbilanz import ZAEHLENDE_STAENDE
from backend.zeit_ingest import IngestFehler, _als_zeitpunkt, stapel_aufnehmen
from backend.zeitschnitt import LUECKE_MINUTEN, mindestdauer, vereinigen, zuschneiden

QUELLE = "handy"

MAX_EINTRAEGE = 2000
MAX_NACHLAUF_TAGE = 14

# Paketname (`com.duolingo`), Android-Kategorie (`kategorie:video`) oder eine feste
# Regel der App (`homelab`: Termux bei aktivem VPN). Mehr kennt der Melder nicht.
_KENNUNG = re.compile(r"^(?:[a-zA-Z][\w]*(?:\.[a-zA-Z_][\w]*)+|kategorie:[a-z_]{1,30}|homelab)$")


def _jetzt() -> datetime:
    return als_wanduhr(datetime.now().astimezone())


def aufnehmen(db: Session, eintraege: list[dict], fenster_von=None, fenster_bis=None) -> dict:
    """Bildschirmzeit aufnehmen. Quelle, Stand und Pruefung legt der Dienst fest.

    Idempotent ueber `extern_id` wie jeder Melder: die App schickt einen noch
    laufenden Abschnitt mit demselben Beginn spaeter erneut, dann wird er
    verlaengert statt verdoppelt.

    Mit `fenster_von`/`fenster_bis` ist der Stapel der **ganze Stand** dieses
    Zeitraums: Handy-Zeilen darin, die nicht mehr gemeldet werden, fallen weg.
    Der Grund ist die Umbenennung. Benennt der Owner YouTube nachtraeglich, kommt
    dieselbe Stunde beim naechsten Abgleich als `com.google.android.youtube@…`
    statt als `kategorie:video@…`; ohne Ersetzen stuenden beide da und die Stunde
    zaehlte doppelt. Ohne Fenster bleibt es beim reinen Hinzufuegen, ebenso
    wenn eine Zeile abgelehnt wurde (Antwort `ersetzt: false`).
    """
    if len(eintraege) > MAX_EINTRAEGE:
        raise IngestFehler(f"Hoechstens {MAX_EINTRAEGE} Eintraege je Aufruf")
    jetzt = _jetzt()
    frueheste = jetzt - timedelta(days=MAX_NACHLAUF_TAGE)
    gepruefte: list[dict] = []
    fehler: list[dict] = []
    for index, roh in enumerate(eintraege):
        try:
            kennung = (roh.get("taetigkeit") or "").strip()
            if not _KENNUNG.match(kennung):
                raise IngestFehler(f"Kennung {kennung!r} ist weder Paketname noch Kategorie")
            art = (roh.get("art") or "handy").strip()
            if art not in ARTEN:
                raise IngestFehler(f"Unbekannte Art '{art}'")
            start = als_wanduhr(_als_zeitpunkt(roh.get("start"), "start"))
            ende = als_wanduhr(_als_zeitpunkt(roh.get("ende"), "ende"))
            if ende > jetzt + timedelta(minutes=5):
                raise IngestFehler("'ende' liegt in der Zukunft")
            if start < frueheste:
                raise IngestFehler(f"Aelter als {MAX_NACHLAUF_TAGE} Tage")
            extern_id = (roh.get("extern_id") or "").strip()
            if not extern_id or len(extern_id) > 200:
                raise IngestFehler("'extern_id' fehlt oder ist zu lang")
            titel = (roh.get("titel") or "").strip()[:300] or None
        except IngestFehler as problem:
            fehler.append({"index": index, "meldung": str(problem)})
            continue
        gepruefte.append({
            "quelle": QUELLE, "taetigkeit": kennung, "art": art,
            "start": start, "ende": ende, "extern_id": extern_id,
            "titel": titel, "bestaetigt": "automatisch",
            # Gewohnheits-Apps sind genau (eine Minute Duolingo ist eine Minute
            # Lernen), alles andere nicht: ein Blick auf YouTube ist kein Block.
            # Die Schwelle setzt der Zuschnitt (`zeitschnitt.mindestdauer`).
            "genau": bool(roh.get("genau", False)),
        })
    mit_fenster = fenster_von is not None and fenster_bis is not None
    if mit_fenster:
        f_von = als_wanduhr(_als_zeitpunkt(fenster_von, "fenster_von"))
        f_bis = als_wanduhr(_als_zeitpunkt(fenster_bis, "fenster_bis"))
        if f_bis <= f_von or (f_bis - f_von) > timedelta(days=MAX_NACHLAUF_TAGE):
            raise IngestFehler("Fenster unbrauchbar (leer oder laenger als die Nachlaufzeit)")
    ergebnis = stapel_aufnehmen(db, gepruefte)
    entfernt = 0
    # Ersetzt wird nur, wenn der ganze Stapel angenommen wurde. Eine abgelehnte
    # Zeile fehlt sonst in `bleiben`, und ihr bisheriger Stand fiele weg; ein ganz
    # ungueltiger Stapel leerte das Fenster. Bei Ablehnungen wird nur hinzugefuegt
    # (`ersetzt: false`). Ein gueltiges leeres Fenster bleibt ein Ersetzen.
    ersetzt = mit_fenster and not fehler and not ergebnis["fehler"]
    if ersetzt:
        # Kennungen des Stapels samt Tagessuffix, wie `eintrag_aufnehmen` sie bildet.
        bleiben = {e["extern_id"] for e in gepruefte}
        for zeile in (
            db.query(ZeitIst)
            .filter(ZeitIst.quelle == QUELLE, ZeitIst.start >= f_von, ZeitIst.start < f_bis)
            .all()
        ):
            # Beide Formen pruefen: geschrieben wird jetzt vor dem Abraeumen, eine
            # Kennung mit eigenem `#` darf ihre eben geschriebene Zeile nicht verlieren.
            if zeile.extern_id not in bleiben and zeile.extern_id.split("#", 1)[0] not in bleiben:
                db.delete(zeile)
                entfernt += 1
        db.commit()
    ergebnis["entfernt"] = entfernt
    ergebnis["ersetzt"] = ersetzt
    # Indizes der Vorpruefung zuerst; die des Stapels zaehlen in der gekuerzten Liste.
    ergebnis["abgelehnt"] += len(fehler)
    ergebnis["fehler"] = fehler + ergebnis["fehler"]
    return ergebnis


def _ohne_zone(t: datetime) -> datetime:
    return t.replace(tzinfo=None) if t.tzinfo else t


def _handy_bloecke(zeilen, titel: dict, gewohnheit: dict) -> list[dict]:
    """Die Bildschirmzeit des Handys als wenige Bloecke mit Anteilen.

    Owner 04.12.: am Handy wird staendig zwischen Apps gewechselt, in der Woche
    zaehlt deshalb nur „Handy" als Ganzes. Je App ein Streifen hiess bei 150
    Abschnitten am Tag zwanzig Splitter, die sich nach dem Ueberbruecken auch noch
    gegenseitig ueberdeckten, obwohl am Telefon nie zwei Apps zugleich vorne sind.
    Verbunden wird wie im Zuschnitt (Luecke bis `LUECKE_MINUTEN`), gezaehlt nur die
    gemessene Vordergrundzeit; welche Apps darin lagen, steht in `anteile`.
    """
    roh = sorted((_ohne_zone(z.start), _ohne_zone(z.end), z) for z in zeilen)
    gruppen: list[list] = []
    for start, ende, z in roh:
        if gruppen and (start - gruppen[-1][-1][1]).total_seconds() / 60 <= LUECKE_MINUTEN:
            gruppen[-1].append((start, max(ende, gruppen[-1][-1][1]), z))
        else:
            gruppen.append([(start, ende, z)])

    bloecke = []
    for gruppe in gruppen:
        genau = any(bool(z.genau) for _, _, z in gruppe)
        minuten_je: dict[tuple[str, str], float] = {}
        for _, _, z in gruppe:
            k = (z.art, z.taetigkeit or "")
            minuten_je[k] = minuten_je.get(k, 0) + (
                _ohne_zone(z.end) - _ohne_zone(z.start)).total_seconds() / 60
        gesamt = sum((e - s).total_seconds() for s, e in vereinigen(
            (_ohne_zone(z.start), _ohne_zone(z.end)) for _, _, z in gruppe)) / 60
        if gesamt < mindestdauer(genau):
            continue
        anteile = []
        for (art, kennung), minuten in sorted(minuten_je.items(), key=lambda x: -x[1]):
            habit = gewohnheit.get((QUELLE, kennung))
            anteile.append({
                "titel": titel.get((QUELLE, kennung), (None, None))[1] or kennung,
                "art": art,
                "minuten": int(round(minuten)),
                "habit_id": habit[0] if habit else None,
                "habit_name": habit[1] if habit else None,
            })
        # Ein Ziel traegt der Block nur, wenn es ihn ueberwiegend fuellt: zehn
        # Minuten Duolingo in einer Stunde Social sind keine Stunde Sprachen.
        fuehrend = anteile[0] if anteile and anteile[0]["minuten"] * 2 >= gesamt else None
        ziel = fuehrend if fuehrend and fuehrend["habit_id"] else None
        bloecke.append({
            "start": gruppe[0][0].isoformat(timespec="minutes"),
            "ende": max(e for _, e, _ in gruppe).isoformat(timespec="minutes"),
            "minuten": int(gesamt),
            "art": "handy",
            "art_name": ARTEN["handy"],
            "quelle": QUELLE,
            "taetigkeit": "",
            "titel": ARTEN["handy"],
            "habit_id": ziel["habit_id"] if ziel else None,
            "habit_name": ziel["habit_name"] if ziel else None,
            "spur": "handy",
            "anteile": anteile,
        })
    return bloecke


def ist_bloecke(db: Session, von: date, bis: date) -> list[dict]:
    """Was gemessen wurde, zugeschnitten wie in der Bilanz: die Bloecke fuer das Raster.

    Derselbe Zuschnitt wie `wochenbilanz`, nicht ein eigener. Zeigte das Raster
    rohe Abschnitte, saehe man dreissig Zweiminuten-Splitter, und die Summe im
    Raster wiche von der im Reiter Zeit ab: zwei Zahlen fuer dieselbe Stunde.

    Die Gewohnheit steht dabei, wenn eine Quelle des Blocks einer zugeordnet ist,
    damit die Oberflaeche „Sprachen (Duolingo)" schreiben kann statt nur des
    Paketnamens.

    Zwei Spuren (`spur`, seit 2026-12-04): `handy` sind die zusammengefassten
    Bloecke des Telefons (`_handy_bloecke`), `taetigkeit` alles, was ein Melder
    oder der Timer gemeldet hat. Sie liegen bewusst nebeneinander und nicht in
    einer Spur: YouTube am Handy waehrend eines Spiels am Laptop ist kein
    Widerspruch, und uebereinander gezeichnet verdeckte der eine den anderen.
    """
    zeilen = (
        db.query(ZeitIst)
        .filter(
            ZeitIst.date >= von,
            ZeitIst.date <= bis,
            ZeitIst.bestaetigt.in_(ZAEHLENDE_STAENDE),
        )
        .all()
    )
    titel: dict[tuple[str, str], tuple[datetime, str]] = {}
    for z in zeilen:
        if z.titel:
            schluessel = (z.quelle, z.taetigkeit or "")
            bisher = titel.get(schluessel)
            if bisher is None or _ohne_zone(z.start) > bisher[0]:
                titel[schluessel] = (_ohne_zone(z.start), z.titel)

    gewohnheit: dict[tuple[str, str], tuple[str, str]] = {}
    for quelle, habit in (
        db.query(HabitQuelle, Habit).join(Habit, Habit.id == HabitQuelle.habit_id).all()
    ):
        gewohnheit[(quelle.dienst, quelle.kennung)] = (habit.id, habit.name)

    bloecke = _handy_bloecke([z for z in zeilen if z.quelle == QUELLE], titel, gewohnheit)
    for s in zuschneiden([z for z in zeilen if z.quelle != QUELLE]):
        schluessel = (s.quelle, s.taetigkeit or "")
        habit = gewohnheit.get(schluessel)
        bloecke.append({
            "start": _ohne_zone(s.start).isoformat(timespec="minutes"),
            "ende": _ohne_zone(s.ende).isoformat(timespec="minutes"),
            "minuten": s.minuten,
            "art": s.art,
            "art_name": ARTEN.get(s.art, s.art),
            "quelle": s.quelle,
            "taetigkeit": s.taetigkeit or "",
            "titel": titel.get(schluessel, (None, None))[1] or s.taetigkeit or ARTEN.get(s.art, s.art),
            "habit_id": habit[0] if habit else None,
            "habit_name": habit[1] if habit else None,
            "spur": "taetigkeit",
            "anteile": [],
        })
    bloecke.sort(key=lambda b: b["start"])
    return bloecke
