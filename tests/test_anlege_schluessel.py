"""Anlege-Schluessel am Termin (2026-12-13).

Die Warteschlange der App schickt einen Termin nochmal, wenn die Antwort
abgerissen ist, der Termin aber schon angelegt war. Mit demselben
``anlege_schluessel`` liefert der Dienst dann den vorhandenen Termin (200)
statt eines zweiten. Der Schluessel gilt je Konto.
"""

import os
import unittest

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-anlege-schluessel.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.database import Base, engine
from backend.main import _migrate_anlege_schluessel, app, create_jwt_token
from backend.system_calendars import TERMINE_CAL_ID as TERMINE
from tests.mandant_kopf import kopf, scharf_schalten


class AnlegeSchluesselTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scharf_schalten(cls)
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        auth = {"Authorization": f"Bearer {create_jwt_token()}"}
        cls.ha = kopf("schluessel-a", auth)
        cls.hb = kopf("schluessel-b", auth)

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def _anlegen(self, kopf_, titel, **mehr):
        return self.client.post("/api/events", headers=kopf_, json={
            "calendar_id": TERMINE, "title": titel,
            "start": "2026-12-20T10:00:00", "end": "2026-12-20T11:00:00", **mehr,
        })

    def _titel(self, kopf_):
        r = self.client.get("/api/events", headers=kopf_,
                            params={"start": "2026-12-20", "end": "2026-12-21"})
        return [e["title"] for e in r.json()]

    def test_zweiter_auftrag_liefert_denselben_termin(self):
        erst = self._anlegen(self.ha, "Zahnarzt", anlege_schluessel="auftrag-0001")
        self.assertEqual(erst.status_code, 201, erst.text)
        noch = self._anlegen(self.ha, "Zahnarzt", anlege_schluessel="auftrag-0001")
        self.assertEqual(noch.status_code, 200, noch.text)
        self.assertEqual(noch.json()["id"], erst.json()["id"])
        self.assertEqual(self._titel(self.ha).count("Zahnarzt"), 1)

    def test_ohne_schluessel_bleibt_es_beim_alten(self):
        for _ in range(2):
            self.assertEqual(self._anlegen(self.ha, "Ohne").status_code, 201)
        self.assertEqual(self._titel(self.ha).count("Ohne"), 2)

    def test_schluessel_gilt_je_konto(self):
        a = self._anlegen(self.ha, "A-Termin", anlege_schluessel="gleich-0001")
        b = self._anlegen(self.hb, "B-Termin", anlege_schluessel="gleich-0001")
        self.assertEqual((a.status_code, b.status_code), (201, 201), b.text)
        self.assertNotEqual(a.json()["id"], b.json()["id"])
        # B bekommt nie den Termin von A zurueck
        self.assertNotIn("A-Termin", self._titel(self.hb))

    def test_verschiedene_schluessel_zwei_termine(self):
        self._anlegen(self.ha, "Zwei", anlege_schluessel="auftrag-1001")
        self._anlegen(self.ha, "Zwei", anlege_schluessel="auftrag-1002")
        self.assertEqual(self._titel(self.ha).count("Zwei"), 2)

    def test_kaputter_schluessel_wird_abgelehnt(self):
        for falsch in ("kurz", "x" * 65, "mit leerzeichen"):
            self.assertEqual(self._anlegen(self.ha, "Falsch", anlege_schluessel=falsch).status_code, 422)

    def test_migration_auf_altem_bestand(self):
        """Spalte und Index entstehen auf einer Tabelle, die beides nicht kennt."""
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS uq_events_anlege_schluessel"))
            conn.execute(text("ALTER TABLE events DROP COLUMN anlege_schluessel"))
        _migrate_anlege_schluessel()
        _migrate_anlege_schluessel()  # zweimal: idempotent
        with engine.connect() as conn:
            spalten = [z[1] for z in conn.execute(text("PRAGMA table_info(events)"))]
            indizes = [z[1] for z in conn.execute(text("PRAGMA index_list(events)"))]
        self.assertIn("anlege_schluessel", spalten)
        self.assertIn("uq_events_anlege_schluessel", indizes)
        erst = self._anlegen(self.ha, "Nach Migration", anlege_schluessel="auftrag-9001")
        noch = self._anlegen(self.ha, "Nach Migration", anlege_schluessel="auftrag-9001")
        self.assertEqual((erst.status_code, noch.status_code), (201, 200))


if __name__ == "__main__":
    unittest.main()
