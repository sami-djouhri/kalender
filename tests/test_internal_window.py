"""GET /api/internal/window: Termine im Zeitfenster fuer life-ops /today.

Anlass: life-ops nahm /api/internal/search?q=a als Wildcard. Die Suche filtert
aber auf Text (Termine ohne "a" fehlten), begrenzt vor dem Zeitfilter und
sortiert die fernsten zuerst, und Serien loest sie nicht auf.
"""

import os
import unittest
from datetime import datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-internal-window.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi import HTTPException  # noqa: E402

from backend.database import Base, engine, get_db  # noqa: E402
import backend.tenant  # noqa: E402,F401
from backend.models import Calendar, Event  # noqa: E402
from backend.routers.internal import window  # noqa: E402
from backend.system_calendars import FEIERTAG_CALENDAR_ID, TERMINE_CAL_ID  # noqa: E402

JETZT = datetime(2027, 3, 10, 8, 0)


class InternalWindowTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = next(get_db())
        self.db.add(Calendar(id=TERMINE_CAL_ID, name="Termine", is_system=True))
        self.db.add(Calendar(id=FEIERTAG_CALENDAR_ID, name="Feiertage", is_system=True))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def _termin(self, titel, start, dauer_h=1, kalender=TERMINE_CAL_ID, regel=None):
        self.db.add(Event(calendar_id=kalender, title=titel, start=start,
                          end=start + timedelta(hours=dauer_h), recurrence_rule=regel))
        self.db.commit()

    def _fenster(self):
        return window(start=JETZT - timedelta(hours=1), end=JETZT + timedelta(hours=24),
                      _=None, db=self.db)

    def test_termin_ohne_a_und_trotz_vieler_kuenftiger(self):
        self._termin("Zug", JETZT + timedelta(hours=2))
        for i in range(120):  # viele fernere Termine duerfen nichts verdraengen
            self._termin(f"Spaeter {i}", JETZT + timedelta(days=40 + i))
        self.assertEqual([t["title"] for t in self._fenster()], ["Zug"])

    def test_serie_mit_altem_start_erscheint(self):
        self._termin("Yoga", datetime(2026, 1, 6, 9, 0), regel="FREQ=DAILY")
        treffer = self._fenster()
        self.assertEqual([t["title"] for t in treffer], ["Yoga"])
        self.assertTrue(treffer[0]["start"].startswith("2027-03-10T09:00"))

    def test_tagestyp_kalender_und_ausserhalb_fehlen(self):
        self._termin("Feiertag", JETZT, kalender=FEIERTAG_CALENDAR_ID)
        self._termin("Gestern", JETZT - timedelta(days=1))
        self._termin("Uebermorgen", JETZT + timedelta(days=2))
        self.assertEqual(self._fenster(), [])

    def test_verdrehtes_oder_zu_langes_fenster(self):
        with self.assertRaises(HTTPException):
            window(start=JETZT, end=JETZT, _=None, db=self.db)
        with self.assertRaises(HTTPException):
            window(start=JETZT, end=JETZT + timedelta(days=40), _=None, db=self.db)


if __name__ == "__main__":
    unittest.main()
