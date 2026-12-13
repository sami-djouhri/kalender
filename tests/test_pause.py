"""Rauchpause und Schlaf (`backend/pause.py`, `backend/schlaf.py`, 2026-12-12).

* Der Block liegt 2,5 min vor und nach der Meldung, mindestens 5 min.
* Eine laufende Sitzung wird um die verlorene Zeit verlaengert, wenn dahinter
  Platz ist, sonst nur als gekuerzt gemeldet; der Knopf „naechste schieben" folgt.
* Eine Sitzung, die in der Pause beginnt, rueckt dahinter.
* Doppelt gemeldet (Chat und Sprache) ist eine Pause.
* Schlaf wird beim Aufwachen als Ist abgelegt, ein Wackler nicht; wer eine Pause
  meldet, ist wach; im Schlaf und in der Pause bleiben ntfy-Erinnerungen aus.
"""

import os
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-pause.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend import handzeit, session_notifications
from backend.config import settings
from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
from backend.models import Habit, HabitSession, MandantEinstellung, ZeitIst

MO = date(2030, 3, 4)


def um(h, m=0, s=0, tag=MO):
    return datetime(tag.year, tag.month, tag.day, h, m, s)


class PauseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.kopf = {"Authorization": f"Bearer {create_jwt_token()}"}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def setUp(self):
        with SessionLocal() as db:
            db.query(HabitSession).delete()
            db.query(Habit).delete()
            db.query(ZeitIst).delete()
            db.query(MandantEinstellung).filter(MandantEinstellung.key.in_(
                ["anwesenheit", "pause", "schlaf"])).delete(synchronize_session=False)
            db.commit()
        tokens = mock.patch.object(settings, "ZEIT_INGEST_TOKENS", "anwesenheit:geheim,schach:anders")
        tokens.start()
        self.addCleanup(tokens.stop)
        uhr = mock.patch.object(handzeit, "jetzt", return_value=um(15))
        uhr.start()
        self.addCleanup(uhr.stop)

    def _jetzt(self, wert):
        handzeit.jetzt.return_value = wert

    def _habit(self, name):
        r = self.client.post("/api/habits", headers=self.kopf, json={"name": name, "category": "lesen"})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def _sitzung(self, habit_id, start, minuten=60):
        with SessionLocal() as db:
            s = HabitSession(habit_id=habit_id, start=start, end=start + timedelta(minutes=minuten),
                             status="pending", week_iso="2030-W10")
            db.add(s)
            db.commit()
            return s.id

    def _zeiten(self, sid):
        with SessionLocal() as db:
            s = db.get(HabitSession, sid)
            return s.start.replace(tzinfo=None), s.end.replace(tzinfo=None)

    def _pause(self, wann, **json):
        self._jetzt(wann)
        return self.client.post("/api/zeit/pause", headers=self.kopf, json=json)

    # ── Block ──

    def test_block_liegt_um_die_meldung(self):
        r = self._pause(um(15, 30))
        self.assertEqual(r.status_code, 201, r.text)
        p = r.json()["pause"]
        self.assertEqual((p["start"], p["ende"], p["titel"]),
                         ("2030-03-04T15:27", "2030-03-04T15:32", "Rauchpause"))
        with SessionLocal() as db:
            z = db.query(ZeitIst).one()
            self.assertEqual((z.art, z.quelle, z.taetigkeit, z.bestaetigt), ("pause", "pause", "rauchen", "manuell"))
            self.assertEqual((z.start.replace(tzinfo=None), z.end.replace(tzinfo=None)),
                             (um(15, 27, 30), um(15, 32, 30)))

    def test_unter_fuenf_minuten_gibt_es_nicht(self):
        self.assertEqual(self._pause(um(15), minuten=3).status_code, 422)

    def test_doppelt_gemeldet_ist_eine_pause(self):
        self._pause(um(15, 30))
        r = self._pause(um(15, 33)).json()
        self.assertTrue(r["pause"]["doppelt"])
        self.assertEqual(r["pause"]["start"], "2030-03-04T15:27")
        with SessionLocal() as db:
            self.assertEqual(db.query(ZeitIst).count(), 1)

    def test_laufende_sitzung_wird_verlaengert(self):
        lesen = self._sitzung(self._habit("Lesen"), um(15), 60)
        r = self._pause(um(15, 30)).json()
        self.assertEqual([b["aktion"] for b in r["betroffen"]], ["verlaengert"])
        self.assertEqual(r["betroffen"][0]["verloren_min"], 5)
        self.assertEqual(self._zeiten(lesen), (um(15), um(16, 5)))

    def test_ohne_platz_dahinter_gekuerzt_und_naechste_schiebbar(self):
        lesen = self._sitzung(self._habit("Lesen"), um(15), 60)
        sport = self._sitzung(self._habit("Gitarre"), um(16), 30)
        r = self._pause(um(15, 30)).json()
        self.assertEqual(r["betroffen"][0]["aktion"], "gekuerzt")
        self.assertEqual(self._zeiten(lesen), (um(15), um(16)))
        self.assertEqual(r["naechste"]["session_id"], sport)
        schieben = [a for a in r["aktionen"] if a["aktion"] == "schieben" and a["minuten"] == 15]
        self.assertEqual(len(schieben), 1)
        a = self.client.post("/api/zeit/pause/aktion", headers=self.kopf,
                             json={"aktion": "schieben", "session_id": sport, "minuten": 15})
        self.assertEqual(a.status_code, 200, a.text)
        self.assertEqual(self._zeiten(sport), (um(16, 15), um(16, 45)))

    def test_schieben_auf_belegtes_wird_abgelehnt(self):
        erste = self._sitzung(self._habit("Lesen"), um(16), 30)
        self._sitzung(self._habit("Gitarre"), um(16, 40), 30)
        self._pause(um(15, 50))
        a = self.client.post("/api/zeit/pause/aktion", headers=self.kopf,
                             json={"aktion": "schieben", "session_id": erste, "minuten": 15})
        self.assertEqual(a.status_code, 409, a.text)
        self.assertEqual(self._zeiten(erste), (um(16), um(16, 30)))

    def test_sitzung_in_der_pause_rueckt_dahinter(self):
        lesen = self._sitzung(self._habit("Lesen"), um(15, 31), 30)
        r = self._pause(um(15, 30)).json()
        self.assertEqual(r["betroffen"][0]["aktion"], "verschoben")
        self.assertEqual(self._zeiten(lesen), (um(15, 33), um(16, 3)))

    def test_verlaengern_raeumt_wieder_auf(self):
        lesen = self._sitzung(self._habit("Lesen"), um(15), 60)
        self._pause(um(15, 30))
        a = self.client.post("/api/zeit/pause/aktion", headers=self.kopf,
                             json={"aktion": "verlaengern", "minuten": 5})
        self.assertEqual(a.status_code, 200, a.text)
        self.assertEqual(a.json()["pause"]["ende"], "2030-03-04T15:37")
        self.assertEqual(self._zeiten(lesen), (um(15), um(16, 10)))

    def test_zustand_zeigt_pause_und_was_dran_ist(self):
        self._sitzung(self._habit("Lesen"), um(15), 60)
        self._pause(um(15, 30))
        z = self.client.get("/api/zeit/zustand", headers=self.kopf).json()
        self.assertEqual(z["pause"]["titel"], "Rauchpause")
        self.assertEqual(z["jetzt_dran"]["titel"], "Lesen")
        self.assertIsNone(z["zuhause"])

    # ── Home Assistant ──

    def _melden(self, wann, zuhause=True, schlaeft=None, token="geheim"):
        self._jetzt(wann)
        json = {"zuhause": zuhause}
        if schlaeft is not None:
            json["schlaeft"] = schlaeft
        return self.client.post("/api/zeit/anwesenheit", headers={"X-Zeit-Token": token}, json=json)

    def test_sprachsatz_braucht_den_melder_token(self):
        self._jetzt(um(15))
        falsch = self.client.post("/api/zeit/pause/melden", headers={"X-Zeit-Token": "anders"}, json={})
        self.assertEqual(falsch.status_code, 401)
        r = self.client.post("/api/zeit/pause/melden", headers={"X-Zeit-Token": "geheim"}, json={})
        self.assertEqual(r.status_code, 200, r.text)
        with SessionLocal() as db:
            self.assertEqual(db.query(ZeitIst).one().roh_typ, "sprache")

    def test_nacht_wird_beim_aufwachen_abgelegt(self):
        for wann, s in [(um(23), True), (um(23, 30), True)]:
            self._melden(wann, schlaeft=s)
        nachts = [um(23, 30) + timedelta(minutes=30 * i) for i in range(1, 16)]
        for wann in nachts:
            self._melden(wann, schlaeft=True)
        r = self._melden(um(7, 5, tag=MO + timedelta(days=1)), schlaeft=False).json()
        self.assertTrue(r["schlafwechsel"])
        with SessionLocal() as db:
            z = db.query(ZeitIst).filter(ZeitIst.art == "schlaf").one()
            self.assertEqual((z.start.replace(tzinfo=None), z.end.replace(tzinfo=None)),
                             (um(23), um(7, 5, tag=MO + timedelta(days=1))))

    def test_wackler_ist_kein_schlaf(self):
        self._melden(um(15), schlaeft=True)
        self._melden(um(15, 10), schlaeft=False)
        with SessionLocal() as db:
            self.assertEqual(db.query(ZeitIst).count(), 0)

    def test_ohne_feld_bleibt_der_schlaf_unberuehrt(self):
        self._melden(um(23), schlaeft=True)
        self._melden(um(23, 30))
        z = self.client.get("/api/zeit/zustand", headers=self.kopf).json()
        self.assertTrue(z["schlaf"]["schlaeft"])
        self.assertTrue(z["zuhause"])

    def test_wer_eine_pause_meldet_ist_wach(self):
        self._melden(um(14), schlaeft=True)
        self._pause(um(14, 40))
        z = self.client.get("/api/zeit/zustand", headers=self.kopf).json()
        self.assertFalse(z["schlaf"]["schlaeft"])
        with SessionLocal() as db:
            self.assertEqual(db.query(ZeitIst).filter(ZeitIst.art == "schlaf").count(), 1)

    def test_stummer_sensor_ist_unbekannt(self):
        self._melden(um(1), schlaeft=True)
        self._jetzt(um(2))
        z = self.client.get("/api/zeit/zustand", headers=self.kopf).json()
        self.assertIsNone(z["schlaf"]["schlaeft"])

    def test_keine_erinnerung_im_schlaf_und_in_der_pause(self):
        with SessionLocal() as db:
            self.assertFalse(session_notifications._gerade_still(db))
        self._melden(um(1), schlaeft=True)
        with SessionLocal() as db:
            self.assertTrue(session_notifications._gerade_still(db))
        self._melden(um(1, 10), schlaeft=False)
        self._pause(um(15))
        with SessionLocal() as db:
            self.assertTrue(session_notifications._gerade_still(db))
        self._jetzt(um(15, 10))
        with SessionLocal() as db:
            self.assertFalse(session_notifications._gerade_still(db))


if __name__ == "__main__":
    unittest.main()
