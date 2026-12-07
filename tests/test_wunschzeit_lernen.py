"""Gelernte Wunschzeit (backend/wunschzeit_lernen.py)."""
import unittest
from datetime import date, datetime, timedelta

from backend import scheduler
from backend import wunschzeit_lernen as wl
from backend.database import Base, SessionLocal, engine
from backend.models import Habit, HabitQuelle, HabitSession, ZeitIst

HEUTE = date(2026, 12, 5)


def _abend(tage_zurueck: int, stunde: int = 21) -> tuple[datetime, datetime]:
    tag = HEUTE - timedelta(days=tage_zurueck)
    von = datetime(tag.year, tag.month, tag.day, stunde, 0)
    return von, von + timedelta(minutes=20)


class RegelTest(unittest.TestCase):
    def test_drei_abende_ergeben_abends(self):
        self.assertEqual(wl.aus_spannen([_abend(1), _abend(2), _abend(3)]), "abends")

    def test_zwei_tage_reichen_nicht(self):
        self.assertIsNone(wl.aus_spannen([_abend(1), _abend(2)]))

    def test_mehrere_am_selben_tag_eine_stimme(self):
        # vier Abende an einem Tag zaehlen einmal, also nur zwei Tage
        self.assertIsNone(wl.aus_spannen([_abend(1, 19), _abend(1, 20), _abend(1, 21), _abend(2)]))

    def test_unter_sechzig_prozent_nichts(self):
        spannen = [_abend(1), _abend(2), _abend(3, 9), _abend(4, 9)]
        self.assertIsNone(wl.aus_spannen(spannen))

    def test_sechzig_prozent_reichen(self):
        spannen = [_abend(1), _abend(2), _abend(3), _abend(4, 9), _abend(5, 15)]
        self.assertEqual(wl.aus_spannen(spannen), "abends")

    def test_tagesstimme_nach_minuten(self):
        tag = HEUTE - timedelta(days=1)
        kurz_morgens = (datetime(tag.year, tag.month, tag.day, 7, 0), datetime(tag.year, tag.month, tag.day, 7, 5))
        lang_abends = (datetime(tag.year, tag.month, tag.day, 20, 0), datetime(tag.year, tag.month, tag.day, 21, 0))
        self.assertEqual(wl.aus_spannen([kurz_morgens, lang_abends, _abend(2), _abend(3)]), "abends")

    def test_nachts_ausserhalb_aller_fenster_zaehlt_nicht(self):
        self.assertIsNone(wl.aus_spannen([_abend(1, 2), _abend(2, 2), _abend(3, 2)]))


class DatenTest(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.sprachen = Habit(name="Sprachen", category="lernen", target_hours_per_week=2, session_duration_minutes=20)
        self.sport = Habit(name="Sport", category="sport", target_hours_per_week=2, session_duration_minutes=30,
                           wunschzeit="morgens")
        self.lesen = Habit(name="Lesen", category="lesen", target_hours_per_week=1, session_duration_minutes=30)
        self.db.add_all([self.sprachen, self.sport, self.lesen])
        self.db.commit()
        self.db.add_all([
            HabitQuelle(habit_id=self.sprachen.id, dienst="handy", kennung="com.duolingo"),
            HabitQuelle(habit_id=self.sport.id, dienst="handy", kennung="de.saganta.fitness"),
        ])
        for i in (1, 2, 3):
            von, bis = _abend(i)
            self.db.add(ZeitIst(date=von.date(), start=von, end=bis, art="lernen", quelle="handy",
                                extern_id=f"com.duolingo@{i}", taetigkeit="com.duolingo", bestaetigt="automatisch"))
            self.db.add(ZeitIst(date=von.date(), start=von, end=bis, art="handy", quelle="handy",
                                extern_id=f"de.saganta.fitness@{i}", taetigkeit="de.saganta.fitness",
                                bestaetigt="automatisch"))
            # Lesen ohne Quelle, aber abgehakt am Nachmittag
            nm = von.replace(hour=15)
            self.db.add(HabitSession(habit_id=self.lesen.id, start=nm, end=nm + timedelta(minutes=30),
                                     status="completed", week_iso="2026-W49"))
        # offene Messung zaehlt nicht
        von, bis = _abend(4, 8)
        self.db.add(ZeitIst(date=von.date(), start=von, end=bis, art="lernen", quelle="handy",
                            extern_id="com.duolingo@x", taetigkeit="com.duolingo", bestaetigt="offen"))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def test_messung_und_haken_ergeben_gelernte_zeit(self):
        gelernt = wl.gelernte(self.db, [self.sprachen, self.sport, self.lesen], HEUTE)
        self.assertEqual(gelernt.get(self.sprachen.id), "abends")
        self.assertEqual(gelernt.get(self.lesen.id), "nachmittags")

    def test_owner_wert_gewinnt(self):
        gelernt = wl.gelernte(self.db, [self.sprachen, self.sport, self.lesen], HEUTE)
        self.assertNotIn(self.sport.id, gelernt)
        wl.anheften(self.db, [self.sport], HEUTE)
        self.assertIsNone(self.sport.wunschzeit_gelernt)
        fenster = scheduler._wunschfenster(self.sport, HEUTE)
        self.assertEqual(fenster[0].hour, 5)  # morgens, nicht abends

    def test_planer_nutzt_gelernte_als_rueckfall(self):
        self.assertIsNone(scheduler._wunschfenster(self.sprachen, HEUTE))
        wl.anheften(self.db, [self.sprachen], HEUTE)
        fenster = scheduler._wunschfenster(self.sprachen, HEUTE)
        self.assertEqual((fenster[0].hour, fenster[1].hour), (18, 23))

    def test_antwort_traegt_gelernte_zeit(self):
        from backend.routers.mobile import _habit_payload
        from backend.schemas import HabitResponse
        wl.anheften(self.db, [self.sprachen, self.sport], HEUTE)
        self.assertEqual(HabitResponse.model_validate(self.sprachen).wunschzeit_gelernt, "abends")
        self.assertIsNone(HabitResponse.model_validate(self.sport).wunschzeit_gelernt)
        self.assertEqual(_habit_payload(self.sprachen)["wunschzeit_gelernt"], "abends")

    def test_aelter_als_vier_wochen_zaehlt_nicht(self):
        gelernt = wl.gelernte(self.db, [self.sprachen], HEUTE + timedelta(days=40))
        self.assertEqual(gelernt, {})


if __name__ == "__main__":
    unittest.main()
