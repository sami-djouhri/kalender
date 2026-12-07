"""Schlafplan: Aufstehen, Bett und Bettvorbereitung haengen am naechsten Morgen.

Owner-Beispiel vom 2026-11-08, wortwoertlich als Test: „morgen 7 Uhr Arbeit
heisst 6:30 raus, heisst ich stehe genau 1 Std vorher auf. Dann 8 Std Schlaf
hiesse spaetestens 21:30 schlafen. Mind. 30 Min Schlaf vorbereiten."
"""

import os
import unittest
from datetime import date, datetime

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-schlafplan.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine, get_db
import backend.tenant  # noqa: F401
from backend import schlafplan
from backend.assistant import run_assistant_tick
from backend.config import settings
from backend.models import Calendar, Event, Habit, HabitSession
from backend.routers.daytype import _tagestyp_antwort
from backend.scheduler import BERLIN, _week_start_from_date, schedule_week
from backend.schlafplan import Eintrag, morgen_aus
from backend.system_calendars import DAYTYPE_CALENDARS, TERMINE_CAL_ID, WEGE_CALENDAR_ID

ARBEIT = DAYTYPE_CALENDARS["arbeit"]
SCHULE = DAYTYPE_CALENDARS["schule"]
SONNTAG = date(2027, 3, 7)
MONTAG = date(2027, 3, 8)


def um(tag: date, h: int, m: int = 0) -> datetime:
    return datetime(tag.year, tag.month, tag.day, h, m)


class MorgenReinTest(unittest.TestCase):
    def test_owner_beispiel_arbeit_sieben_uhr(self):
        m = morgen_aus([Eintrag("a", um(MONTAG, 7), ARBEIT)], MONTAG, "arbeit")
        self.assertEqual(m.los, um(MONTAG, 6, 30))
        self.assertEqual(m.aufstehen, um(MONTAG, 5, 30))
        self.assertEqual(m.grund, "07:00 Arbeit")

    def test_berechneter_weg_gilt_statt_pauschale(self):
        eintraege = [
            Eintrag("a", um(MONTAG, 7), ARBEIT),
            Eintrag("w", um(MONTAG, 6, 42), WEGE_CALENDAR_ID, weg_fuer="a"),
        ]
        m = morgen_aus(eintraege, MONTAG, "arbeit")
        self.assertEqual(m.aufstehen, um(MONTAG, 5, 42))

    def test_tagestyp_gleichzeitig_mit_weg_termin_zaehlt_nicht_doppelt(self):
        # Pruefungstag: Tagestyp Schule 07:45 nur fuer den Wecker, Weg zur Pruefung 07:20.
        eintraege = [
            Eintrag("s", um(MONTAG, 7, 45), SCHULE),
            Eintrag("p", um(MONTAG, 7, 45), TERMINE_CAL_ID, ort="Stadthalle"),
            Eintrag("w", um(MONTAG, 7, 20), WEGE_CALENDAR_ID, weg_fuer="p"),
        ]
        m = morgen_aus(eintraege, MONTAG, "schule")
        self.assertEqual(m.los, um(MONTAG, 7, 20))
        self.assertEqual(m.aufstehen, um(MONTAG, 6, 20))

    def test_heimweg_und_aktivitaet_bestimmen_keinen_morgen(self):
        eintraege = [
            Eintrag("l", um(MONTAG, 6), TERMINE_CAL_ID, art="lernen"),
            Eintrag("h", um(MONTAG, 6, 10), WEGE_CALENDAR_ID, weg_fuer="x", weg_art="heim"),
        ]
        m = morgen_aus(eintraege, MONTAG, "frei")
        self.assertEqual(m.aufstehen, um(MONTAG, 8))
        self.assertIsNone(m.grund)

    def test_nachmittagstermin_laesst_vorgabe_stehen(self):
        m = morgen_aus([Eintrag("t", um(MONTAG, 18), TERMINE_CAL_ID)], MONTAG, "frei")
        self.assertEqual(m.aufstehen, um(MONTAG, 8))
        self.assertIsNone(m.grund, "ein Termin um 18 Uhr ist kein Grund fuer den Morgen")

    def test_termin_ohne_ort_ohne_anfahrt(self):
        m = morgen_aus([Eintrag("t", um(MONTAG, 7), TERMINE_CAL_ID)], MONTAG, "frei")
        self.assertEqual(m.aufstehen, um(MONTAG, 6))


class SchlafplanDbTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = next(get_db())
        for cid, name in ((TERMINE_CAL_ID, "Termine"), (ARBEIT, "Arbeit"), (WEGE_CALENDAR_ID, "Wege")):
            self.db.add(Calendar(id=cid, name=name, is_system=True))
        self.db.add(Event(calendar_id=ARBEIT, title="Arbeit",
                          start=um(MONTAG, 7), end=um(MONTAG, 15, 45)))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def test_sonntagabend_haengt_am_montag(self):
        plan = schlafplan.schlafplan_bereich(self.db, SONNTAG, 1)[0]
        self.assertEqual(plan["bett"], "2027-03-07T21:30")
        self.assertEqual(plan["vorbereiten"], "2027-03-07T21:00")
        self.assertEqual(plan["morgen_grund"], "07:00 Arbeit")
        self.assertEqual(plan["morgen_aufstehen"], "05:30")

    def test_ebene_eins_traegt_aufstehen_additiv(self):
        antwort = _tagestyp_antwort(self.db, MONTAG)
        self.assertEqual(antwort["type"], "arbeit")
        self.assertEqual(antwort["aufstehen"], "05:30")

    def test_planer_legt_nichts_in_die_bettvorbereitung(self):
        self.db.add(Habit(name="Filmabend", category="hobby", target_hours_per_week=2.0,
                          session_duration_minutes=120, max_session_minutes=120,
                          weekday_start="19:30", weekday_end="23:00",
                          weekend_start="18:00", weekend_end="23:00",
                          active=True, can_be_split=False))
        self.db.commit()
        schedule_week(self.db, _week_start_from_date(SONNTAG))
        sonntag = [s for s in self.db.query(HabitSession).all()
                   if s.start.date() == SONNTAG]
        for s in sonntag:
            self.assertLessEqual(s.end.replace(tzinfo=None), um(SONNTAG, 21, 0))

    def test_push_einmal_im_fenster(self):
        gesendet = []
        alt = settings.ASSISTANT_NUDGES_ENABLED
        settings.ASSISTANT_NUDGES_ENABLED = True
        try:
            vorher = run_assistant_tick(now=datetime(2027, 3, 7, 20, 50, tzinfo=BERLIN),
                                        sender=lambda p: gesendet.append(p) or True)
            self.assertFalse(vorher["schlaf_vorbereiten_sent"])
            for minute in (5, 6):
                run_assistant_tick(now=datetime(2027, 3, 7, 21, minute, tzinfo=BERLIN),
                                   sender=lambda p: gesendet.append(p) or True)
        finally:
            settings.ASSISTANT_NUDGES_ENABLED = alt
        schlaf = [p for p in gesendet if p["title"] == "Bett vorbereiten"]
        self.assertEqual(len(schlaf), 1)
        self.assertIn("Licht aus um 21:30", schlaf[0]["message"])
        self.assertIn("07:00 Arbeit", schlaf[0]["message"])


if __name__ == "__main__":
    unittest.main()
