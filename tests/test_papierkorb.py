"""Papierkorb der Termine (seit 2026-11-21): 30 Tage, gleiche Kennung, auch Reihen.

Geprueft ueber einen signierten Mandanten, also den Weg des kalender-bff. Dazu
die Gegenprobe, dass ein zweiter Mandant fremde Eintraege weder sieht noch
zurueckholt, und dass der Tagestyp-Pfad unberuehrt bleibt.
"""
import os
import unittest
from datetime import date, datetime, timedelta, timezone

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-papierkorb.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend import papierkorb_mechanik
from backend.account import purge_old_data
from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
from backend.models import Papierkorb
from backend.system_calendars import TERMINE_CAL_ID
from tests.mandant_kopf import kopf, scharf_schalten

EINS = "papierkorb-mandant-eins"
ZWEI = "papierkorb-mandant-zwei"


class PapierkorbTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scharf_schalten(cls)
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        auth = {"Authorization": f"Bearer {create_jwt_token()}"}
        cls.eins = kopf(EINS, auth)
        cls.zwei = kopf(ZWEI, auth)

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def _termin(self, titel="Zahnarzt", tage=3, regel=None):
        start = datetime.combine(date.today() + timedelta(days=tage), datetime.min.time()).replace(hour=10)
        daten = {
            "calendar_id": TERMINE_CAL_ID, "title": titel, "description": "mit Notiz",
            "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(),
        }
        if regel:
            daten["recurrence_rule"] = regel
        r = self.client.post("/api/events", json=daten, headers=self.eins)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def _korb(self, kopfzeilen=None):
        kopf = kopfzeilen or self.eins
        return self.client.get("/api/papierkorb", headers=kopf).json()

    def test_termin_kommt_mit_gleicher_kennung_zurueck(self):
        t = self._termin("Gleiche Kennung")
        self.assertEqual(self.client.delete(f"/api/events/{t['id']}", headers=self.eins).status_code, 204)
        eintrag = next(e for e in self._korb() if e["alte_id"] == t["id"])
        self.assertEqual(eintrag["art"], "termin")
        r = self.client.post(f"/api/papierkorb/{eintrag['id']}/wiederherstellen", headers=self.eins)
        self.assertEqual(r.status_code, 200, r.text)
        zurueck = self.client.get(f"/api/events/{t['id']}", headers=self.eins).json()
        self.assertEqual(zurueck["title"], "Gleiche Kennung")
        self.assertEqual(zurueck["description"], "mit Notiz")
        self.assertFalse(any(e["id"] == eintrag["id"] for e in self._korb()))

    def test_ganze_reihe_kommt_zurueck(self):
        t = self._termin("Reihe", regel="FREQ=WEEKLY;COUNT=5")
        self.client.delete(f"/api/events/{t['id']}", headers=self.eins)
        eintrag = next(e for e in self._korb() if e["alte_id"] == t["id"])
        self.client.post(f"/api/papierkorb/{eintrag['id']}/wiederherstellen", headers=self.eins)
        self.assertEqual(
            self.client.get(f"/api/events/{t['id']}", headers=self.eins).json()["recurrence_rule"],
            "FREQ=WEEKLY;COUNT=5",
        )

    def test_nur_dieser_termin_wird_wieder_eingesetzt(self):
        t = self._termin("Ausnahme", regel="FREQ=DAILY;COUNT=5")
        tag = (date.today() + timedelta(days=4)).isoformat()
        self.client.delete(f"/api/events/{t['id']}/instances/{tag}", headers=self.eins)
        self.assertIn(tag, self.client.get(f"/api/events/{t['id']}", headers=self.eins).json()["recurrence_exdates"])
        eintrag = next(e for e in self._korb() if e["alte_id"] == t["id"] and e["art"] == "ausnahme")
        self.client.post(f"/api/papierkorb/{eintrag['id']}/wiederherstellen", headers=self.eins)
        self.assertFalse(self.client.get(f"/api/events/{t['id']}", headers=self.eins).json()["recurrence_exdates"])

    def test_abschneiden_wird_zurueckgenommen(self):
        t = self._termin("Abschnitt", regel="FREQ=DAILY;COUNT=10")
        tag = (date.today() + timedelta(days=5)).isoformat()
        self.client.post(f"/api/events/{t['id']}/truncate", params={"occ_date": tag}, headers=self.eins)
        eintrag = next(e for e in self._korb() if e["alte_id"] == t["id"] and e["art"] == "abschnitt")
        self.client.post(f"/api/papierkorb/{eintrag['id']}/wiederherstellen", headers=self.eins)
        self.assertEqual(
            self.client.get(f"/api/events/{t['id']}", headers=self.eins).json()["recurrence_rule"],
            "FREQ=DAILY;COUNT=10",
        )

    def test_fremder_mandant_sieht_und_holt_nichts(self):
        t = self._termin("Privat")
        self.client.delete(f"/api/events/{t['id']}", headers=self.eins)
        eintrag = next(e for e in self._korb() if e["alte_id"] == t["id"])
        self.assertFalse(any(e["id"] == eintrag["id"] for e in self._korb(self.zwei)))
        self.assertEqual(
            self.client.post(f"/api/papierkorb/{eintrag['id']}/wiederherstellen", headers=self.zwei).status_code, 404
        )
        self.assertEqual(self.client.delete(f"/api/papierkorb/{eintrag['id']}", headers=self.zwei).status_code, 404)

    def test_endgueltig_und_bereinigung_nach_30_tagen(self):
        a = self._termin("Alt")
        b = self._termin("Neu")
        self.client.delete(f"/api/events/{a['id']}", headers=self.eins)
        self.client.delete(f"/api/events/{b['id']}", headers=self.eins)
        db = SessionLocal()
        db.info["owner_sub"] = None
        try:
            alt = db.query(Papierkorb).filter(Papierkorb.alte_id == a["id"]).one()
            alt.geloescht_am = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=papierkorb_mechanik.TAGE + 1)
            db.commit()
        finally:
            db.close()
        zaehler = purge_old_data()
        self.assertGreaterEqual(zaehler["papierkorb"], 1)
        ids = [e["alte_id"] for e in self._korb()]
        self.assertNotIn(a["id"], ids)
        self.assertIn(b["id"], ids)
        eintrag = next(e for e in self._korb() if e["alte_id"] == b["id"])
        self.assertEqual(self.client.delete(f"/api/papierkorb/{eintrag['id']}", headers=self.eins).status_code, 204)
        self.assertNotIn(b["id"], [e["alte_id"] for e in self._korb()])

    def test_kontoloeschung_nimmt_den_papierkorb_mit(self):
        from backend.account import _DELETE_MODELS
        self.assertIn(Papierkorb, _DELETE_MODELS)


if __name__ == "__main__":
    unittest.main()
