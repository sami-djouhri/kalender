"""Rueckfragen zu geplanten Fenstern (`backend/rueckfragen.py`).

Was hier geprueft wird und warum gerade das:

* **Gefragt wird nur im unsicheren Band.** Ein Fenster voller Video am Handy ist
  klar nicht gelesen (keine Frage), ein Fenster bei ausgeschaltetem Handy ist
  unsicher (Frage).
* **Eigene Messung beantwortet die Frage**: eine zugeordnete App im Fenster
  heisst, es wird nicht gefragt.
* **Werkzeug beim Lernen stoert nicht**, beim Lesen schon halb.
* **Hoechstens zwei Fragen**, und eine beantwortete kommt nicht wieder.
* **Die Antwort wirkt ueber die vorhandenen Wege**: ja ist ein Haken (Sitzung
  erledigt, manuelle Messung), nein setzt verpasst, nichts davon landet in den
  Handy-Zeilen.
* **Antworten lehren die Basis.**
"""

import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-rueckfragen.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend import handzeit, rueckfragen
from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
from backend.models import Habit, HabitQuelle, HabitSession, ZeitIst, ZeitRueckfrage


class RueckfragenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.auth = {"Authorization": f"Bearer {create_jwt_token()}"}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def setUp(self):
        with SessionLocal() as db:
            for modell in (ZeitRueckfrage, ZeitIst, HabitQuelle, HabitSession, Habit):
                db.query(modell).delete()
            db.commit()
        self.jetzt = datetime.now().replace(hour=21, minute=0, second=0, microsecond=0)
        uhr = mock.patch.object(handzeit, "jetzt", return_value=self.jetzt)
        uhr.start()
        self.addCleanup(uhr.stop)

    def _habit(self, name="Lesen", kategorie="lesen"):
        with SessionLocal() as db:
            h = Habit(name=name, category=kategorie)
            db.add(h)
            db.commit()
            return h.id

    def _sitzung(self, habit_id, stunden_vorher=3, dauer_min=60, status="pending"):
        start = self.jetzt - timedelta(hours=stunden_vorher)
        with SessionLocal() as db:
            s = HabitSession(habit_id=habit_id, start=start, end=start + timedelta(minutes=dauer_min),
                             status=status, week_iso="2026-W49")
            db.add(s)
            db.commit()
            return s.id, start

    def _handy(self, kennung, start, minuten, art="handy", titel=None):
        with SessionLocal() as db:
            db.add(ZeitIst(date=start.date(), start=start, end=start + timedelta(minutes=minuten),
                           art=art, titel=titel or kennung, quelle="handy",
                           extern_id=f"{kennung}@{start.isoformat()}", taetigkeit=kennung))
            db.commit()

    def _fragen(self, alle=False):
        r = self.client.get("/api/zeit/rueckfragen" + ("?alle=true" if alle else ""), headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["fragen"]

    def test_handy_aus_ist_unsicher_und_wird_gefragt(self):
        sid, _ = self._sitzung(self._habit())
        fragen = self._fragen()
        self.assertEqual([f["session_id"] for f in fragen], [sid])
        self.assertEqual(fragen[0]["grund"], "Handy war aus")
        self.assertAlmostEqual(fragen[0]["wahrscheinlichkeit"], 0.5, places=2)

    def test_volles_video_ist_klar_und_wird_nicht_gefragt(self):
        sid, start = self._sitzung(self._habit())
        self._handy("kategorie:video", start, 60, titel="Video-Apps")
        self.assertEqual(self._fragen(), [])
        alle = self._fragen(alle=True)
        self.assertEqual(alle[0]["wahrscheinlichkeit"], 0.0)
        self.assertIn("Video-Apps 60 min", alle[0]["grund"])

    def test_eigene_app_beantwortet_die_frage(self):
        hid = self._habit("Sprachen", "lernen")
        with SessionLocal() as db:
            db.add(HabitQuelle(habit_id=hid, dienst="handy", kennung="com.beispiel.sprachen"))
            db.commit()
        _, start = self._sitzung(hid)
        with SessionLocal() as db:
            db.add(ZeitIst(date=start.date(), start=start, end=start + timedelta(minutes=45),
                           art="lernen", quelle="handy", extern_id="x", genau=True,
                           taetigkeit="com.beispiel.sprachen"))
            db.commit()
        self.assertEqual(self._fragen(alle=True), [])

    def test_werkzeug_stoert_beim_lernen_nicht_beim_lesen_halb(self):
        self.assertEqual(rueckfragen.gewicht("lernen", "produktiv"), 0.0)
        self.assertEqual(rueckfragen.gewicht("lesen", "produktiv"), 0.5)
        self.assertEqual(rueckfragen.gewicht("sport", "video"), 0.0)
        self.assertEqual(rueckfragen.gewicht("sport", "spiel"), 1.0)

    def test_hoechstens_zwei_und_beantwortet_kommt_nicht_wieder(self):
        hid = self._habit()
        ids = [self._sitzung(hid, stunden_vorher=h)[0] for h in (3, 6, 9)]
        fragen = self._fragen()
        self.assertEqual(len(fragen), 2)
        # Gleich unsicher: das juengste Fenster zuerst.
        self.assertEqual(fragen[0]["session_id"], ids[0])
        r = self.client.post(f"/api/zeit/rueckfragen/{ids[0]}", json={"antwort": "unklar"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn(ids[0], [f["session_id"] for f in self._fragen(alle=True)])
        r = self.client.post(f"/api/zeit/rueckfragen/{ids[0]}", json={"antwort": "ja"}, headers=self.auth)
        self.assertEqual(r.status_code, 409)

    def test_ja_ist_ein_haken_nicht_eine_handyzeile(self):
        sid, start = self._sitzung(self._habit())
        self._handy("kategorie:social", start, 10)
        r = self.client.post(f"/api/zeit/rueckfragen/{sid}", json={"antwort": "ja"}, headers=self.auth)
        self.assertEqual(r.json(), {"antwort": "ja", "minuten": 60})
        with SessionLocal() as db:
            self.assertEqual(db.get(HabitSession, sid).status, "completed")
            haken = db.query(ZeitIst).filter(ZeitIst.quelle == "timer").one()
            self.assertEqual(haken.bestaetigt, "manuell")
            handy = db.query(ZeitIst).filter(ZeitIst.quelle == "handy").one()
            self.assertEqual(handy.bestaetigt, "automatisch")

    def test_teils_nimmt_minuten_und_prueft_die_grenze(self):
        sid, start = self._sitzung(self._habit())
        r = self.client.post(f"/api/zeit/rueckfragen/{sid}", json={"antwort": "teils", "minuten": 90},
                             headers=self.auth)
        self.assertEqual(r.status_code, 422)
        r = self.client.post(f"/api/zeit/rueckfragen/{sid}", json={"antwort": "teils", "minuten": 20},
                             headers=self.auth)
        self.assertEqual(r.json()["minuten"], 20)
        with SessionLocal() as db:
            haken = db.query(ZeitIst).filter(ZeitIst.quelle == "timer").one()
            self.assertEqual((haken.end - haken.start), timedelta(minutes=20))

    def test_nein_setzt_verpasst(self):
        sid, _ = self._sitzung(self._habit(), status="accepted")
        self.client.post(f"/api/zeit/rueckfragen/{sid}", json={"antwort": "nein"}, headers=self.auth)
        with SessionLocal() as db:
            self.assertEqual(db.get(HabitSession, sid).status, "missed")

    def test_laufendes_fenster_ist_keine_frage(self):
        sid, _ = self._sitzung(self._habit(), stunden_vorher=0, dauer_min=60)
        self.assertEqual(self._fragen(alle=True), [])
        r = self.client.post(f"/api/zeit/rueckfragen/{sid}", json={"antwort": "ja"}, headers=self.auth)
        self.assertEqual(r.status_code, 422)

    def test_aelter_als_48_stunden_wird_nicht_gefragt(self):
        self._sitzung(self._habit(), stunden_vorher=50)
        self.assertEqual(self._fragen(alle=True), [])

    def test_antworten_lehren_die_basis(self):
        hid = self._habit()
        with SessionLocal() as db:
            for i in range(4):
                db.add(ZeitRueckfrage(session_id=f"alt-{i}", habit_id=hid, antwort="ja", wahrscheinlichkeit=0.5))
            db.commit()
            self.assertAlmostEqual(rueckfragen.basis(db, hid), 5 / 6)
        # Mit hoher Basis und ausgeschaltetem Handy ist das Fenster sicher: keine Frage.
        self._sitzung(hid)
        self.assertEqual(self._fragen(), [])

    def test_zerstueckelt_kostet(self):
        sid, start = self._sitzung(self._habit("Lernen", "lernen"))
        for i in range(20):
            self._handy("kategorie:produktiv", start + timedelta(minutes=3 * i), 1)
        f = self._fragen(alle=True)[0]
        self.assertIn("oft gewechselt", f["grund"])
        self.assertLess(f["wahrscheinlichkeit"], 0.45)


if __name__ == "__main__":
    unittest.main()
