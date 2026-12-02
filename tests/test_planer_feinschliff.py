"""Planer-Feinschliff vom 2026-11-21 (Owner, Auswahl T1, T3, T8 bis T11).

* glatte Uhrzeiten: Sitzungen beginnen auf dem 5-Minuten-Raster
* keine Stummel: mindestens zwei Drittel der ueblichen Laenge
* Wunschzeit je Gewohnheit
* Plan bleibt stehen: ein zweiter Lauf laesst freie Sitzungen an ihrem Platz
* zwei Tage abhaken, danach `missed`
* der Tagesdeckel zaehlt schon Eingeplantes (ohne Doppelzaehlung)
"""

import os
import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-feinschliff.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine
import backend.tenant  # noqa: F401
from backend.assistant import _owner_session
from backend.models import Calendar, Event, Habit, HabitSession, Todo
from backend import scheduler
from backend.scheduler import schedule_week
from backend.system_calendars import (DAYTYPE_CALENDARS, FEIERTAG_CALENDAR_ID, TERMINE_CAL_ID,
                                      WEGE_CALENDAR_ID)

MO = date(2027, 3, 8)
SA = MO + timedelta(days=5)
BERLIN = ZoneInfo("Europe/Berlin")


class Grundlage(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = _owner_session()
        ids = {TERMINE_CAL_ID: "Termine", WEGE_CALENDAR_ID: "Wege", FEIERTAG_CALENDAR_ID: "Feiertage"}
        ids.update({cid: typ for typ, cid in DAYTYPE_CALENDARS.items()})
        for cid, name in ids.items():
            self.db.add(Calendar(id=cid, name=name, is_system=True))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def habit(self, name, stunden, dauer, **kw):
        kw.setdefault("category", "lesen")
        h = Habit(name=name, target_hours_per_week=stunden, session_duration_minutes=dauer,
                  weekday_start="17:00", weekday_end="21:00", weekend_start="10:00",
                  weekend_end="18:00", active=True, **kw)
        self.db.add(h)
        self.db.commit()
        return h

    def termin(self, tag, von, bis, titel="Arzt"):
        e = Event(calendar_id=TERMINE_CAL_ID, title=titel,
                  start=datetime.combine(tag, von), end=datetime.combine(tag, bis))
        self.db.add(e)
        self.db.commit()
        return e

    def sitzungen(self, habit=None):
        self.db.expire_all()
        q = self.db.query(HabitSession).filter(HabitSession.status == "pending")
        if habit is not None:
            q = q.filter(HabitSession.habit_id == habit.id)
        return sorted(q.all(), key=lambda s: s.start)


class GlatteUhrzeitTest(Grundlage):
    def test_beginn_auf_dem_raster_auch_hinter_krummem_termin(self):
        self.habit("Lesen", stunden=3.0, dauer=30)
        self.habit("Sport", stunden=2.0, dauer=25, category="sport")
        for i in range(7):
            self.termin(MO + timedelta(days=i), datetime.min.time().replace(hour=9),
                        datetime.min.time().replace(hour=9, minute=53, second=17))
        schedule_week(self.db, MO)
        alle = self.sitzungen()
        self.assertTrue(alle)
        for s in alle:
            self.assertEqual((s.start.minute % 5, s.start.second, s.start.microsecond), (0, 0, 0), s.start)

    def test_freie_luecke_beginnt_auf_dem_raster(self):
        frei = scheduler._find_free_slots(
            SA, "08:00", "20:00",
            [(datetime(2027, 3, 13, 8, 0, tzinfo=BERLIN), datetime(2027, 3, 13, 9, 7, 54, tzinfo=BERLIN))],
            30, 0)
        self.assertEqual(frei[0][0], datetime(2027, 3, 13, 9, 10, tzinfo=BERLIN))


class KeineStummelTest(Grundlage):
    def test_lernen_mit_kleinem_wochenziel_legt_ganze_sitzungen(self):
        mathe = self.habit("Mathe", stunden=1.75, dauer=30, category="lernen", learning_mode=True)
        schedule_week(self.db, MO)
        laengen = [(s.end - s.start).total_seconds() / 60 for s in self.sitzungen(mathe)]
        self.assertTrue(laengen)
        self.assertGreaterEqual(min(laengen), 20, laengen)

    def test_einfache_gewohnheit_ohne_stummel(self):
        lesen = self.habit("Lesen", stunden=1.2, dauer=30)
        schedule_week(self.db, MO)
        laengen = [(s.end - s.start).total_seconds() / 60 for s in self.sitzungen(lesen)]
        self.assertTrue(laengen)
        self.assertGreaterEqual(min(laengen), 20, laengen)

    def test_mindestlaenge(self):
        self.assertEqual(scheduler._mindestlaenge(30), 20)
        self.assertEqual(scheduler._mindestlaenge(45), 30)
        self.assertEqual(scheduler._mindestlaenge(120), 80)
        self.assertEqual(scheduler._mindestlaenge(20), 15)


class WunschzeitTest(Grundlage):
    def test_morgens_und_abends(self):
        sport = self.habit("Sport", stunden=1.5, dauer=30, category="sport", wunschzeit="morgens")
        lesen = self.habit("Lesen", stunden=1.5, dauer=30, wunschzeit="abends")
        schedule_week(self.db, MO)
        self.assertTrue(self.sitzungen(sport))
        for s in self.sitzungen(sport):
            self.assertLess(s.start.hour, 11, s.start)
        self.assertTrue(self.sitzungen(lesen))
        for s in self.sitzungen(lesen):
            self.assertGreaterEqual(s.start.hour, 18, s.start)

    def test_ohne_platz_in_der_wunschzeit_trotzdem_geplant(self):
        sport = self.habit("Sport", stunden=0.5, dauer=30, category="sport", wunschzeit="morgens")
        for i in range(7):
            self.termin(MO + timedelta(days=i), datetime.min.time().replace(hour=7),
                        datetime.min.time().replace(hour=11, minute=30), titel="Belegt")
        schedule_week(self.db, MO)
        self.assertTrue(self.sitzungen(sport))


class PlanBleibtStehenTest(Grundlage):
    def test_zweiter_lauf_aendert_nichts(self):
        self.habit("Lesen", stunden=3.0, dauer=30)
        self.habit("Mathe", stunden=2.0, dauer=30, category="lernen", learning_mode=True)
        self.habit("Film", stunden=2.0, dauer=120, category="hobby")
        schedule_week(self.db, MO)
        vorher = [(s.habit_id, s.start, s.end) for s in self.sitzungen()]
        schedule_week(self.db, MO)
        nachher = [(s.habit_id, s.start, s.end) for s in self.sitzungen()]
        self.maxDiff = None
        self.assertEqual(vorher, nachher)

    def test_nur_die_kollidierende_sitzung_wandert(self):
        self.habit("Lesen", stunden=3.0, dauer=30)
        self.habit("Sport", stunden=2.0, dauer=30, category="sport")
        schedule_week(self.db, MO)
        vorher = self.sitzungen()
        opfer = vorher[len(vorher) // 2]
        o_habit, o_start, o_ende = opfer.habit_id, opfer.start, opfer.end
        rest = {(s.habit_id, s.start) for s in vorher if s.id != opfer.id}
        self.termin(o_start.date(), o_start.time(), o_ende.time(), titel="Neu")
        schedule_week(self.db, MO)
        nachher = {(s.habit_id, s.start) for s in self.sitzungen()}
        self.assertNotIn((o_habit, o_start), nachher)
        # Alles andere steht noch; ein Platz kann fuer das Opfer gebraucht werden.
        self.assertGreaterEqual(len(rest & nachher), len(rest) - 1, rest - nachher)

    def test_behaltenes_zaehlt_gegen_den_bedarf(self):
        lesen = self.habit("Lesen", stunden=2.0, dauer=30)
        schedule_week(self.db, MO)
        vorher = sum((s.end - s.start).total_seconds() for s in self.sitzungen(lesen))
        schedule_week(self.db, MO)
        schedule_week(self.db, MO)
        nachher = sum((s.end - s.start).total_seconds() for s in self.sitzungen(lesen))
        self.assertEqual(vorher, nachher)

    def test_krumme_alte_lage_wird_neu_gesucht(self):
        lesen = self.habit("Lesen", stunden=0.5, dauer=30)
        schedule_week(self.db, MO)
        s = self.sitzungen(lesen)[0]
        s.start = s.start.replace(minute=13)
        s.end = s.start + timedelta(minutes=30)
        self.db.commit()
        schedule_week(self.db, MO)
        for s in self.sitzungen(lesen):
            self.assertEqual(s.start.minute % 5, 0)


class AbhakenZweiTageTest(Grundlage):
    def _sitzung(self, habit, ende, status="pending"):
        s = HabitSession(habit_id=habit.id, start=ende - timedelta(minutes=30), end=ende,
                         status=status, week_iso=ende.strftime("%G-W%V"))
        self.db.add(s)
        self.db.commit()
        return s

    def test_nach_zwei_tagen_verpasst(self):
        h = self.habit("Lesen", stunden=1.0, dauer=30)
        jetzt = datetime(2027, 3, 10, 12, 0, tzinfo=BERLIN)
        alt = self._sitzung(h, datetime(2027, 3, 7, 18, 0))
        frisch = self._sitzung(h, datetime(2027, 3, 9, 18, 0))
        erledigt = self._sitzung(h, datetime(2027, 3, 6, 18, 0), status="completed")
        self.assertEqual(scheduler.verpasste_markieren(self.db, jetzt), 1)
        self.db.commit()
        self.db.expire_all()
        self.assertEqual(self.db.get(HabitSession, alt.id).status, "missed")
        self.assertEqual(self.db.get(HabitSession, frisch.id).status, "pending")
        self.assertEqual(self.db.get(HabitSession, erledigt.id).status, "completed")

    def test_vergangene_offene_zaehlen_nicht_als_geplant(self):
        jetzt = datetime(2027, 3, 10, 12, 0, tzinfo=BERLIN)
        vorbei = HabitSession(start=datetime(2027, 3, 9, 9), end=datetime(2027, 3, 9, 10), status="pending")
        kommt = HabitSession(start=datetime(2027, 3, 11, 9), end=datetime(2027, 3, 11, 10), status="pending")
        verpasst = HabitSession(start=datetime(2027, 3, 1, 9), end=datetime(2027, 3, 1, 10), status="missed")
        getan = HabitSession(start=datetime(2027, 3, 9, 9), end=datetime(2027, 3, 9, 10), status="completed")
        self.assertFalse(scheduler._zaehlt_als_geplant(vorbei, jetzt))
        self.assertTrue(scheduler._zaehlt_als_geplant(kommt, jetzt))
        self.assertFalse(scheduler._zaehlt_als_geplant(verpasst, jetzt))
        self.assertTrue(scheduler._zaehlt_als_geplant(getan, jetzt))


class TagesdeckelTest(Grundlage):
    def test_schon_geplant_vereinigt_quellen(self):
        b = lambda h, m: datetime(2027, 3, 13, h, m, tzinfo=BERLIN)  # noqa: E731
        self.db.add(Todo(title="Keller", scheduled_start=datetime(2027, 3, 13, 10, 0),
                         scheduled_end=datetime(2027, 3, 13, 11, 0), status="scheduled"))
        self.db.commit()
        # 09:00-10:00 und 09:30-10:30 ueberlappen, dazu 10:00-11:00 aus der Todo-Tabelle.
        minuten = scheduler._schon_geplant_minuten(self.db, SA, [(b(9, 0), b(10, 0)), (b(9, 30), b(10, 30))])
        self.assertEqual(minuten, 120)

    def test_deckel_greift_mit_schon_geplantem(self):
        b = lambda h, m: datetime(2027, 3, 13, h, m, tzinfo=BERLIN)  # noqa: E731
        from types import SimpleNamespace
        aufgabe = SimpleNamespace(id="a1", title="Neu", priority="mittel", estimated_minutes=60,
                                  energy_required=None, due_date=None, fenster=None)
        kapazitaet = {"has_checkin": True, "cap_minutes": 120, "max_task_energy": "hoch"}
        ohne = scheduler.auto_plan_todos(self.db, SA, capacity=kapazitaet, fremde=[aufgabe])
        self.assertEqual(len(ohne["suggestions"]), 1)
        mit = scheduler.auto_plan_todos(self.db, SA, capacity=kapazitaet, fremde=[aufgabe],
                                        belegt=[(b(8, 0), b(9, 30))])
        self.assertEqual(mit["schon_geplant_minuten"], 90)
        self.assertEqual(mit["suggestions"], [])
        self.assertEqual(mit["deferred"][0]["reason"], "kapazitaet")


class WunschzeitApiTest(unittest.TestCase):
    """Das Feld geht ueber die API hinein und heraus; leer heisst egal."""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        from backend.main import app, create_jwt_token
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.auth = {"Authorization": f"Bearer {create_jwt_token()}"}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def test_anlegen_aendern_leeren(self):
        r = self.client.post("/api/habits", json={"name": "Sport", "category": "sport",
                                                  "target_hours_per_week": 1, "session_duration_minutes": 30,
                                                  "wunschzeit": "morgens"}, headers=self.auth)
        self.assertEqual(r.status_code, 201, r.text)
        hid = r.json()["id"]
        self.assertEqual(r.json()["wunschzeit"], "morgens")
        r = self.client.put(f"/api/habits/{hid}", json={"wunschzeit": "abends"}, headers=self.auth)
        self.assertEqual(r.json()["wunschzeit"], "abends")
        r = self.client.put(f"/api/habits/{hid}", json={"name": "Sport zuhause"}, headers=self.auth)
        self.assertEqual(r.json()["wunschzeit"], "abends")
        r = self.client.put(f"/api/habits/{hid}", json={"wunschzeit": ""}, headers=self.auth)
        self.assertIsNone(r.json()["wunschzeit"])
        r = self.client.post("/api/habits", json={"name": "Lesen", "wunschzeit": ""}, headers=self.auth)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertIsNone(r.json()["wunschzeit"])
        r = self.client.put(f"/api/habits/{hid}", json={"wunschzeit": "nachts"}, headers=self.auth)
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
