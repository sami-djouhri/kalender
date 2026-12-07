"""Spiegel aus kontakte-api: Abgleich je Mandant und Erinnerungen an Jahrestage.

Seit 2026-11-07 ist Saganta Kontakte die Quelle der Kontakte. Der Kalender
haelt eine Zeile je Geburtstag oder Jahrestag, erzeugt daraus die Termine im
System-Kalender "Geburtstage" und erinnert am Tag und drei Tage vorher.
"""
import os
import unittest
from datetime import date, datetime
from zoneinfo import ZoneInfo

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-kontakte-abgleich.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend import config
from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
from backend.models import Contact, JahrestagErinnerungLog
from backend.session_notifications import process_birthday_reminders
from tests.mandant_kopf import kopf, scharf_schalten

BERLIN = ZoneInfo("Europe/Berlin")
SUB_A = "kontakte-a"
SUB_B = "kontakte-b"


class KontakteAbgleichTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scharf_schalten(cls)
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        auth = {"Authorization": f"Bearer {create_jwt_token()}"}
        cls.ha = kopf(SUB_A, auth)
        cls.hb = kopf(SUB_B, auth)

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def _abgleich(self, kopfzeilen, eintraege):
        r = self.client.put("/api/contacts/abgleich", json={"eintraege": eintraege}, headers=kopfzeilen)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def test_ersetzt_nur_den_eigenen_bestand(self):
        self._abgleich(self.hb, [{"id": "b-1", "name": "Bea", "birthday": "1990-05-01"}])
        self._abgleich(self.ha, [
            {"id": "a-1", "name": "Anna", "birthday": "1995-03-10"},
            {"id": "a-2", "name": "Hochzeitstag Anna", "birthday": "2020-06-20", "art": "jahrestag"},
        ])
        self.assertEqual({k["id"] for k in self.client.get("/api/contacts", headers=self.ha).json()},
                         {"a-1", "a-2"})
        # Zweiter Abgleich ersetzt, statt zu ergaenzen.
        self._abgleich(self.ha, [{"id": "a-1", "name": "Anna", "birthday": "1995-03-10"}])
        self.assertEqual([k["id"] for k in self.client.get("/api/contacts", headers=self.ha).json()],
                         ["a-1"])
        # Mandant B bleibt unberuehrt.
        self.assertEqual([k["id"] for k in self.client.get("/api/contacts", headers=self.hb).json()],
                         ["b-1"])

    def test_jahrestag_titel_mit_ordnungszahl(self):
        jahr = date.today().year
        self._abgleich(self.ha, [
            {"id": "a-3", "name": "Hochzeitstag Anna", "birthday": f"{jahr - 5}-01-02", "art": "jahrestag"},
        ])
        r = self.client.get(
            "/api/events", params={"start": f"{jahr}-01-01T00:00:00", "end": f"{jahr}-01-05T00:00:00"},
            headers=self.ha,
        )
        self.assertEqual(r.status_code, 200, r.text)
        titel = [e["title"] for e in r.json()]
        self.assertIn("Hochzeitstag Anna (5.)", titel)

    def test_private_zeile_ohne_alter(self):
        jahr = date.today().year
        self._abgleich(self.ha, [
            {"id": "a-4", "name": "Geburtstag (privat)", "birthday": "2000-01-03", "art": "geburtstag_privat"},
        ])
        r = self.client.get(
            "/api/events", params={"start": f"{jahr}-01-01T00:00:00", "end": f"{jahr}-01-05T00:00:00"},
            headers=self.ha,
        )
        self.assertIn("Geburtstag (privat)", [e["title"] for e in r.json()])

    def test_unbekannte_art_abgelehnt(self):
        r = self.client.put("/api/contacts/abgleich", json={"eintraege": [
            {"id": "x", "name": "X", "birthday": "2000-01-01", "art": "namenstag"}]}, headers=self.ha)
        self.assertEqual(r.status_code, 422)


class JahrestagErinnerungTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.db.add(Contact(id="k-1", name="Anna", birthday=date(1995, 11, 10)))
        self.db.add(Contact(id="k-2", name="Hochzeitstag Ben & Cem", birthday=date(2021, 11, 7), art="jahrestag"))
        self.db.commit()
        config.settings.NTFY_URL = "http://ntfy.example"
        config.settings.NTFY_TOPIC = "kalender-test"
        self.sent = []

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)
        config.settings.NTFY_URL = ""
        config.settings.NTFY_TOPIC = ""

    def _sender(self, payload):
        self.sent.append(payload)
        return True

    def test_drei_tage_vorher_und_am_tag(self):
        n = process_birthday_reminders(self.db, sender=self._sender,
                                       now=datetime(2026, 11, 7, 8, 5, tzinfo=BERLIN))
        self.assertEqual(n, 2)
        texte = sorted(p["message"] for p in self.sent)
        self.assertEqual(texte, ["Heute: Hochzeitstag Ben & Cem (5.).",
                                 "In 3 Tagen (Di, 10.11.): Anna wird 31."])

    def test_private_zeile_ohne_ntfy(self):
        self.db.add(Contact(id="k-3", name="Geburtstag (privat)", birthday=date(2000, 11, 10),
                            art="geburtstag_privat"))
        self.db.commit()
        n = process_birthday_reminders(self.db, sender=self._sender,
                                       now=datetime(2026, 11, 10, 9, 0, tzinfo=BERLIN))
        self.assertEqual(n, 1)
        self.assertNotIn("privat", self.sent[0]["message"])

    def test_vor_acht_uhr_still(self):
        n = process_birthday_reminders(self.db, sender=self._sender,
                                       now=datetime(2026, 11, 7, 7, 59, tzinfo=BERLIN))
        self.assertEqual(n, 0)

    def test_nur_einmal(self):
        jetzt = datetime(2026, 11, 10, 9, 0, tzinfo=BERLIN)
        self.assertEqual(process_birthday_reminders(self.db, sender=self._sender, now=jetzt), 1)
        self.assertEqual(process_birthday_reminders(self.db, sender=self._sender, now=jetzt), 0)
        self.assertEqual(self.db.query(JahrestagErinnerungLog).count(), 1)
        self.assertIn("Heute: Anna wird 31.", self.sent[0]["message"])

    def test_fehlgeschlagener_versand_wird_wiederholt(self):
        jetzt = datetime(2026, 11, 10, 9, 0, tzinfo=BERLIN)
        self.assertEqual(process_birthday_reminders(self.db, sender=lambda p: False, now=jetzt), 0)
        self.assertEqual(process_birthday_reminders(self.db, sender=self._sender, now=jetzt), 1)


if __name__ == "__main__":
    unittest.main()
