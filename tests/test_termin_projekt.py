"""Projektbezug am Termin (2026-11-15).

Ein Termin kann den Slug eines ProjectDeck-Projekts tragen; das ProjectDeck
liest die Termine eines Projekts ueber ``GET /api/events?projekt=<slug>``.
Wiederkehrende Termine tragen den Slug in jede Instanz.
"""

import os
import unittest

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-termin-projekt.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend.database import Base, engine
from backend.main import app, create_jwt_token

from backend.system_calendars import TERMINE_CAL_ID as TERMINE


class TerminProjektTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.h = {"Authorization": f"Bearer {create_jwt_token()}"}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def _termin(self, titel, **mehr):
        r = self.client.post("/api/events", headers=self.h, json={
            "calendar_id": TERMINE, "title": titel,
            "start": "2026-12-03T10:00:00", "end": "2026-12-03T11:00:00", **mehr,
        })
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_filter_nach_projekt(self):
        self._termin("Abnahme", projekt="garten")
        self._termin("Zahnarzt")
        r = self.client.get("/api/events?projekt=garten", headers=self.h)
        self.assertEqual([t["title"] for t in r.json()], ["Abnahme"])
        self.assertEqual(r.json()[0]["projekt"], "garten")

    def test_filter_ueber_mehrere_projekte(self):
        self._termin("Bot-Abnahme", projekt="garten-bot")
        self._termin("Web-Abnahme", projekt="garten-web")
        r = self.client.get("/api/events?projekt=garten-bot,garten-web", headers=self.h)
        self.assertEqual(sorted(t["title"] for t in r.json()), ["Bot-Abnahme", "Web-Abnahme"])

    def test_reihe_traegt_projekt_in_jede_instanz(self):
        self._termin("Wochenrunde", projekt="lernstufe", recurrence_rule="FREQ=WEEKLY;COUNT=3")
        r = self.client.get(
            "/api/events?projekt=lernstufe&start=2026-12-01T00:00:00&end=2026-12-31T00:00:00",
            headers=self.h)
        self.assertEqual(len(r.json()), 3)
        self.assertTrue(all(t["projekt"] == "lernstufe" for t in r.json()))

    def test_projekt_loesen_und_setzen(self):
        t = self._termin("Umzug", projekt="alt")
        r = self.client.put(f"/api/events/{t['id']}", headers=self.h, json={"projekt": None})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsNone(r.json()["projekt"])
        r = self.client.put(f"/api/events/{t['id']}", headers=self.h, json={"projekt": "neu"})
        self.assertEqual(r.json()["projekt"], "neu")

    def test_kein_slug_wird_abgelehnt(self):
        r = self.client.post("/api/events", headers=self.h, json={
            "calendar_id": TERMINE, "title": "x", "projekt": "Kein Slug!",
            "start": "2026-12-03T10:00:00", "end": "2026-12-03T11:00:00",
        })
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
