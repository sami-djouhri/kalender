"""Anstrengung, ruhige Zeit und freie Zeit aus der Handymessung (2026-12-05).

Owner-Wahl: drei Stufen an der Gewohnheit, vorbelegt aus der Kategorie; 90 min
vor der Bettvorbereitung nur Leichtes; Stunden, in denen sonst Video, Social
oder Spiele am Handy liegen, nimmt der Planer fuer offene Gewohnheiten.
"""

import os
import unittest
from datetime import date, datetime, time, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-anstrengung.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

import backend.tenant  # noqa: F401
from backend import anstrengung, budget, freie_zeit, schlafplan
from backend.assistant import _owner_session
from backend.database import Base, engine
from backend.main import app, create_jwt_token
from backend.models import Calendar, Habit, HabitSession, ZeitIst
from backend.scheduler import schedule_week
from backend.system_calendars import (DAYTYPE_CALENDARS, FEIERTAG_CALENDAR_ID, TERMINE_CAL_ID,
                                      WEGE_CALENDAR_ID)

MO = date(2030, 3, 4)  # Montag in der Zukunft: der Planer plant nicht rueckwaerts


class StufenTest(unittest.TestCase):
    def test_vorbelegt_aus_der_kategorie_owner_gewinnt(self):
        self.assertEqual(anstrengung.wirksam(Habit(category="sport")), "anstrengend")
        self.assertEqual(anstrengung.wirksam(Habit(category="hobby")), "leicht")
        self.assertEqual(anstrengung.wirksam(Habit(category="lesen")), "leicht")
        self.assertEqual(anstrengung.wirksam(Habit(category="lernen")), "mittel")
        self.assertEqual(anstrengung.wirksam(Habit(category="sonstige")), "mittel")
        self.assertEqual(anstrengung.wirksam(Habit(category="hobby", anstrengung="anstrengend")), "anstrengend")
        self.assertTrue(anstrengung.darf_in_ruhige_zeit(Habit(category="lernen", anstrengung="leicht")))
        self.assertFalse(anstrengung.darf_in_ruhige_zeit(Habit(category="sport")))


class FreieStundenTest(unittest.TestCase):
    def spanne(self, tag, h, m_von, m_bis):
        return datetime.combine(tag, time(h, m_von)), datetime.combine(tag, time(h, m_bis))

    def test_drei_tage_mit_zwanzig_minuten_machen_eine_stunde_frei(self):
        mo = date(2026, 11, 2)
        spannen = [self.spanne(mo + timedelta(days=i), 18, 5, 30) for i in range(3)]
        # Nur zwei Tage um 12 Uhr und an einem Tag zu kurz: nicht frei.
        spannen += [self.spanne(mo + timedelta(days=i), 12, 0, 40) for i in range(2)]
        spannen += [self.spanne(mo + timedelta(days=3), 12, 0, 10)]
        # Wochenende zaehlt getrennt.
        sa = mo + timedelta(days=5)
        spannen += [self.spanne(sa + timedelta(days=7 * i), 15, 0, 45) for i in range(3)]
        aus = freie_zeit.stunden_aus(spannen)
        self.assertEqual(aus[False], {18})
        self.assertEqual(aus[True], {15})

    def test_spanne_ueber_die_volle_stunde_wird_geteilt(self):
        mo = date(2026, 11, 2)
        spannen = [(datetime.combine(mo + timedelta(days=i), time(20, 50)),
                    datetime.combine(mo + timedelta(days=i), time(21, 25))) for i in range(3)]
        # 10 min in der 20-Uhr-Stunde, 25 in der 21-Uhr-Stunde.
        self.assertEqual(freie_zeit.stunden_aus(spannen)[False], {21})


