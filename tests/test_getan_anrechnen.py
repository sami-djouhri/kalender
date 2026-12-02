"""Getanes anrechnen: gemessene und abgehakte Zeit senken den Rest der Woche.

Owner 2026-11-15 („Ja, anrechnen"): Wunsch 5 h, ein Melder hat schon 3 h
gemessen, dann plant der Kalender fuer den Rest der Woche nur noch 2 h.
Nachgeholt wird nicht. Was hier geprueft wird:

* **Vereinigt statt addiert.** Eine abgehakte Sitzung, waehrend der der Melder
  lief, ist eine Stunde und nicht zwei.
* **Heute Abgehaktes zaehlt nicht doppelt.** Der Planer zieht die Sitzungen der
  Woche selbst ab; die Anrechnung darf sie nicht noch einmal abziehen.
* **Der Planer legt danach wirklich weniger** (schedule_week, nicht nur budget).
* **Lernziele zaehlen gemessene Zeit als gelernt.**
"""

import os
import unittest
from datetime import date, datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-getan.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend.config import settings
from backend.database import Base, engine, get_db
from backend.main import app
import backend.tenant  # noqa: F401
from backend import budget, lernziele, wochenbilanz
from backend.models import Calendar, Habit, HabitQuelle, HabitSession, ZeitIst
from backend.scheduler import schedule_week
from backend.system_calendars import DAYTYPE_CALENDARS, TERMINE_CAL_ID, WEGE_CALENDAR_ID

# Eine Woche in der Zukunft: alle Tage sind offen, das Ergebnis haengt nicht vom Testtag ab.
MO = date(2027, 3, 8)


def um(tag, h, m=0):
    return datetime(tag.year, tag.month, tag.day, h, m)


class VereinigtTest(unittest.TestCase):
    def test_ueberdeckung_zaehlt_einmal(self):
        a = (um(MO, 10), um(MO, 11))
        b = (um(MO, 10, 30), um(MO, 12))
        c = (um(MO, 14), um(MO, 14, 30))
        self.assertEqual(wochenbilanz.vereinigt_minuten([a, b, c]), 150)

    def test_leer_und_verkehrt(self):
        self.assertEqual(wochenbilanz.vereinigt_minuten([]), 0)
        self.assertEqual(wochenbilanz.vereinigt_minuten([(um(MO, 11), um(MO, 10))]), 0)


class AnrechnenTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = next(get_db())
        for cid, name in ((TERMINE_CAL_ID, "Termine"), (WEGE_CALENDAR_ID, "Wege"),
                          (DAYTYPE_CALENDARS["arbeit"], "Arbeit")):
            self.db.add(Calendar(id=cid, name=name, is_system=True))
        self.db.commit()
        self.habit = Habit(name="Lagerlogistik", category="sonstige", target_hours_per_week=5.0,
                           session_duration_minutes=60, weekday_start="10:00", weekday_end="20:00",
                           weekend_start="10:00", weekend_end="18:00", active=True)
        self.db.add(self.habit)
        self.db.commit()
        self.db.add(HabitQuelle(habit_id=self.habit.id, dienst="lernstufe", kennung="ihk-logistik"))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def messung(self, s, e, kennung="ihk-logistik", bestaetigt="automatisch"):
        self.db.add(ZeitIst(date=s.date(), start=s, end=e, art="lernen", quelle="lernstufe",
                            taetigkeit=kennung, extern_id=f"t-{s.isoformat()}-{kennung}",
                            bestaetigt=bestaetigt, genau=True))
        self.db.commit()

    def sitzung(self, s, e, status="completed"):
        self.db.add(HabitSession(habit_id=self.habit.id, start=s, end=e, status=status,
                                 week_iso="2027-W10"))
        self.db.commit()

    def test_gemessen_senkt_den_bedarf_auf_den_rest(self):
        """Das Beispiel aus der Frage: 5 h Wunsch, 3 h gemessen, 2 h Rest."""
        self.messung(um(MO, 10), um(MO, 13))
        w = budget.woche(self.db, MO)
        self.assertAlmostEqual(w["bedarf"][self.habit.id], 120, delta=0.5)

    def test_ohne_messung_bleibt_der_wunsch(self):
        w = budget.woche(self.db, MO)
        self.assertAlmostEqual(w["bedarf"][self.habit.id], 300, delta=0.5)

    def test_fremde_kennung_und_offene_messung_zaehlen_nicht(self):
        self.messung(um(MO, 10), um(MO, 13), kennung="comptia")
        self.messung(um(MO, 14), um(MO, 15), bestaetigt="offen")
        w = budget.woche(self.db, MO)
        self.assertAlmostEqual(w["bedarf"][self.habit.id], 300, delta=0.5)

    def test_mehr_als_der_wunsch_gibt_null_nicht_minus(self):
        self.messung(um(MO, 9), um(MO, 15))
        w = budget.woche(self.db, MO)
        self.assertEqual(w["bedarf"][self.habit.id], 0)

    def test_sitzung_waehrend_der_messung_zaehlt_einmal(self):
        start = um(MO - timedelta(days=7), 10)  # Vorwoche: weder heute noch geplant
        self.messung(start, start + timedelta(hours=1))
        self.sitzung(start, start + timedelta(hours=1))
        getan = wochenbilanz.getan_minuten(self.db, self.habit.id, start.replace(hour=0),
                                           start.replace(hour=0) + timedelta(days=1))
        self.assertEqual(getan, 60)

    def test_abgehakte_sitzung_ab_heute_zieht_der_planer_selbst_ab(self):
        """Ab heute (die Testwoche liegt ganz in der Zukunft) gehoert eine abgehakte
        Sitzung dem Planer: er rechnet sie gegen das Ziel. Die Anrechnung zaehlt nur
        die Messung ausserhalb der Sitzung, sonst fiele die Stunde zweimal weg."""
        self.sitzung(um(MO, 10), um(MO, 11))
        self.messung(um(MO, 10), um(MO, 12))
        self.assertAlmostEqual(budget.getan_fuer_planung(self.db, self.habit.id, MO), 60, delta=0.5)

    def test_planer_legt_nur_noch_den_rest(self):
        self.db.info["_fuellgrad_probe"] = 0
        ohne = schedule_week(self.db, MO)
        self.assertGreater(ohne, 0)
        gelegt_ohne = self._geplant()
        self.assertGreater(gelegt_ohne, 150)

        self.messung(um(MO, 6), um(MO, 9))
        self.db.info.clear()
        self.db.info["_fuellgrad_probe"] = 0
        schedule_week(self.db, MO)
        gelegt_mit = self._geplant()
        self.assertLessEqual(gelegt_mit, 125)
        self.assertGreater(gelegt_mit, 0)

    def _geplant(self) -> float:
        return sum((s.end - s.start).total_seconds() / 60
                   for s in self.db.query(HabitSession).filter(
                       HabitSession.habit_id == self.habit.id,
                       HabitSession.status == "pending").all())

    def test_lernziel_zaehlt_gemessenes_als_gelernt(self):
        ziel = lernziele.anlegen(self.db, "IHK", MO + timedelta(weeks=4), 20, self.habit.id, termin=False)
        ziel.created_at = datetime(2027, 3, 1)
        self.db.commit()
        self.messung(um(MO, 10), um(MO, 12))
        gelernt = lernziele.gelernt_minuten(self.db, ziel, jetzt=um(MO, 23))
        self.assertAlmostEqual(gelernt, 120, delta=0.5)



