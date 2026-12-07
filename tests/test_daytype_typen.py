"""`GET /api/day-type/typen`: eine Woche Tagestyp in einer Anfrage (seit 2026-11-19).

Anlass: mealprep fragte je Tag einzeln, 50 Anfragen in einer Minute bei
0,25 CPU; ein gleichzeitiges PUT der App lief in die 5 s des BFF (502).
Geprueft wird, dass die Sammelantwort Tag fuer Tag dasselbe sagt wie die
Einzelroute der eingefrorenen Ebene 1, auch bei krank und am Wochenende.
"""

import os
import unittest
from datetime import date, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-daytype-typen.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret-typen'

from fastapi.testclient import TestClient

from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
from backend.models import Setting


class TagestypTypenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.owner = {"Authorization": f"Bearer {create_jwt_token()}"}
        db = SessionLocal()
        db.info["owner_sub"] = None
        try:
            cls.token = db.query(Setting).filter(Setting.key == "feed_token").first().value
        finally:
            db.close()
        # Ein Montag weit in der Zukunft, damit der Planer nichts dazwischenlegt.
        cls.montag = date(2027, 3, 1)
        for versatz, typ in ((0, "arbeit"), (1, "krank"), (2, "urlaub"), (3, "schule")):
            tag = cls.montag + timedelta(days=versatz)
            r = cls.client.post(
                "/api/day-type/set", params={"date": tag.isoformat(), "type": typ}, headers=cls.owner,
            )
            assert r.status_code == 200, r.text

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def _typen(self, start, tage, token=None):
        return self.client.get(
            "/api/day-type/typen",
            params={"start": start.isoformat(), "tage": tage, "token": token or self.token},
        )

    def test_sagt_je_tag_dasselbe_wie_die_einzelroute(self):
        r = self._typen(self.montag, 7)
        self.assertEqual(r.status_code, 200, r.text)
        zeilen = r.json()
        self.assertEqual([z["date"] for z in zeilen], [(self.montag + timedelta(days=i)).isoformat() for i in range(7)])
        for z in zeilen:
            einzel = self.client.get("/api/day-type", params={"date": z["date"], "token": self.token}).json()
            self.assertEqual(z["type"], einzel["type"], z["date"])
        # Krank und Wochenende heissen nach aussen frei, wie auf Ebene 1.
        nach_datum = {z["date"]: z["type"] for z in zeilen}
        self.assertEqual(nach_datum[self.montag.isoformat()], "arbeit")
        self.assertEqual(nach_datum[(self.montag + timedelta(days=1)).isoformat()], "frei")
        self.assertEqual(nach_datum[(self.montag + timedelta(days=2)).isoformat()], "urlaub")
        self.assertEqual(nach_datum[(self.montag + timedelta(days=3)).isoformat()], "schule")
        self.assertEqual(nach_datum[(self.montag + timedelta(days=5)).isoformat()], "frei")

    def test_falscher_token_wird_abgewiesen(self):
        self.assertEqual(self._typen(self.montag, 7, token="falsch").status_code, 403)

    def test_bereich_ist_begrenzt(self):
        self.assertEqual(self._typen(self.montag, 61).status_code, 422)
        self.assertEqual(self._typen(self.montag, 0).status_code, 422)


if __name__ == "__main__":
    unittest.main()
