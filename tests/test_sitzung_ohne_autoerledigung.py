"""Sitzungen werden nicht mehr von selbst erledigt (seit 2026-11-07).

Bis dahin machten zwei Automatiken jede eingeplante Sitzung zu „erledigt":
beim Start wurde sie angenommen, am Ende erledigt, auch wenn in der Zeit etwas
anderes geschah (gemeldet 2026-11-06: „Unter Sitzungen sehe ich erledigtes,
dass ich nicht gemacht habe"). Erledigt ist sie jetzt nur per Haken oder Timer.

Gesichert wird beides an den zwei Leserouten, die vorher umschalteten, dazu der
neue Rueckweg ``nicht_gemacht``.
"""
import os
import unittest
from datetime import timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-autoerledigung.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend import handzeit
from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
from backend.models import Habit, HabitSession


class OhneAutoerledigungTest(unittest.TestCase):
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
            db.query(HabitSession).delete()
            db.query(Habit).delete()
            db.commit()
        self.jetzt = handzeit.jetzt()

    def _sitzung(self, status, beginn_vor_min, dauer_min=30, woche=None):
        with SessionLocal() as db:
            habit = Habit(name="Lesen", category="lesen", target_hours_per_week=3, max_session_minutes=90)
            db.add(habit)
            db.flush()
            beginn = self.jetzt - timedelta(minutes=beginn_vor_min)
            s = HabitSession(habit_id=habit.id, start=beginn, end=beginn + timedelta(minutes=dauer_min),
                             status=status, week_iso=woche or beginn.strftime("%G-W%V"))
            db.add(s)
            db.commit()
            return s.id

    def _status(self, sid):
        with SessionLocal() as db:
            return db.get(HabitSession, sid).status

    def _lesen(self):
        self.assertEqual(self.client.get("/api/habits/weekly-progress", headers=self.auth).status_code, 200)
        self.assertEqual(self.client.get("/api/habits/sessions/today", headers=self.auth).status_code, 200)

    def test_angenommen_und_vorbei_bleibt_angenommen(self):
        sid = self._sitzung("accepted", beginn_vor_min=60)
        self._lesen()
        self.assertEqual(self._status(sid), "accepted")

    def test_geplant_und_laufend_wird_nicht_angenommen(self):
        sid = self._sitzung("pending", beginn_vor_min=10)
        self._lesen()
        self.assertEqual(self._status(sid), "pending")

    def test_geplant_und_vorbei_bleibt_zwei_tage_abhakbar(self):
        sid = self._sitzung("pending", beginn_vor_min=60)
        self._lesen()
        self.assertEqual(self._status(sid), "pending")

    def test_geplant_und_laenger_vorbei_wird_verpasst(self):
        sid = self._sitzung("pending", beginn_vor_min=3 * 24 * 60, woche=self.jetzt.strftime("%G-W%V"))
        self._lesen()
        self.assertEqual(self._status(sid), "missed")

    def test_nicht_gemacht_nimmt_auch_erledigtes_zurueck(self):
        sid = self._sitzung("completed", beginn_vor_min=60)
        r = self.client.post(f"/api/habits/sessions/{sid}/action", json={"action": "nicht_gemacht"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._status(sid), "dismissed")
        with SessionLocal() as db:
            # Keine Neuplanung: die Zeit ist vorbei.
            self.assertEqual(db.query(HabitSession).count(), 1)

    def test_abbrechen_vor_dem_beginn_ist_absagen_nicht_erledigen(self):
        sid = self._sitzung("accepted", beginn_vor_min=-120)  # beginnt in zwei Stunden
        r = self.client.post(f"/api/habits/sessions/{sid}/action", json={"action": "cancelled"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._status(sid), "dismissed")


if __name__ == "__main__":
    unittest.main()
