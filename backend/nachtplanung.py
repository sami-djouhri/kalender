"""Jede Nacht laufende und naechste Woche neu planen (Entscheid 2026-11-13).

Anlass, gemessen am 13.11.: die Sitzungen der KW 47 stammten vom 08.11. Seither
waren Pausen, „nichts vor der Arbeit" und das Fuellen freier Tage ausgerollt,
aber nichts plante die Woche neu. Montag bis Mittwoch lag Sport um 06:30 bis
06:51 bei Abfahrt 06:42, Freitag mitten im Schulweg.

Neu gelegt werden nur offene, nicht festgepinnte Vorschlaege; angenommene,
erledigte und gepinnte Sitzungen bleiben, wie bei jedem `schedule_week`. Der
Lauf kommt nach den Wegen (ab 04:00), damit die frisch geplanten Wege schon als
belegt zaehlen. Nur fuer den Owner, wie die uebrigen Automatiken des Runners
(SAGKAL-011). Idempotent ueber `SecretaryRun` (kind `nachtplanung`).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from backend.config import settings

AB_STUNDE = 4
KIND = "nachtplanung"


def run_nachtplanung_tick(jetzt: datetime | None = None) -> dict | None:
    from backend import scheduler
    from backend.assistant import _already_ran, _mark_ran, _owner_session

    owner = settings.DEFAULT_OWNER_SUB
    if not owner:
        return None
    jetzt = jetzt or datetime.now(ZoneInfo("Europe/Berlin"))
    if jetzt.hour < AB_STUNDE:
        return None
    heute = jetzt.date()
    db = _owner_session()
    try:
        if _already_ran(db, owner, heute, KIND):
            return None
        montag = scheduler._week_start_from_date(heute)
        neu = 0
        try:
            verpasst = scheduler.verpasste_markieren(db, jetzt)
            for woche in (montag, montag + timedelta(days=7)):
                neu += scheduler.schedule_week(db, woche)
            db.commit()
        except Exception as exc:
            # Trotzdem als gelaufen markieren: sonst versuchte der Runner es
            # jede Minute erneut, je Lauf Sekunden bei 0,25 CPU. Der Fehler
            # steht im Log (der Runner protokolliert ihn) und im Marker.
            db.rollback()
            _mark_ran(db, owner, heute, KIND, f"fehlgeschlagen: {exc!r}"[:200])
            raise
        _mark_ran(db, owner, heute, KIND, f"{neu} Sitzungen in 2 Wochen, {verpasst} verpasst")
        return {"sitzungen": neu, "verpasst": verpasst}
    finally:
        db.close()
