"""Anstrengung einer Gewohnheit: leicht, mittel oder anstrengend (seit 2026-12-05).

Owner-Wahl 05.12.: drei Stufen statt einer Skala 1-10, optional an der
Gewohnheit. Fehlt der Owner-Wert, ist sie aus der Kategorie vorbelegt, damit
fast nie jemand etwas eintragen muss. Der Planer nutzt sie an zwei Stellen:

* **Ruhige Zeit**: in den letzten `budget.RUHIGE_ZEIT_MINUTEN` vor der
  Bettvorbereitung liegt nur Leichtes (Film, Serie, Lesen), nichts
  Anstrengendes oder Wichtiges mehr.
* **Tageszeit**: Anstrengendes bevorzugt vor `ANSTRENGEND_BIS`, Leichtes ab
  `LEICHT_AB` (weich, wie die Energie der Aufgaben in `scheduler._slot_pref_score`).

Aufgaben tragen dieselbe Bedeutung schon als `energy_required`
(hoch = anstrengend, niedrig = leicht); ihr Feld bleibt, wie es ist.
"""
from __future__ import annotations

STUFEN = ("leicht", "mittel", "anstrengend")

JE_KATEGORIE = {
    "sport": "anstrengend",
    "lernen": "mittel",
    "hobby": "leicht",
    "lesen": "leicht",
    "sonstige": "mittel",
}

#: Weiche Tageszeiten (Stunde, Minute).
ANSTRENGEND_BIS = (14, 0)
LEICHT_AB = (14, 0)


def wirksam(habit) -> str:
    """Owner-Wert, sonst aus der Kategorie; immer eine der drei Stufen."""
    eigen = getattr(habit, "anstrengung", None)
    if eigen in STUFEN:
        return eigen
    return JE_KATEGORIE.get(getattr(habit, "category", None) or "sonstige", "mittel")


def darf_in_ruhige_zeit(habit) -> bool:
    """Darf eine Sitzung in die ruhige Zeit vor der Bettvorbereitung?"""
    return wirksam(habit) == "leicht"
