"""Papierkorb: Geloeschtes 30 Tage aufheben, mit derselben Kennung zurueckholen.

Entscheid 2026-11-06, ausgerollt ab 2026-11-21: Loeschen heisst in allen
Apps gleich „Rueckgaengig-Leiste plus 30 Tage Papierkorb". Hier liegt nur die
Mechanik; welche Zeilen ein Dienst ablegt und was beim Zurueckholen nachzuziehen
ist (Belegung im Kalender, wartende Aufgaben, Fotos), entscheidet der Dienst.

Drei Regeln, die man den Aufrufern nicht ansieht:

* **Eigene Tabelle statt Loeschmarke.** Die Zeile wird wie bisher geloescht und
  als JSON abgelegt. Keine Leseroute muss lernen, Geloeschtes auszublenden; eine
  vergessene haette es sonst weiter gezeigt (Begruendung wie bei den Notizen).
* **Dieselbe Kennung.** `zeile_als_dict` nimmt alle Spalten mit, auch die
  Kennung, und `dict_als_zeile` setzt sie zurueck. Fremde Verweise (Notizen auf
  eine Aufgabe, ProjectDeck auf eine Aufgabe, Fotos auf eine Sache) zeigen nach
  dem Zurueckholen wieder auf etwas.
* **Bereinigt wird ueber alle Konten**, beim Start und dann taeglich
  (`taeglich`). Bis 2026-11-21 raeumten Notizen und Kontakte nur beim Oeffnen
  der Liste auf, und nur fuer das eigene Konto: wer die Liste nie oeffnete,
  behielt Geloeschtes unbegrenzt.

⚠️ Byte-gleiche Kopie als `papierkorb_mechanik.py` in den nativen Diensten
(kalender, lager), die ohne dieses Repo baubar bleiben muessen; gleiche Lage wie
`konto_mechanik.py`. Deshalb nur Standardbibliothek und SQLAlchemy.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Date, DateTime, delete, inspect

log = logging.getLogger(__name__)

TAGE = 30
#: Tagestakt der Bereinigung; der erste Lauf kurz nach dem Start.
TAKT_S = 24 * 3600
ERSTER_LAUF_S = 60


def _jetzt() -> datetime:
    return datetime.now(timezone.utc)


def zeile_als_dict(objekt: Any) -> dict:
    """Alle Spaltenwerte einer ORM-Zeile, Datum und Zeit als ISO-Text."""
    aus: dict = {}
    for spalte in inspect(objekt).mapper.column_attrs:
        wert = getattr(objekt, spalte.key)
        if isinstance(wert, (datetime, date)):
            wert = wert.isoformat()
        aus[spalte.key] = wert
    return aus


def dict_als_zeile(modell: type, daten: dict) -> Any:
    """Gegenstueck: eine neue ORM-Zeile mit denselben Werten, auch der Kennung.

    Unbekannte Schluessel (eine Spalte, die es nicht mehr gibt) fallen weg; eine
    neue Spalte bekommt ihre Vorgabe. So bleibt ein Eintrag zurueckholbar, auch
    wenn sich das Modell in den 30 Tagen geaendert hat.
    """
    werte: dict = {}
    for spalte in inspect(modell).column_attrs:
        if spalte.key not in daten:
            continue
        wert = daten[spalte.key]
        typ = spalte.columns[0].type
        if isinstance(wert, str) and isinstance(typ, DateTime):
            wert = datetime.fromisoformat(wert)
        elif isinstance(wert, str) and isinstance(typ, Date):
            wert = date.fromisoformat(wert[:10])
        werte[spalte.key] = wert
    return modell(**werte)


def ablegen(db, papierkorb: type, *, owner_sub: str, art: str, alte_id: Any, titel: str,
            daten: dict) -> Any:
    """Einen Eintrag anlegen. `daten` ist JSON-faehig (meist `zeile_als_dict` plus Zusatz)."""
    eintrag = papierkorb(
        owner_sub=owner_sub,
        art=art,
        alte_id=str(alte_id),
        titel=(titel or "")[:300],
        daten=json.dumps(daten, ensure_ascii=False, default=str),
        geloescht_am=_jetzt(),
    )
    db.add(eintrag)
    return eintrag


def daten_von(eintrag: Any) -> dict:
    return json.loads(eintrag.daten or "{}")


def frist_ende(eintrag: Any, tage: int = TAGE) -> datetime:
    geloescht = eintrag.geloescht_am
    if geloescht.tzinfo is None:
        geloescht = geloescht.replace(tzinfo=timezone.utc)
    return geloescht + timedelta(days=tage)


def abgelaufene(db, papierkorb: type, tage: int = TAGE, jetzt: datetime | None = None) -> list:
    """Eintraege aller Konten, deren Frist um ist (fuer Aufraeumarbeiten vor dem Loeschen)."""
    grenze = (jetzt or _jetzt()) - timedelta(days=tage)
    return list(
        db.query(papierkorb)
        .filter(papierkorb.geloescht_am < _ohne_zone_falls(db, grenze))
        .execution_options(skip_tenant=True)
        .all()
    )


def bereinigen(db, papierkorb: type, tage: int = TAGE, jetzt: datetime | None = None) -> int:
    """Abgelaufene Eintraege aller Konten entfernen. Gibt die Anzahl zurueck."""
    grenze = (jetzt or _jetzt()) - timedelta(days=tage)
    ergebnis = db.execute(
        delete(papierkorb)
        .where(papierkorb.geloescht_am < _ohne_zone_falls(db, grenze))
        .execution_options(skip_tenant=True)
    )
    return ergebnis.rowcount or 0


def _ohne_zone_falls(db, grenze: datetime) -> datetime:
    # SQLite speichert DateTime ohne Zone als Text; ein Vergleich mit einem
    # zonierten Wert vergleicht dort Zeichenketten mit "+00:00" am Ende. UTC
    # ohne Zone vergleicht richtig, solange alle Eintraege in UTC stehen.
    try:
        if db.get_bind().dialect.name == "sqlite":
            return grenze.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        pass
    return grenze


async def taeglich(lauf: Callable[[], int], name: str) -> None:
    """Fuer den Lebenszyklus eines Dienstes: `lauf` beim Start und dann taeglich.

    `lauf` oeffnet seine eigene Sitzung und gibt die Zahl entfernter Eintraege
    zurueck. Ein Fehler beendet die Schleife nicht; er steht im Log, und der
    naechste Tag versucht es wieder.
    """
    await asyncio.sleep(ERSTER_LAUF_S)
    while True:
        try:
            anzahl = await asyncio.to_thread(lauf)
            if anzahl:
                log.info("papierkorb.bereinigt dienst=%s anzahl=%s", name, anzahl)
        except Exception:  # noqa: BLE001
            log.exception("papierkorb.bereinigung_gescheitert dienst=%s", name)
        await asyncio.sleep(TAKT_S)