class PlanerTest(unittest.TestCase):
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

    def sitzungen(self, habit):
        self.db.expire_all()
        return sorted(self.db.query(HabitSession).filter(HabitSession.habit_id == habit.id,
                                                         HabitSession.status == "pending").all(),
                      key=lambda s: s.start)

    def handy_video(self, stunde, tage=14):
        """Video am Handy an den letzten Tagen (Werktag und Wochenende), je 40 min ab `stunde`."""
        heute = date.today()
        for i in range(1, tage + 1):
            tag = heute - timedelta(days=i)
            self.db.add(ZeitIst(date=tag, start=datetime.combine(tag, time(stunde, 0)),
                                end=datetime.combine(tag, time(stunde, 40)), art="handy",
                                quelle="handy", extern_id=f"v{tag}", taetigkeit="kategorie:video"))
        self.db.commit()

    def grenze(self, tag):
        return datetime.combine(tag, time.fromisoformat(schlafplan.abendgrenze(self.db, tag)))

    def test_ruhige_zeit_nur_fuer_leichtes_und_nichts_nach_der_vorbereitung(self):
        self.assertEqual(budget.RUHIGE_ZEIT_MINUTEN, 90)
        sport = self.habit("Sport", stunden=5.0, dauer=60, category="sport")
        mathe = self.habit("Mathe", stunden=8.0, dauer=60, category="lernen")
        film = self.habit("Film", stunden=10.0, dauer=90, category="hobby")
        schedule_week(self.db, MO)
        geprueft = 0
        for h in (sport, mathe, film):
            for s in self.sitzungen(h):
                grenze = self.grenze(s.start.date())
                ende = s.end.replace(tzinfo=None)
                self.assertLessEqual(ende, grenze, f"{h.name} endet nach der Bettvorbereitung")
                if h is not film:
                    self.assertLessEqual(ende, grenze - timedelta(minutes=90),
                                         f"{h.name} liegt in der ruhigen Zeit")
                geprueft += 1
        self.assertGreater(geprueft, 5)

    def test_freie_zeit_zieht_mittleres_dorthin_anstrengendes_nicht(self):
        # 16 Uhr: frei an jedem Tag, vor dem Abendessen (das liegt gegen 18:20).
        self.handy_video(16)
        sprache = self.habit("Sprachen", stunden=0.5, dauer=30, category="lernen")
        sport = self.habit("Sport", stunden=0.5, dauer=30, category="sport")
        schedule_week(self.db, MO)
        s_sprache = self.sitzungen(sprache)
        s_sport = self.sitzungen(sport)
        self.assertTrue(s_sprache and s_sport)
        self.assertEqual(s_sprache[0].start.hour, 16)
        self.assertLess(s_sport[0].start.hour, anstrengung.ANSTRENGEND_BIS[0])

    def test_ohne_messung_bleibt_mittleres_frueh(self):
        sprache = self.habit("Sprachen", stunden=0.5, dauer=30, category="lernen")
        schedule_week(self.db, MO)
        self.assertLess(self.sitzungen(sprache)[0].start.hour, 14)

    def test_leichtes_bevorzugt_den_nachmittag(self):
        lesen = self.habit("Lesen", stunden=0.5, dauer=30, category="lesen")
        schedule_week(self.db, MO)
        self.assertGreaterEqual(self.sitzungen(lesen)[0].start.hour, anstrengung.LEICHT_AB[0])

    def test_owner_wert_schlaegt_die_kategorie(self):
        lesen = self.habit("Lesen", stunden=0.5, dauer=30, category="lesen", anstrengung="anstrengend")
        schedule_week(self.db, MO)
        self.assertLess(self.sitzungen(lesen)[0].start.hour, 14)


class ApiTest(unittest.TestCase):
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

    def test_leer_heisst_aus_der_kategorie(self):
        r = self.client.post("/api/habits", headers=self.kopf,
                             json={"name": "Film", "category": "hobby", "anstrengung": ""})
        self.assertEqual(r.status_code, 201, r.text)
        h = r.json()
        self.assertIsNone(h["anstrengung"])
        self.assertEqual(h["anstrengung_wirksam"], "leicht")

        r = self.client.put(f"/api/habits/{h['id']}", headers=self.kopf, json={"anstrengung": "mittel"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["anstrengung"], r.json()["anstrengung_wirksam"]), ("mittel", "mittel"))

        # Fehlt das Feld, bleibt es; leerer Text setzt zurueck.
        r = self.client.put(f"/api/habits/{h['id']}", headers=self.kopf, json={"name": "Filmabend"})
        self.assertEqual(r.json()["anstrengung"], "mittel")
        r = self.client.put(f"/api/habits/{h['id']}", headers=self.kopf, json={"anstrengung": ""})
        self.assertIsNone(r.json()["anstrengung"])

        boot = self.client.get("/api/mobile/bootstrap", headers=self.kopf,
                               params={"start": "2030-03-04", "end": "2030-03-10"}).json()
        eintrag = next(x for x in boot["habits"] if x["id"] == h["id"])
        self.assertEqual((eintrag["anstrengung"], eintrag["anstrengung_wirksam"]), (None, "leicht"))

    def test_unbekannte_stufe_ist_422(self):
        r = self.client.post("/api/habits", headers=self.kopf,
                             json={"name": "X", "anstrengung": "sehr"})
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main()
