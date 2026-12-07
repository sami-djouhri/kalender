"""Waechter fuer stille Melder (backend/melder_waechter.py)."""
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

from backend import melder_waechter as w
from backend.config import settings
from backend.database import Base, SessionLocal, engine
from backend.main import app
from backend.models import Habit, HabitQuelle, ZeitIst

JETZT = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)


class FristTest(unittest.TestCase):
    def test_viele_sitzungen_kurze_frist(self):
        self.assertEqual(w.frist_sekunden([Habit(target_hours_per_week=5, session_duration_minutes=30)]),
                         w.FRIST_MIN_S)

    def test_eine_sitzung_lange_frist(self):
        self.assertEqual(w.frist_sekunden([Habit(target_hours_per_week=0.5, session_duration_minutes=30)]),
                         w.FRIST_MAX_S)

    def test_dazwischen_drei_abstaende(self):
        frist = w.frist_sekunden([Habit(target_hours_per_week=1.75, session_duration_minutes=25)])
        self.assertAlmostEqual(frist / w.TAG_S, 5.0, places=2)

    def test_ziele_eines_melders_summieren(self):
        einzeln = w.frist_sekunden([Habit(target_hours_per_week=1, session_duration_minutes=60)])
        zwei = w.frist_sekunden([Habit(target_hours_per_week=1, session_duration_minutes=60)] * 2)
        self.assertLess(zwei, einzeln)

    def test_ohne_wochenziel_keine_frist(self):
        self.assertIsNone(w.frist_sekunden([Habit(target_hours_per_week=0, session_duration_minutes=30)]))
        self.assertIsNone(w.frist_sekunden([]))


class LageTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        sport = Habit(name="Sport", category="sport", target_hours_per_week=1.75, session_duration_minutes=25)
        ruht = Habit(name="Alt", category="sonstige", target_hours_per_week=2, active=False)
        self.db.add_all([sport, ruht])
        self.db.commit()
        self.db.add_all([
            HabitQuelle(habit_id=sport.id, dienst="fitness", kennung=""),
            HabitQuelle(habit_id=ruht.id, dienst="ruhend", kennung=""),
        ])
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def _tokens(self, wert):
        return mock.patch.object(settings, "ZEIT_INGEST_TOKENS", wert)

    def test_ohne_token_keine_reihe(self):
        # Ausgangszustand, kein Ausfall: ohne Token kann der Melder nicht liefern.
        with self._tokens(""):
            self.assertEqual(w.lage(self.db, JETZT, dienst_start=0), {})

    def test_ohne_aktives_ziel_keine_reihe(self):
        with self._tokens("ruhend:x,ohneziel:y"):
            self.assertEqual(w.lage(self.db, JETZT, dienst_start=0), {})

    def test_nie_geliefert_zaehlt_ab_dienststart(self):
        start = (JETZT - timedelta(days=6)).timestamp()
        with self._tokens("fitness:x"):
            stille, frist = w.lage(self.db, JETZT, dienst_start=start)["fitness"]
        self.assertEqual(stille, 6 * w.TAG_S)
        self.assertGreater(stille, frist)  # die Regel feuert

    def test_juengste_meldung_zaehlt(self):
        beginn = datetime(2026, 11, 22, 17, 0)
        self.db.add(ZeitIst(date=date(2026, 11, 22), start=beginn, end=beginn + timedelta(minutes=40),
                            art="training", quelle="fitness", extern_id="training-1",
                            created_at=datetime(2026, 11, 22, 18, 0)))
        self.db.commit()
        with self._tokens("fitness:x"):
            stille, frist = w.lage(self.db, JETZT, dienst_start=0)["fitness"]
        self.assertEqual(stille, 18 * 3600)
        self.assertLess(stille, frist)

    def test_handy_ohne_meldung_keine_reihe(self):
        # App nicht eingerichtet ist kein Ausfall.
        with self._tokens(""):
            self.assertNotIn("handy", w.lage(self.db, JETZT, dienst_start=0))

    def test_handy_ohne_token_mit_fester_frist(self):
        beginn = datetime(2026, 11, 22, 20, 0)
        self.db.add(ZeitIst(date=date(2026, 11, 22), start=beginn, end=beginn + timedelta(minutes=5),
                            art="handy", quelle="handy", extern_id="kategorie:video@1",
                            created_at=datetime(2026, 11, 22, 21, 0),
                            updated_at=datetime(2026, 11, 22, 22, 0)))
        self.db.commit()
        with self._tokens(""):
            stille, frist = w.lage(self.db, JETZT, dienst_start=0)["handy"]
        # juengster Abgleich (updated_at) zaehlt, nicht das erste Anlegen
        self.assertEqual(stille, 14 * 3600)
        self.assertEqual(frist, w.HANDY_FRIST_S)
        self.assertGreater(stille, frist)


class MetrikTest(unittest.TestCase):
    def test_reihen_in_metrics_ohne_titel(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        h = Habit(name="Geheimes Ziel", category="lesen", target_hours_per_week=1, session_duration_minutes=30)
        db.add(h)
        db.commit()
        db.add(HabitQuelle(habit_id=h.id, dienst="bibliothek", kennung=""))
        db.commit()
        db.close()
        try:
            with mock.patch.object(settings, "ZEIT_INGEST_TOKENS", "bibliothek:geheim-123"), TestClient(app) as c:
                text = c.get("/metrics").text
        finally:
            Base.metadata.drop_all(bind=engine)
        self.assertIn('kalender_zeit_melder_stille_sekunden{quelle="bibliothek"}', text)
        self.assertIn('kalender_zeit_melder_frist_sekunden{quelle="bibliothek"}', text)
        self.assertNotIn("Geheimes Ziel", text)
        self.assertNotIn("geheim-123", text)


if __name__ == "__main__":
    unittest.main()
