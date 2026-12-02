"""Statistik „wohin geht die Zeit": Woche gegen Vorwoche, geplant gegen getan.

Geprueft wird, dass die Statistik dieselben Zahlen nennt wie Bilanz und Planer:
nur zaehlende Messungen, zugeschnitten, Ueberdeckung von Haken und Messung einmal,
und dass die Taetigkeit den Namen ihres Wochenziels traegt statt einer Kennung.
"""

import os
import unittest
from datetime import date, datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-zeitstatistik.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend import zeitstatistik
from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
import backend.tenant  # noqa: F401
from backend.models import Habit, HabitQuelle, HabitSession, ZeitIst

MO = date(2027, 3, 8)          # 2027-W10
VOR = MO - timedelta(days=7)   # 2027-W09


def um(tag, h, m=0):
    return datetime(tag.year, tag.month, tag.day, h, m)


class StatistikTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.lernen = Habit(name="Lagerlogistik", category="lernen", target_hours_per_week=2.0,
                            session_duration_minutes=60, active=True)
        self.schach = Habit(name="Schach", category="hobby", target_hours_per_week=1.0,
                            session_duration_minutes=30, active=True)
        self.ruht = Habit(name="Ohne Ziel", category="sonstige", target_hours_per_week=0,
                          session_duration_minutes=30, active=True)
        self.db.add_all([self.lernen, self.schach, self.ruht])
        self.db.commit()
        self.db.add_all([HabitQuelle(habit_id=self.lernen.id, dienst="lernstufe", kennung="ihk-logistik"),
                         HabitQuelle(habit_id=self.schach.id, dienst="schach", kennung="")])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def messung(self, s, e, quelle="lernstufe", kennung="ihk-logistik", art="lernen",
                bestaetigt="automatisch", titel=None):
        self.db.add(ZeitIst(date=s.date(), start=s, end=e, art=art, quelle=quelle, titel=titel,
                            taetigkeit=kennung, extern_id=f"{quelle}-{s.isoformat()}",
                            bestaetigt=bestaetigt, genau=True))
        self.db.commit()

    def sitzung(self, habit, s, e, status, woche="2027-W10"):
        self.db.add(HabitSession(habit_id=habit.id, start=s, end=e, status=status, week_iso=woche))
        self.db.commit()

    def rechne(self, jetzt=None):
        return zeitstatistik.woche(self.db, MO, jetzt or um(MO + timedelta(days=6), 23))

    def test_arten_mit_taetigkeit_unter_dem_namen_des_ziels(self):
        self.messung(um(MO, 10), um(MO, 11, 30))
        self.messung(um(MO + timedelta(days=1), 20), um(MO + timedelta(days=1), 20, 45),
                     quelle="schach", kennung="", art="spiel")
        self.messung(um(VOR, 10), um(VOR, 10, 30))
        s = self.rechne()
        self.assertEqual((s["woche"], s["vorwoche"]), ("2027-W10", "2027-W09"))
        arten = {a["art"]: a for a in s["arten"]}
        self.assertEqual(arten["lernen"]["minuten"], 90)
        self.assertEqual(arten["lernen"]["vorwoche_minuten"], 30)
        self.assertEqual(arten["lernen"]["name"], "Lernen")
        self.assertEqual(arten["lernen"]["taetigkeiten"],
                         [{"name": "Lagerlogistik", "minuten": 90, "vorwoche_minuten": 30}])
        self.assertEqual(arten["spiel"]["taetigkeiten"][0]["name"], "Schach")
        self.assertEqual(s["arten"][0]["art"], "lernen", "die groesste Art steht oben")
        self.assertEqual((s["minuten"], s["vorwoche_minuten"]), (135, 30))

    def test_offene_messung_zaehlt_nicht(self):
        self.messung(um(MO, 10), um(MO, 11), bestaetigt="offen")
        self.assertEqual(self.rechne()["arten"], [])

    def test_ohne_ziel_heisst_die_taetigkeit_wie_ihr_titel(self):
        self.messung(um(MO, 9), um(MO, 9, 40), quelle="timer", kennung="", art="aufgabe",
                     bestaetigt="manuell", titel="Keller")
        self.assertEqual(self.rechne()["arten"][0]["taetigkeiten"][0]["name"], "Keller")

    def test_geplant_gegen_getan(self):
        # Geplant 3 x 60 min, eine davon abgehakt waehrend der Melder lief, eine
        # verpasst, eine kommt noch. Verworfenes zaehlt nicht als geplant.
        self.sitzung(self.lernen, um(MO, 10), um(MO, 11), "completed")
        self.sitzung(self.lernen, um(MO + timedelta(days=1), 10), um(MO + timedelta(days=1), 11), "missed")
        self.sitzung(self.lernen, um(MO + timedelta(days=4), 10), um(MO + timedelta(days=4), 11), "pending")
        self.sitzung(self.lernen, um(MO + timedelta(days=2), 10), um(MO + timedelta(days=2), 11), "dismissed")
        self.messung(um(MO, 10, 30), um(MO, 11, 30))
        self.sitzung(self.lernen, um(VOR, 10), um(VOR, 10, 45), "completed", woche="2027-W09")
        ziele = {z["name"]: z for z in self.rechne(jetzt=um(MO + timedelta(days=3), 12))["ziele"]}
        self.assertNotIn("Ohne Ziel", ziele, "ohne Wochenziel nichts zu vergleichen")
        z = ziele["Lagerlogistik"]
        self.assertEqual(z["ziel_minuten"], 120)
        self.assertEqual(z["geplant_minuten"], 180)
        self.assertEqual(z["liegen_geblieben_minuten"], 60, "nur die verpasste, die kommende noch nicht")
        self.assertEqual(z["getan_minuten"], 90, "Haken 10-11 und Messung 10:30-11:30 vereinigt")
        self.assertEqual(z["vorwoche_getan_minuten"], 45)
        self.assertEqual(ziele["Schach"]["getan_minuten"], 0)


class StatistikHttpTest(unittest.TestCase):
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

    def test_route_mit_woche_und_ohne_anmeldung(self):
        r = self.client.get("/api/zeit/statistik", params={"week": "2027-W10"}, headers=self.auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["von"], "2027-03-08")
        self.assertEqual(self.client.get("/api/zeit/statistik?week=quatsch", headers=self.auth).status_code, 400)
        self.assertEqual(self.client.get("/api/zeit/statistik").status_code, 401)


if __name__ == "__main__":
    unittest.main()
