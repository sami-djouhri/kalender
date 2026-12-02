"""Pausen nach Laenge und Art, Essen, Ausklang, grosse Pause, Abwechslung (Owner 2026-11-09).

„Pausen sind nicht immer gleich lang", danach vier Auswahlrunden. Vorher
galten 15 min auf beiden Seiten von allem, 30 im Lernplan und beim Fuellen und
10 zwischen Aufgaben, und der Planer legte Sport um 06:30 vor die Arbeit.
"""

import os
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-pausen.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine, get_db
import backend.tenant  # noqa: F401
from backend import budget, cross_app, schlafplan
from backend.config import settings
from backend.models import Calendar, Event, Habit, HabitSession
from backend.scheduler import BERLIN, _slot_waehlen, _strecke_minuten, schedule_week
from backend.system_calendars import DAYTYPE_CALENDARS, TERMINE_CAL_ID, WEGE_CALENDAR_ID

MO = date(2027, 3, 8)
SA = MO + timedelta(days=5)
KEIN_ESSEN = {"mittag": None, "abend": None}


def um(tag, h, m=0):
    return datetime(tag.year, tag.month, tag.day, h, m)


class PauseNachTest(unittest.TestCase):
    def test_laenge_und_art(self):
        self.assertEqual(budget.pause_nach(15), 5)
        self.assertEqual(budget.pause_nach(45), 10)
        self.assertEqual(budget.pause_nach(120), 30)
        self.assertEqual(budget.pause_nach(600), 30, "gedeckelt")
        self.assertEqual(budget.pause_nach(60, budget.ART_SPORT), 30, "15 + 15 nach Sport")
        self.assertEqual(budget.pause_nach(540, budget.ART_FEIERABEND), 30)
        self.assertEqual(budget.pause_nach(20, budget.ART_WEG), 5)

    def test_art_von_termin(self):
        self.assertEqual(budget.art_von_termin(WEGE_CALENDAR_ID, "heim"), budget.ART_FEIERABEND)
        self.assertEqual(budget.art_von_termin(WEGE_CALENDAR_ID, None), budget.ART_WEG)
        self.assertEqual(budget.art_von_termin(DAYTYPE_CALENDARS["arbeit"]), budget.ART_FEIERABEND)
        self.assertEqual(budget.art_von_termin(TERMINE_CAL_ID, None, "sport"), budget.ART_SPORT)
        self.assertIsNone(budget.art_von_termin(TERMINE_CAL_ID))


