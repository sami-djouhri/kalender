"""Waechter fuer stille Melder: wie lange schweigt ein Melder, und wie lange darf er?

Entscheid fuer den Vollausbau: die Frist steht nicht als zweite Zahl in
einer Alarmregel, sondern wird aus dem Wochenziel abgeleitet, auf das der Melder
zaehlt. Ein Ziel mit zehn Sitzungen je Woche (Lagerlogistik) darf nach drei Tagen
Stille auffallen, eines mit einer Sitzung (Lesen) erst nach zwei Wochen.

Ausgegeben ueber `/metrics` als zwei Reihen je Melder, die Regel vergleicht sie
(`docker/monitoring/prometheus/alerts.kalender-melder.yml`):

* `kalender_zeit_melder_stille_sekunden{quelle}`: seit der juengsten Meldung,
  oder seit dem Start des Dienstes, wenn der Melder noch nie geliefert hat.
* `kalender_zeit_melder_frist_sekunden{quelle}`: was das Wochenziel erlaubt.

Nur Melder mit eigenem Token (`ZEIT_INGEST_TOKENS`) UND einem aktiven Ziel,
dazu das Telefon (`handy`, feste Frist [HANDY_FRIST_S], sobald es einmal gemeldet hat).
Ohne Token kann ein Melder gar nicht liefern, das ist der Ausgangszustand und kein
Ausfall. Ohne Ziel erwartet niemand etwas von ihm.

Der Dienststart als Ersatz fuer „nie geliefert": ein neuer Token wirkt erst nach
einem Neustart (env_file), also zaehlt die Stille ab dem Moment, in dem der Melder
haette liefern koennen. Ein Neustart setzt diese Uhr zurueck, aber nur fuer Melder
ohne eine einzige Meldung.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.models import Habit, HabitQuelle, ZeitIst
from backend.zeit_ingest import melder_tokens

TAG_S = 24 * 3600
#: Stille ueber so viele erwartete Abstaende faellt auf.
ABSTAENDE = 3
FRIST_MIN_S = 3 * TAG_S
FRIST_MAX_S = 14 * TAG_S

DIENST_START = time.time()

#: Das Telefon (Quelle `handy`, backend/handyzeit.py) hat keinen Melder-Token,
#: es meldet mit der App-Anmeldung stuendlich, aber nur mit Netz zuhause oder
#: Tunnel. Eine Nacht ohne Nutzung bringt keine neue Zeile; erst zwoelf Stunden
#: Stille sind auffaellig. Eigene Regel `KalenderHandyStill` (info).
HANDY_QUELLE = "handy"
HANDY_FRIST_S = 12 * 3600


def frist_sekunden(ziele: list[Habit]) -> int | None:
    """Die Frist aus den Wochenzielen eines Melders.

    Sitzungen je Woche = Wochenstunden / Sitzungslaenge, summiert ueber alle
    Ziele des Melders (Lernstufe zaehlt auf zwei). Erwarteter Abstand = Woche /
    Sitzungen, die Frist drei solche Abstaende, mindestens drei Tage (ein
    Wochenende mit Besuch ist kein Ausfall), hoechstens vierzehn.
    """
    sitzungen = 0.0
    for z in ziele:
        stunden = float(z.target_hours_per_week or 0)
        laenge = float(z.session_duration_minutes or 60)
        if stunden > 0 and laenge > 0:
            sitzungen += stunden * 60 / laenge
    if sitzungen <= 0:
        return None
    abstand = 7 * TAG_S / sitzungen
    return int(min(FRIST_MAX_S, max(FRIST_MIN_S, ABSTAENDE * abstand)))


def lage(db: Session, jetzt: datetime | None = None, dienst_start: float | None = None) -> dict[str, tuple[int, int]]:
    """Je Melder (Stille, Frist) in Sekunden. Laeuft im System-Kontext."""
    jetzt = jetzt or datetime.now(timezone.utc)
    start = DIENST_START if dienst_start is None else dienst_start
    ergebnis: dict[str, tuple[int, int]] = {}
    for quelle in sorted(melder_tokens()):
        ziele = (
            db.query(Habit)
            .join(HabitQuelle, HabitQuelle.habit_id == Habit.id)
            .filter(HabitQuelle.dienst == quelle, Habit.active == True)  # noqa: E712
            .distinct()
            .all()
        )
        frist = frist_sekunden(ziele)
        if frist is None:
            continue
        juengste = db.query(func.max(ZeitIst.created_at)).filter(ZeitIst.quelle == quelle).scalar()
        if juengste is not None:
            if juengste.tzinfo is None:
                juengste = juengste.replace(tzinfo=timezone.utc)
            stille = (jetzt - juengste).total_seconds()
        else:
            stille = jetzt.timestamp() - start
        ergebnis[quelle] = (int(max(0, stille)), frist)
    # Das Telefon, sobald es einmal gemeldet hat (vorher ist die App nicht
    # eingerichtet, das ist kein Ausfall). `updated_at`, weil jeder Abgleich den
    # Stand der letzten Tage neu schreibt und dabei laufende Abschnitte verlaengert.
    juengste = (
        db.query(func.max(func.coalesce(ZeitIst.updated_at, ZeitIst.created_at)))
        .filter(ZeitIst.quelle == HANDY_QUELLE)
        .scalar()
    )
    if juengste is not None:
        if isinstance(juengste, str):
            juengste = datetime.fromisoformat(juengste)
        if juengste.tzinfo is None:
            juengste = juengste.replace(tzinfo=timezone.utc)
        ergebnis[HANDY_QUELLE] = (int(max(0, (jetzt - juengste).total_seconds())), HANDY_FRIST_S)
    return ergebnis
