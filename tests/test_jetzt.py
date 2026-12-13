"""Was gerade läuft, und wie sich die Vorschläge danach richten (`backend/jetzt.py`, 2026-12-13).

* Gemessenes schlägt Geplantes: Handy gerade schlägt die geplante Sitzung.
* Ein Handy-Abschnitt älter als zehn Minuten ist keine Tätigkeit mehr (Stapelverzug).
* Im Schlaf gibt es keine Vorschläge.
* Unterwegs: Einkauf hoch, Lesen/Sport runter. Viel Handy: Bewegung hoch.
* Was gerade läuft oder heute schon gemessen ist, fliegt raus.
* Spät kein Sport.
"""

import json
import os
import unittest
from datetime import date, datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-jetzt.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

import backend.tenant  # noqa: F401  (Mandanten-Scoping wie im Dienst)
from backend import jetzt
from backend.database import Base, SessionLocal, engine
from backend.mandant_einstellungen import wert_setzen
from backend.models import Habit, HabitQuelle, HabitSession, MandantEinstellung, ZeitIst
from backend.tenant import _session_sub

MO = date(2030, 3, 4)


def um(h, m=0, tag=MO):
    return datetime(tag.year, tag.month, tag.day, h, m)


def kand(kind, score=50.0, habit_id=None, sid=None):
    return {"id": sid or f"{kind}:{habit_id or 'x'}", "kind": kind, "title": kind, "subtitle": "",
            "reason": "", "energy": "mittel", "duration_min": 30, "score": score,
            "source": "intern", "action": {"habit_id": habit_id} if habit_id else {}}


class AnpassenTest(unittest.TestCase):
    """Rein, ohne DB: jede Regel einzeln."""

    def test_schlaf_keine_vorschlaege(self):
        lage = {"taetigkeit": "schlaf"}
        self.assertEqual(jetzt.anpassen([kand("lesen"), kand("todo")], lage), [])
        self.assertEqual(jetzt.ruhe(lage), "du schläfst")

    def test_unterwegs_einkauf_hoch_lesen_runter(self):
        aus = {c["kind"]: c for c in jetzt.anpassen(
            [kand("einkauf"), kand("lesen"), kand("sport"), kand("todo")], {"zuhause": False})}
        self.assertEqual(aus["einkauf"]["score"], 75.0)
        self.assertIn("unterwegs", aus["einkauf"]["reason"])
        self.assertEqual(aus["lesen"]["score"], 25.0)
        self.assertEqual(aus["sport"]["score"], 25.0)
        self.assertEqual(aus["todo"]["score"], 50.0)

    def test_frisch_heim_erst_ankommen(self):
        aus = {c["kind"]: c for c in jetzt.anpassen(
            [kand("erholung"), kand("sport")], {"zuhause": True, "zuhause_seit_min": 5})}
        self.assertEqual(aus["erholung"]["score"], 65.0)
        self.assertIn("heimgekommen", aus["erholung"]["reason"])
        self.assertEqual(aus["sport"]["score"], 40.0)

    def test_viel_handy_bewegung_hoch(self):
        aus = {c["kind"]: c for c in jetzt.anpassen(
            [kand("sport"), kand("lesen"), kand("erholung"), kand("hobby")],
            {"zuhause": True, "handy_minuten_2h": 75})}
        self.assertEqual(aus["sport"]["score"], 62.0)
        self.assertIn("75 min Handy", aus["sport"]["reason"])
        self.assertEqual(aus["lesen"]["score"], 62.0)
        self.assertIn("Handy weglegen", aus["erholung"]["subtitle"])
        self.assertEqual(aus["hobby"]["score"], 50.0)

    def test_wenig_handy_nichts(self):
        aus = jetzt.anpassen([kand("sport")], {"zuhause": True, "handy_minuten_2h": 59})
        self.assertEqual(aus[0]["score"], 50.0)

    def test_laufende_gewohnheit_raus(self):
        aus = jetzt.anpassen([kand("lesen", habit_id="h1"), kand("hobby", habit_id="h2")],
                             {"taetigkeit": "handy", "habit_id": "h1"})
        self.assertEqual([c["action"]["habit_id"] for c in aus], ["h2"])

    def test_heute_gemessen_raus(self):
        lage = {"heute_je_gewohnheit": {"h1": 30, "h2": 29}}
        aus = jetzt.anpassen([kand("lesen", habit_id="h1"), kand("hobby", habit_id="h2")], lage)
        self.assertEqual([c["action"]["habit_id"] for c in aus], ["h2"])

    def test_beschaeftigt_freiwilliges_danach(self):
        aus = {c["kind"]: c for c in jetzt.anpassen(
            [kand("lesen"), kand("todo")], {"taetigkeit": "termin", "titel": "Zahnarzt"})}
        self.assertEqual(aus["lesen"]["score"], 35.0)
        self.assertIn("Zahnarzt", aus["lesen"]["reason"])
        self.assertEqual(aus["todo"]["score"], 50.0)

    def test_spaet_kein_sport(self):
        aus = {c["kind"]: c for c in jetzt.anpassen(
            [kand("sport"), kand("erholung")], {"spaet": True})}
        self.assertEqual(aus["sport"]["score"], 20.0)
        self.assertEqual(aus["erholung"]["score"], 60.0)

    def test_wanduhr_aus_zone(self):
        from zoneinfo import ZoneInfo
        utc = datetime(2030, 7, 1, 10, 0, 33, tzinfo=ZoneInfo("UTC"))
        self.assertEqual(jetzt.wanduhr_aus(utc), datetime(2030, 7, 1, 12, 0))


class ErkennenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)

    @classmethod
    def tearDownClass(cls):
        Base.metadata.drop_all(bind=engine)

    def setUp(self):
        self.db = SessionLocal()
        for m in (HabitQuelle, HabitSession, Habit, ZeitIst):
            self.db.query(m).delete()
        self.db.query(MandantEinstellung).filter(MandantEinstellung.key.in_(
            ["anwesenheit", "pause", "schlaf"])).delete(synchronize_session=False)
        self.db.commit()
        self.sub = _session_sub(self.db)
        self.addCleanup(self.db.close)

    def _anwesend(self, zuhause, seit, gemeldet):
        wert_setzen(self.db, self.sub, "anwesenheit", json.dumps({
            "wechsel": [{"z": zuhause, "t": seit.isoformat(timespec="minutes")}],
            "gemeldet": gemeldet.isoformat(timespec="minutes"), "antworten": {}}))
        self.db.commit()

    def _handy(self, von, bis, kennung="com.beispiel.lesen", art="handy", nr=1):
        self.db.add(ZeitIst(date=von.date(), start=von, end=bis, art=art, titel="App",
                            quelle="handy", extern_id=f"h{nr}", taetigkeit=kennung,
                            bestaetigt="automatisch"))
        self.db.commit()

    def _habit(self, name="Lesen", kategorie="lesen"):
        h = Habit(name=name, category=kategorie, target_hours_per_week=3)
        self.db.add(h)
        self.db.commit()
        return h

    def test_unterwegs(self):
        self._anwesend(False, um(14), um(14, 50))
        lage = jetzt.erkennen(self.db, self.sub, um(15))
        self.assertEqual(lage["taetigkeit"], "unterwegs")
        self.assertIs(lage["zuhause"], False)
        self.assertEqual(lage["weg_seit_min"], 60)

    def test_stummer_sensor_ist_unbekannt(self):
        self._anwesend(False, um(10), um(10))
        lage = jetzt.erkennen(self.db, self.sub, um(15))
        self.assertIsNone(lage["zuhause"])
        self.assertIsNone(lage["taetigkeit"])

    def test_handy_gerade_schlaegt_geplante_sitzung(self):
        h = self._habit()
        self.db.add(HabitQuelle(habit_id=h.id, dienst="handy", kennung="com.beispiel.lesen"))
        self.db.add(HabitSession(habit_id=h.id, start=um(14, 30), end=um(15, 30),
                                 status="pending", week_iso="2030-W10"))
        self.db.commit()
        self._handy(um(14, 40), um(14, 55))
        lage = jetzt.erkennen(self.db, self.sub, um(15))
        self.assertEqual(lage["taetigkeit"], "handy")
        self.assertEqual(lage["titel"], "Lesen")
        self.assertEqual(lage["habit_id"], h.id)
        self.assertEqual(lage["handy_minuten_2h"], 15)

    def test_alter_handy_abschnitt_ist_keine_taetigkeit(self):
        h = self._habit()
        self.db.add(HabitSession(habit_id=h.id, start=um(14, 30), end=um(15, 30),
                                 status="pending", week_iso="2030-W10"))
        self.db.commit()
        self._handy(um(14, 0), um(14, 45))
        lage = jetzt.erkennen(self.db, self.sub, um(15))
        self.assertEqual(lage["taetigkeit"], "sitzung")
        self.assertEqual(lage["sicher"], "geplant")
        self.assertEqual(lage["handy_minuten_2h"], 45)

    def test_heute_gemessen_je_gewohnheit(self):
        h = self._habit()
        self.db.add(HabitQuelle(habit_id=h.id, dienst="handy", kennung="com.beispiel.lesen"))
        self.db.commit()
        self._handy(um(9), um(9, 40))
        self._handy(um(23, 30, MO - timedelta(days=1)), um(0, 20), nr=2)
        lage = jetzt.erkennen(self.db, self.sub, um(15))
        # 40 min am Vormittag + 20 min nach Mitternacht, der Vortag zählt nicht
        self.assertEqual(lage["heute_je_gewohnheit"], {h.id: 60})

    def test_schlaf_vorne(self):
        wert_setzen(self.db, self.sub, "schlaf", json.dumps(
            {"schlaeft": True, "seit": "2030-03-04T00:30", "gemeldet": "2030-03-04T02:50"}))
        self.db.commit()
        self._handy(um(2, 40), um(2, 55))
        lage = jetzt.erkennen(self.db, self.sub, um(3))
        self.assertEqual(lage["taetigkeit"], "schlaf")
        self.assertTrue(lage["spaet"])


if __name__ == "__main__":
    unittest.main()
