"""Geplante Aufgaben aus dem Aufgaben-Dienst belegen Zeit (2026-11-13).

Anlass: der Gewohnheits-Planer las nur die Todo-Tabelle des Kalenders, und die ist
seit dem Umzug der Aufgaben (03.11.) leer. Eine eingeplante Aufgabe war fuer ihn
freie Zeit.
"""

import os
import unittest
from datetime import date, datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-fremdbelegung.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine, get_db
import backend.tenant  # noqa: F401
from backend import fremde_belegungen
from backend.models import Calendar, FremdeBelegung, Habit, HabitSession
from backend.scheduler import _get_occupied_slots
from backend.system_calendars import (DAYTYPE_CALENDARS, FEIERTAG_CALENDAR_ID, TERMINE_CAL_ID,
                                      WEGE_CALENDAR_ID)
from backend.tenant import STRICT_TENANT_MODELS

MO = date(2027, 3, 13) - timedelta(days=5)  # Montag, 08.03.2027
SA = MO + timedelta(days=5)
VORHER = datetime(2027, 3, 1, 9, 0)


def um(tag, h, m=0):
    return datetime(tag.year, tag.month, tag.day, h, m)


class FremdeBelegungenTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = next(get_db())
        ids = {TERMINE_CAL_ID: "Termine", WEGE_CALENDAR_ID: "Wege", FEIERTAG_CALENDAR_ID: "Feiertage"}
        ids.update({cid: typ for typ, cid in DAYTYPE_CALENDARS.items()})
        for cid, name in ids.items():
            self.db.add(Calendar(id=cid, name=name, is_system=True))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def _abgleich(self, eintraege, jetzt=VORHER):
        return fremde_belegungen.abgleichen(self.db, "aufgaben", eintraege, jetzt=jetzt)

    def test_strict_mandant(self):
        self.assertIn(FremdeBelegung, STRICT_TENANT_MODELS)

    def test_aufgabe_ist_fuer_den_planer_belegt(self):
        self._abgleich([{"id": "a1", "titel": "Video-Ident", "start": um(SA, 13, 0),
                         "ende": um(SA, 14, 0)}])
        slots = _get_occupied_slots(self.db, MO, MO + timedelta(days=6))
        treffer = [(s, e) for s, e in slots if s.replace(tzinfo=None) == um(SA, 13, 0)]
        self.assertEqual(len(treffer), 1)
        # Mit Pause danach, wie jede andere Belegung.
        self.assertGreater(treffer[0][1].replace(tzinfo=None), um(SA, 14, 0))

    def test_sitzung_auf_der_aufgabe_wird_weggeplant(self):
        habit = Habit(name="Lesen", category="lesen", target_hours_per_week=1.0,
                      session_duration_minutes=60, weekday_start="17:00", weekday_end="21:00",
                      weekend_start="13:00", weekend_end="15:00", active=True)
        self.db.add(habit)
        self.db.add(HabitSession(habit=habit, start=um(SA, 13, 0), end=um(SA, 14, 0),
                                 status="pending", week_iso="2027-W10"))
        self.db.commit()
        antwort = self._abgleich([{"id": "a1", "titel": "Video-Ident", "start": um(SA, 13, 0),
                                   "ende": um(SA, 14, 30)}])
        self.assertEqual(antwort["wochen_neu_geplant"], [MO.isoformat()])
        for s in self.db.query(HabitSession).filter(HabitSession.status == "pending").all():
            ueberlappt = s.start.replace(tzinfo=None) < um(SA, 14, 30) and s.end.replace(tzinfo=None) > um(SA, 13, 0)
            self.assertFalse(ueberlappt, (s.start, s.end))

    def test_ganze_liste_ersetzt_den_bestand(self):
        self._abgleich([{"id": "a1", "start": um(SA, 13), "ende": um(SA, 14)},
                        {"id": "a2", "start": um(SA, 16), "ende": um(SA, 17)}])
        antwort = self._abgleich([{"id": "a2", "start": um(SA, 16, 30), "ende": um(SA, 17, 30)}])
        self.assertEqual((antwort["neu"], antwort["geaendert"], antwort["entfernt"]), (0, 1, 1))
        zeilen = self.db.query(FremdeBelegung).all()
        self.assertEqual([(z.extern_id, z.start.replace(tzinfo=None)) for z in zeilen],
                         [("a2", um(SA, 16, 30))])

    def test_unveraendert_plant_nichts_neu(self):
        eintrag = [{"id": "a1", "start": um(SA, 13), "ende": um(SA, 14)}]
        self._abgleich(eintrag)
        self.assertEqual(self._abgleich(eintrag)["wochen_neu_geplant"], [])

    def test_vergangenes_wird_nicht_gehalten_und_nicht_neu_geplant(self):
        antwort = self._abgleich([{"id": "a1", "start": um(SA, 13), "ende": um(SA, 14)}],
                                 jetzt=um(SA, 20))
        self.assertEqual(antwort["neu"], 0)
        self.assertEqual(self.db.query(FremdeBelegung).count(), 0)

    def test_zonenbehaftete_zeit_wird_wanduhr(self):
        from zoneinfo import ZoneInfo
        utc = datetime(2027, 3, 13, 12, 0, tzinfo=ZoneInfo("UTC"))  # 13:00 Berlin
        self._abgleich([{"id": "a1", "start": utc, "ende": utc + timedelta(hours=1)}])
        self.assertEqual(self.db.query(FremdeBelegung).one().start.replace(tzinfo=None), um(SA, 13))

    def test_unbekannte_quelle_und_verdrehte_zeit(self):
        with self.assertRaises(fremde_belegungen.AbgleichFehler):
            fremde_belegungen.abgleichen(self.db, "fremd", [], jetzt=VORHER)
        with self.assertRaises(fremde_belegungen.AbgleichFehler):
            self._abgleich([{"id": "a1", "start": um(SA, 14), "ende": um(SA, 13)}])

    def test_fehler_in_woche_2_laesst_nichts_halb_stehen(self):
        from unittest import mock
        from backend import scheduler
        eintraege = [{"id": "a1", "start": um(SA, 13), "ende": um(SA, 14)},
                     {"id": "a2", "start": um(SA + timedelta(days=7), 13),
                      "ende": um(SA + timedelta(days=7), 14)}]
        echt = scheduler.schedule_week
        aufrufe = []

        def zweite_scheitert(db, montag, festschreiben=True):
            aufrufe.append(montag)
            if len(aufrufe) == 2:
                raise RuntimeError("Woche 2 kaputt")
            return echt(db, montag, festschreiben=festschreiben)

        with mock.patch.object(scheduler, "schedule_week", zweite_scheitert):
            with self.assertRaises(RuntimeError):
                self._abgleich(eintraege)
        self.assertEqual(self.db.query(FremdeBelegung).count(), 0)
        # Der identische Neuversuch sieht den Unterschied wieder und plant beide Wochen.
        antwort = self._abgleich(eintraege)
        self.assertEqual(len(antwort["wochen_neu_geplant"]), 2)
        self.assertEqual(self.db.query(FremdeBelegung).count(), 2)


if __name__ == "__main__":
    unittest.main()