class Grundlage(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = next(get_db())
        for cid, name in ((TERMINE_CAL_ID, "Termine"), (WEGE_CALENDAR_ID, "Wege"),
                          (DAYTYPE_CALENDARS["arbeit"], "Arbeit")):
            self.db.add(Calendar(id=cid, name=name, is_system=True))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def habit(self, name, stunden=2.0, dauer=30, **kw):
        h = Habit(name=name, target_hours_per_week=stunden, session_duration_minutes=dauer,
                  weekday_start="17:00", weekday_end="21:00", weekend_start="10:00",
                  weekend_end="18:00", active=True, **kw)
        self.db.add(h)
        self.db.commit()
        return h

    def termin(self, titel, s, e, **kw):
        ev = Event(calendar_id=kw.pop("calendar_id", TERMINE_CAL_ID), title=titel, start=s, end=e, **kw)
        self.db.add(ev)
        self.db.commit()
        return ev

    def sitzung(self, habit, s, e):
        x = HabitSession(habit_id=habit.id, start=s, end=e, status="pending", week_iso="2027-W10")
        self.db.add(x)
        self.db.flush()
        return x

    def sitzungen(self, habit, tag):
        return [s for s in self.db.query(HabitSession).filter(HabitSession.habit_id == habit.id).all()
                if s.status == "pending" and s.start.date() == tag]


class NichtsVorDerArbeitTest(Grundlage):
    def test_sport_liegt_nach_feierabend(self):
        self.db.info["_mahlzeiten_probe"] = KEIN_ESSEN
        self.termin("Arbeit", um(MO, 7), um(MO, 16), calendar_id=DAYTYPE_CALENDARS["arbeit"])
        h = self.habit("Sport", stunden=3.0, dauer=20, category="sport")
        schedule_week(self.db, MO)
        am_montag = self.sitzungen(h, MO)
        self.assertTrue(am_montag)
        for s in am_montag:
            self.assertGreaterEqual(s.start.replace(tzinfo=None), um(MO, 16, 30))

    def test_freie_zeit_hat_keinen_morgen(self):
        self.db.info["_mahlzeiten_probe"] = KEIN_ESSEN
        self.termin("Arbeit", um(MO, 7), um(MO, 16), calendar_id=DAYTYPE_CALENDARS["arbeit"])
        self.assertTrue(all(s >= um(MO, 16) for s, _ in budget.freie_intervalle(self.db, MO)))


class EssenTest(Grundlage):
    def test_mittag_gleitet_hinter_den_termin_mit_kochzeit(self):
        self.db.info["_mahlzeiten_probe"] = {"mittag": {"kochzeit": 25}, "abend": {}}
        self.termin("Besuch", um(SA, 12), um(SA, 13))
        essen = budget._belegt(self.db, SA)
        # 13:00 + 15 min Pause nach 1 h, dann 25 min Kochen + 20 min Essen.
        self.assertIn((um(SA, 13, 15), um(SA, 14)), essen)
        self.assertIn((um(SA, 18, 30), um(SA, 19, 20)), essen, "Abend ohne Gericht: Vorgabe 50 min")

    def test_mitgenommenes_mittag_gibt_keine_pause(self):
        self.db.info["_mahlzeiten_probe"] = {"mittag": None, "abend": {"kochzeit": 45}}
        essen = budget._belegt(self.db, SA)
        self.assertEqual(essen, [(um(SA, 18, 30), um(SA, 19, 35))])

    def test_keine_sitzung_im_essen(self):
        self.db.info["_mahlzeiten_probe"] = {"mittag": {}, "abend": {}}
        h = self.habit("Lesen", stunden=10.0, dauer=60, category="lesen")
        self.habit("Ordnung", stunden=10.0, dauer=60, category="sonstige")
        schedule_week(self.db, MO)
        for s in self.db.query(HabitSession).all():
            if s.start.date() != SA or s.status != "pending":
                continue
            for e_start, e_ende in ((um(SA, 12, 30), um(SA, 13, 10)), (um(SA, 18, 30), um(SA, 19, 20))):
                self.assertFalse(s.start.replace(tzinfo=None) < e_ende and s.end.replace(tzinfo=None) > e_start,
                                 f"{s.start}-{s.end} liegt im Essen")
        self.assertTrue(self.sitzungen(h, SA))


class AusklangTest(Grundlage):
    def _abend_fast_voll(self):
        self.db.info["_mahlzeiten_probe"] = KEIN_ESSEN
        vorbereiten = datetime.fromisoformat(schlafplan.tag(self.db, SA)["vorbereiten"])
        beginn, _ = budget.tagesfenster(self.db, SA, ausklang=False)
        # Nach dem langen Termin 30 min Pause, dann bleiben 15 min vor der Bettvorbereitung.
        self.termin("Ausflug", beginn, vorbereiten - timedelta(minutes=45))
        return vorbereiten

    def test_fenster_ohne_letzte_halbe_stunde(self):
        mit = budget.tagesfenster(self.db, SA)[1]
        ohne = budget.tagesfenster(self.db, SA, ausklang=False)[1]
        self.assertEqual(ohne - mit, timedelta(minutes=budget.AUSKLANG_MINUTEN))

    def test_filmabend_darf_in_den_ausklang_lesen_nicht(self):
        vorbereiten = self._abend_fast_voll()
        film = self.habit("Filmabend", stunden=2.0, dauer=15, category="hobby")
        lesen = self.habit("Lesen", stunden=2.0, dauer=15, category="lesen")
        schedule_week(self.db, MO)
        self.assertTrue([s for s in self.sitzungen(film, SA)
                         if s.end.replace(tzinfo=None) > vorbereiten - timedelta(minutes=30)])
        self.assertEqual(self.sitzungen(lesen, SA), [])


class GrossePauseTest(Grundlage):
    def test_strecke_zaehlt_kurze_pausen_mit(self):
        a = self.habit("A", category="lesen")
        self.sitzung(a, um(SA, 10).replace(tzinfo=BERLIN), um(SA, 11).replace(tzinfo=BERLIN))
        self.sitzung(a, um(SA, 11, 15).replace(tzinfo=BERLIN), um(SA, 12, 15).replace(tzinfo=BERLIN))
        dritte = self.sitzung(a, um(SA, 12, 30).replace(tzinfo=BERLIN), um(SA, 13, 30).replace(tzinfo=BERLIN))
        self.assertEqual(_strecke_minuten(self.db, dritte), 180)

    def test_mahlzeitenluecke_beendet_die_strecke(self):
        a = self.habit("A", category="lesen")
        self.sitzung(a, um(SA, 10).replace(tzinfo=BERLIN), um(SA, 12).replace(tzinfo=BERLIN))
        zweite = self.sitzung(a, um(SA, 12, 45).replace(tzinfo=BERLIN), um(SA, 13, 45).replace(tzinfo=BERLIN))
        self.assertEqual(_strecke_minuten(self.db, zweite), 60)

    def test_nach_drei_stunden_eine_stunde_frei(self):
        self.db.info["_mahlzeiten_probe"] = KEIN_ESSEN
        for name, kat in (("A", "lesen"), ("B", "sonstige"), ("C", "hobby"), ("D", "lernen")):
            self.habit(name, stunden=10.0, dauer=60, category=kat)
        schedule_week(self.db, MO)
        liste = sorted((s for s in self.db.query(HabitSession).all()
                        if s.status == "pending" and s.start.date() == SA), key=lambda s: s.start)
        self.assertGreaterEqual(len(liste), 4)
        strecke = 0.0
        for a, b in zip(liste, liste[1:]):
            strecke += (a.end - a.start).total_seconds() / 60
            luecke = (b.start - a.end).total_seconds() / 60
            if strecke >= budget.LANGE_STRECKE_MINUTEN:
                self.assertGreaterEqual(luecke, budget.GROSSE_PAUSE_MINUTEN, f"nach {a.end}")
            if luecke > budget.PAUSE_MAX:
                strecke = 0.0


class AbwechslungTest(Grundlage):
    def test_lernen_nicht_direkt_nach_lernen_wenn_es_anders_geht(self):
        lernen = self.habit("Lagerlogistik", category="lernen")
        sport = self.habit("Sport", category="sport")
        self.sitzung(lernen, um(SA, 8).replace(tzinfo=BERLIN), um(SA, 10).replace(tzinfo=BERLIN))
        frei = [(um(SA, 10, 30).replace(tzinfo=BERLIN), um(SA, 12).replace(tzinfo=BERLIN)),
                (um(SA, 14).replace(tzinfo=BERLIN), um(SA, 16).replace(tzinfo=BERLIN))]
        self.assertEqual(_slot_waehlen(lernen, SA, frei, 60, self.db)[0].hour, 14)
        self.assertEqual(_slot_waehlen(sport, SA, frei, 60, self.db)[0].hour, 10)

    def test_ohne_andere_luecke_bleibt_die_frueheste(self):
        lernen = self.habit("Lagerlogistik", category="lernen")
        self.sitzung(lernen, um(SA, 8).replace(tzinfo=BERLIN), um(SA, 10).replace(tzinfo=BERLIN))
        frei = [(um(SA, 10, 30).replace(tzinfo=BERLIN), um(SA, 16).replace(tzinfo=BERLIN))]
        self.assertEqual(_slot_waehlen(lernen, SA, frei, 60, self.db)[0].hour, 10)


class EssenGleitetHinterDenFilmTest(Grundlage):
    """Owner 2026-11-09: knapper Abend, Filmabend 17-19 Uhr, Essen danach."""

    def test_abendessen_rueckt_hinter_den_film(self):
        self.db.info["_mahlzeiten_probe"] = {"mittag": None, "abend": {}}
        self.db.info["_fuellgrad_probe"] = 0
        # Sonntag ab 06:00 belegt: Bett Samstag 21:00, Vorbereiten 20:30.
        for i in (0, 1, 2, 3, 4, 6):  # nur der Samstag ist frei
            tag = MO + timedelta(days=i)
            self.termin("Belegt", um(tag, 6), um(tag, 23, 59))
        film = self.habit("Filmabend", stunden=2.0, dauer=120, category="hobby",
                          max_session_minutes=120, can_be_split=False)
        schedule_week(self.db, MO)
        am_samstag = self.sitzungen(film, SA)
        self.assertEqual(len(am_samstag), 1)
        self.assertEqual(am_samstag[0].start.replace(tzinfo=None), um(SA, 17))
        budget.cache_leeren(self.db)
        abend = [m for m in budget._belegt(self.db, SA) if isinstance(m, budget.Mahlzeit)]
        self.assertEqual(abend, [(um(SA, 19, 30), um(SA, 20, 20))])


class TagesdeckeZeigtPlanerEssenTest(Grundlage):
    def test_decke_nimmt_kochzeit_und_gleiten(self):
        from backend import tagesdecke

        self.db.info["_mahlzeiten_probe"] = {"mittag": {"kochzeit": 25}, "abend": {}}
        self.termin("Besuch", um(SA, 12), um(SA, 13))
        decke = tagesdecke.baue_decke(self.db, SA)["bloecke"]
        mittag = [b for b in decke if b["titel"] == "Mittagessen"]
        self.assertEqual(len(mittag), 1)
        self.assertEqual((mittag[0]["start"], mittag[0]["ende"]), (um(SA, 13, 15), um(SA, 14)))


class MahlzeitenAbrufTest(unittest.TestCase):
    def setUp(self):
        self._vorher = settings.CROSS_APP_ENABLED
        settings.CROSS_APP_ENABLED = True
        cross_app._mealprep_gesperrt_bis = 0.0

    def tearDown(self):
        settings.CROSS_APP_ENABLED = self._vorher
        cross_app._mealprep_gesperrt_bis = 0.0

    def test_kochzeit_und_mitgenommenes_mittag(self):
        antwort = {"slots": [
            {"slot_type": "breakfast", "status": "planned", "recipe": {"cook_time_min": 5}},
            {"slot_type": "packed_lunch", "status": "planned", "recipe": None},
            {"slot_type": "dinner", "status": "planned", "recipe": {"cook_time_min": 35}},
        ]}
        with mock.patch.object(cross_app, "_get_json", return_value=antwort):
            self.assertEqual(cross_app.get_mahlzeiten(SA),
                             {"mittag": None, "abend": {"kochzeit": 35}})

    def test_ohne_gericht_leer_also_vorgabe(self):
        antwort = {"slots": [{"slot_type": "lunch", "status": "planned", "recipe": None}]}
        with mock.patch.object(cross_app, "_get_json", return_value=antwort):
            self.assertEqual(cross_app.get_mahlzeiten(SA), {"mittag": {}, "abend": {}})

    def test_nach_fehler_fuenf_minuten_ruhe(self):
        with mock.patch.object(cross_app, "_get_json", return_value=None) as abruf:
            self.assertIsNone(cross_app.get_mahlzeiten(SA))
            self.assertIsNone(cross_app.get_mahlzeiten(SA))
        self.assertEqual(abruf.call_count, 1, "zweiter Aufruf faellt in die Sperre")


if __name__ == "__main__":
    unittest.main()
