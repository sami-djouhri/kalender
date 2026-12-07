"""Nachts neu planen und eine Sitzung je Gewohnheit und Tag (Owner 2026-11-13).

Anlass: die KW 47 stammte vom 08.11., keine der seither ausgerollten Regeln galt
dort; und am Sonntag lagen zwei Bloecke derselben Gewohnheit.
"""

import os
import unittest
from collections import Counter
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-nachtplanung.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine
import backend.tenant  # noqa: F401
from backend.assistant import _owner_session
from backend.models import Calendar, Fokusphase, Habit, HabitSession, SecretaryRun
from backend.nachtplanung import run_nachtplanung_tick
from backend.scheduler import schedule_week
from backend.system_calendars import (DAYTYPE_CALENDARS, FEIERTAG_CALENDAR_ID, TERMINE_CAL_ID,
                                      WEGE_CALENDAR_ID)

MO = date(2027, 3, 8)
BERLIN = ZoneInfo("Europe/Berlin")


class Grundlage(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = _owner_session()
        ids = {TERMINE_CAL_ID: "Termine", WEGE_CALENDAR_ID: "Wege", FEIERTAG_CALENDAR_ID: "Feiertage"}
        ids.update({cid: typ for typ, cid in DAYTYPE_CALENDARS.items()})
        for cid, name in ids.items():
            self.db.add(Calendar(id=cid, name=name, is_system=True))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def habit(self, name, stunden, dauer, **kw):
        h = Habit(name=name, target_hours_per_week=stunden, session_duration_minutes=dauer,
                  weekday_start="17:00", weekday_end="21:00", weekend_start="10:00",
                  weekend_end="18:00", active=True, **kw)
        self.db.add(h)
        self.db.commit()
        return h

    def tage(self, habit):
        self.db.expire_all()
        return Counter(
            s.start.date() for s in self.db.query(HabitSession).filter(HabitSession.habit_id == habit.id)
            if s.status in ("pending", "accepted"))


class EineSitzungJeTagTest(Grundlage):
    def test_gewohnheit_hoechstens_einmal_am_tag(self):
        lesen = self.habit("Lesen", stunden=3.0, dauer=30, category="lesen")
        lernen = self.habit("Mathe", stunden=4.0, dauer=30, category="lernen", learning_mode=True)
        schedule_week(self.db, MO)
        for h in (lesen, lernen):
            tage = self.tage(h)
            self.assertTrue(tage, h.name)
            self.assertEqual(max(tage.values()), 1, (h.name, tage))

    def test_lerngewohnheit_der_fokusphase_darf_mehrfach(self):
        lernen = self.habit("IHK", stunden=10.0, dauer=60, category="lernen", learning_mode=True)
        self.db.add(Fokusphase(titel="Pruefung", von=MO, bis=MO + timedelta(days=6),
                               gewohnheiten="[]", fuell_gewohnheit=lernen.id))
        self.db.commit()
        schedule_week(self.db, MO)
        self.assertGreater(max(self.tage(lernen).values()), 1)


class NachtplanungTest(Grundlage):
    def test_plant_beide_wochen_einmal_am_tag_ab_vier(self):
        sport = self.habit("Sport", stunden=1.0, dauer=30)
        self.assertIsNone(run_nachtplanung_tick(jetzt=datetime(2027, 3, 8, 3, 30, tzinfo=BERLIN)))
        ergebnis = run_nachtplanung_tick(jetzt=datetime(2027, 3, 8, 4, 1, tzinfo=BERLIN))
        self.assertIsNotNone(ergebnis)
        wochen = {d - timedelta(days=d.weekday()) for d in self.tage(sport)}
        self.assertEqual(wochen, {MO, MO + timedelta(days=7)})
        self.assertIsNone(run_nachtplanung_tick(jetzt=datetime(2027, 3, 8, 4, 2, tzinfo=BERLIN)))
        self.assertEqual(self.db.query(SecretaryRun).filter(SecretaryRun.kind == "nachtplanung").count(), 1)

    def test_angenommenes_bleibt_offenes_wird_neu_gelegt(self):
        sport = self.habit("Sport", stunden=1.0, dauer=30)
        fest = HabitSession(habit_id=sport.id, start=datetime(2027, 3, 9, 6, 30),
                            end=datetime(2027, 3, 9, 7, 0), status="accepted", week_iso="2027-W10")
        alt = HabitSession(habit_id=sport.id, start=datetime(2027, 3, 10, 6, 30),
                           end=datetime(2027, 3, 10, 7, 0), status="pending", week_iso="2027-W10")
        self.db.add_all([fest, alt])
        self.db.commit()
        fest_id, alt_id = fest.id, alt.id
        run_nachtplanung_tick(jetzt=datetime(2027, 3, 8, 4, 1, tzinfo=BERLIN))
        self.db.expire_all()
        self.assertIsNotNone(self.db.get(HabitSession, fest_id))
        self.assertIsNone(self.db.get(HabitSession, alt_id))


if __name__ == "__main__":
    unittest.main()