class LernstufeEingangTest(unittest.TestCase):
    """Genau das Format, das Lernstufe schickt (lib/lernzeit.ts `alsEintrag`):
    eine Zeile je Minute, UTC mit Z, genau, Art `lernen`. Kommt es an und zaehlt
    es ueber die Quelle `lernstufe/ihk-logistik` aufs Ziel?"""

    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def setUp(self):
        self._alt = (settings.ZEIT_INGEST_TOKEN, settings.ZEIT_INGEST_TOKENS)
        settings.ZEIT_INGEST_TOKEN = ""
        settings.ZEIT_INGEST_TOKENS = "lernstufe:geheim-lernstufe"

    def tearDown(self):
        settings.ZEIT_INGEST_TOKEN, settings.ZEIT_INGEST_TOKENS = self._alt

    def test_minuten_kommen_an_und_zaehlen_aufs_ziel(self):
        db = next(get_db())
        habit = Habit(name="Lagerlogistik", category="sonstige", target_hours_per_week=5.0,
                      session_duration_minutes=60, weekday_start="10:00", weekday_end="20:00",
                      weekend_start="10:00", weekend_end="18:00", active=True)
        db.add(habit)
        db.commit()
        db.add(HabitQuelle(habit_id=habit.id, dienst="lernstufe", kennung="ihk-logistik"))
        db.commit()

        eintraege = []
        for i in range(30):
            start = datetime(2027, 3, 8, 16, i)
            eintraege.append({
                "quelle": "lernstufe", "start": start.isoformat() + ".000Z",
                "ende": (start + timedelta(minutes=1)).isoformat() + ".000Z",
                "art": "lernen", "taetigkeit": "ihk-logistik",
                "extern_id": f"lernstufe:ihk-logistik:{start.isoformat()[:16]}",
                "bestaetigt": "automatisch", "genau": True,
            })
        antwort = self.client.post("/api/zeit/ingest", json={"eintraege": eintraege},
                                   headers={"X-Zeit-Token": "geheim-lernstufe"})
        self.assertEqual(antwort.status_code, 200, antwort.text)
        self.assertEqual(antwort.json()["aufgenommen"], 30)
        # Nachmelden derselben Minuten (Lernstufe nach einem Ausfall) zaehlt nicht doppelt.
        self.client.post("/api/zeit/ingest", json={"eintraege": eintraege},
                         headers={"X-Zeit-Token": "geheim-lernstufe"})

        db.expire_all()
        db.info.clear()
        from backend.wochenbilanz import gemessene_minuten
        self.assertEqual(gemessene_minuten(db, habit, MO)["minuten"], 30)
        self.assertAlmostEqual(budget.woche(db, MO)["bedarf"][habit.id], 270, delta=0.5)
        db.close()


if __name__ == "__main__":
    unittest.main()
