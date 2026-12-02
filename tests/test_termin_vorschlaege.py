"""GET /api/events/vorschlaege: fruehere Titel und Orte fuer das Anlegen."""
import os
import unittest

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-vorschlaege.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend.database import Base, SessionLocal, engine
from backend.main import TERMINE_CAL_ID, app, create_jwt_token
from backend.models import Event
from backend.system_calendars import WEGE_CALENDAR_ID


class VorschlaegeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.h = {"Authorization": f"Bearer {create_jwt_token()}"}

        def anlegen(titel, start, ende, **mehr):
            r = cls.client.post("/api/events", json={
                "calendar_id": TERMINE_CAL_ID, "title": titel, "start": start, "end": ende, **mehr,
            }, headers=cls.h)
            assert r.status_code == 201, r.text
            return r.json()

        anlegen("Zahnarzt", "2026-09-07T09:00:00", "2026-09-07T09:30:00", location="Praxis Weber")
        # Juengeres Vorkommen gleichen Namens (anders geschrieben) gewinnt.
        cls.ziel = anlegen("zahnarzt ", "2026-10-07T10:00:00", "2026-10-07T10:45:00",
                           location="Praxis Weber", reminder_minutes=60, projekt="gesundheit")
        anlegen("Bahnhof abholen", "2026-10-01T18:00:00", "2026-10-01T18:30:00", location="Hbf")
        anlegen("Sport", "2026-10-02T18:00:00", "2026-10-02T19:30:00", location="Halle")
        anlegen("Sport", "2026-10-03T18:00:00", "2026-10-03T19:30:00", location="Halle")
        anlegen("Halle putzen", "2026-10-04T10:00:00", "2026-10-04T11:00:00", location="Halle")
        anlegen("Rabatt_Aktion", "2026-10-05T10:00:00", "2026-10-05T11:00:00")
        # Ein Weg zaehlt nicht, auch wenn er wie ein Termin aussieht.
        db = SessionLocal()
        try:
            from datetime import datetime
            db.add(Event(calendar_id=WEGE_CALENDAR_ID, owner_sub=cls.ziel.get("owner_sub") or "x",
                         title="Weg zu Zahnarzt", location="Geheimweg 1",
                         start=datetime(2026, 10, 7, 9, 30), end=datetime(2026, 10, 7, 10, 0),
                         travel_for_event_id=cls.ziel["id"]))
            db.commit()
        finally:
            db.close()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def titel(self, q):
        r = self.client.get("/api/events/vorschlaege", params={"q": q}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["titel"]

    def test_juengstes_vorkommen_je_titel_mit_allen_feldern(self):
        treffer = self.titel("zahn")
        self.assertEqual(len(treffer), 1)
        t = treffer[0]
        self.assertEqual(t["title"], "zahnarzt")
        self.assertEqual(t["dauer_min"], 45)
        self.assertEqual(t["location"], "Praxis Weber")
        self.assertEqual(t["reminder_minutes"], 60)
        self.assertEqual(t["projekt"], "gesundheit")
        self.assertEqual(t["calendar_id"], TERMINE_CAL_ID)

    def test_anfang_vor_enthalten(self):
        namen = [t["title"] for t in self.titel("h")]
        self.assertEqual(namen[0], "Halle putzen")
        self.assertIn("Bahnhof abholen", namen)

    def test_weg_kalender_zaehlt_nicht(self):
        self.assertNotIn("Weg zu Zahnarzt", [t["title"] for t in self.titel("weg")])
        r = self.client.get("/api/events/vorschlaege", params={"art": "ort", "q": "geheim"}, headers=self.h)
        self.assertEqual(r.json()["orte"], [])

    def test_orte_haeufigste_zuerst_ohne_doppel(self):
        r = self.client.get("/api/events/vorschlaege", params={"art": "ort"}, headers=self.h)
        orte = r.json()["orte"]
        self.assertEqual(orte[0], "Halle")
        self.assertEqual(len(orte), len(set(orte)))
        self.assertIn("Praxis Weber", orte)

    def test_platzhalter_woertlich(self):
        self.assertEqual([t["title"] for t in self.titel("_")], ["Rabatt_Aktion"])
        self.assertEqual(self.titel("%"), [])

    def test_unbekannte_art_abgelehnt(self):
        r = self.client.get("/api/events/vorschlaege", params={"art": "x"}, headers=self.h)
        self.assertEqual(r.status_code, 422)

    def test_ohne_anmeldung_gesperrt(self):
        r = self.client.get("/api/events/vorschlaege")
        self.assertIn(r.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
