"""Wer erinnert: die App auf dem Handy oder ntfy als Rueckfall.

Entscheid 2026-11-08 (ZIELBILD 75): „ntfy nur bei Ausfaellen,
Alltags-Erinnerungen als Push der Kalender-App". Die App stellt Termin-,
Sitzungs- und Bett-Erinnerungen lokal aus dem Bootstrap und quittiert hier,
bis wann sie das getan hat (`POST /api/mobile/erinnerungen`).

**Die Quittung laeuft ab, statt dass ein Schalter umgelegt wird.** Ein
Schalter „App erinnert" bliebe stehen, wenn das Handy kaputt geht oder die App
verschwindet, und dann erinnerte gar nichts mehr - leise. So greift ntfy
nach `geplant_bis` von selbst wieder, und genau das heisst „nur bei Ausfall".
Die Frist ist auf HOECHSTENS_STUNDEN gedeckelt: eine App, die „bis naechsten
Monat" meldet und morgen deinstalliert wird, darf ntfy nicht so lange stumm
schalten.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from backend.config import settings
from backend.mandant_einstellungen import wert_lesen, wert_setzen

BERLIN = ZoneInfo("Europe/Berlin")
SCHLUESSEL = "app_erinnerungen_bis"
SCHLUESSEL_JAHRESTAGE = "app_jahrestage_bis"
HOECHSTENS_STUNDEN = 48


def _berlin(dt: datetime) -> datetime:
    return dt.replace(tzinfo=BERLIN) if dt.tzinfo is None else dt.astimezone(BERLIN)


def quittieren(db: Session, sub: str, geplant_bis: datetime, jetzt: datetime | None = None,
               schluessel: str = SCHLUESSEL) -> datetime:
    jetzt = _berlin(jetzt or datetime.now(BERLIN))
    bis = min(_berlin(geplant_bis), jetzt + timedelta(hours=HOECHSTENS_STUNDEN))
    wert_setzen(db, sub, schluessel, bis.isoformat())
    return bis


def app_uebernimmt(db: Session, zeitpunkt: datetime, sub: str | None = None,
                   schluessel: str = SCHLUESSEL) -> bool:
    """Hat die App fuer diesen Zeitpunkt eine Erinnerung zugesagt?

    Die ntfy-Wege laufen nur fuer den Owner, deshalb ist er die Vorgabe.
    Fehler beim Lesen heissen „nein": im Zweifel lieber doppelt erinnern als gar nicht.
    """
    try:
        wert = wert_lesen(db, sub or settings.DEFAULT_OWNER_SUB, schluessel)
        if not wert:
            return False
        return _berlin(zeitpunkt) <= _berlin(datetime.fromisoformat(wert))
    except Exception:
        return False
