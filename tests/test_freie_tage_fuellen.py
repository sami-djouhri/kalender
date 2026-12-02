"""Freie Tage fuellen, Fuell-Lernen der Fokusphase, Regler, Wege beim Tagestypwechsel (2026-11-09).

Anlass (Owner 09.11.): zwei Urlaubstage eingetragen, „aber der Kalender fuellt die
Zeit nicht aus". Gemessen: an beiden lagen nur 21 min Sport und ein Filmabend, und
die Wege des geloeschten Arbeitstags standen als Waisen weiter im Kalender.
"""

import os
import unittest
from datetime import date, datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-fuellen.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine, get_db
import backend.tenant  # noqa: F401
from backend import budget, fokus
from backend.models import Calendar, Event, Habit, HabitSession
from backend.routers.daytype import _make_daytype_event, _tagestyp_setzen
from backend.routers.planung import BudgetIn, zeitbudget_vorschau
from backend.scheduler import FUELL_LERNBLOCK_MINUTEN, schedule_week
from backend.system_calendars import (DAYTYPE_CALENDARS, FEIERTAG_CALENDAR_ID, TERMINE_CAL_ID,
                                      WEGE_CALENDAR_ID)

MO = date(2027, 3, 8)
DI, MI = MO + timedelta(days=1), MO + timedelta(days=2)


def um(tag, h, m=0):
    return datetime(tag.year, tag.month, tag.day, h, m)


class Grundlage(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = next(get_db())
        ids = {TERMINE_CAL_ID: "Termine", WEGE_CALENDAR_ID: "Wege", FEIERTAG_CALENDAR_ID: "Feiertage"}
        ids.update({cid: typ for typ, cid in DAYTYPE_CALENDARS.items()})
        for cid, name in ids.items():
            self.db.add(Calendar(id=cid, name=name, is_system=True))
        self.db.commit()

    def tearDown(self):
        self.db.info.pop("_fuellgrad_probe", None)
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def habit(self, name, stunden=2.0, dauer=30, **kw):
        h = Habit(name=name, target_hours_per_week=stunden, session_duration_minutes=dauer,
                  weekday_start="17:00", weekday_end="21:00", weekend_start="10:00",
                  weekend_end="18:00", active=True, **kw)
        self.db.add(h)
        self.db.commit()
        return h

    def urlaub(self, tag):
        ev = _make_daytype_event("urlaub", tag)
        self.db.add(Event(calendar_id=DAYTYPE_CALENDARS["urlaub"], title="Urlaub",
                          start=ev["start"], end=ev["end"], all_day=True))
        self.db.commit()

    def sitzungen(self, habit, tag=None):
        out = [s for s in self.db.query(HabitSession).filter(HabitSession.habit_id == habit.id).all()
               if s.status in ("pending", "accepted")]
        return [s for s in out if tag is None or s.start.date() == tag]

    def minuten(self, sitzungen):
        return sum((s.end - s.start).total_seconds() / 60 for s in sitzungen)


class FreieTageFuellenTest(Grundlage):
    def test_urlaubstag_wird_gefuellt_hoechstens_eine_sitzung_je_gewohnheit(self):
        sport = self.habit("Sport (zuhause)", stunden=1.0, dauer=30)
        lesen = self.habit("Lesen", stunden=1.0, dauer=30, category="lesen")
        film = self.habit("Filmabend", stunden=2.0, dauer=120, category="hobby")
        self.urlaub(DI)
        schedule_week(self.db, MO)
        for h in (sport, lesen, film):
            self.assertEqual(len(self.sitzungen(h, DI)), 1, h.name)
        for h in (sport, lesen, film):
            self.assertTrue(self.sitzungen(h, DI), h.name)

    def test_keine_zweite_sitzung_wo_die_woche_schon_eine_gelegt_hat(self):
        sport = self.habit("Sport (zuhause)", stunden=3.5, dauer=30)
        self.urlaub(DI)
        schedule_week(self.db, MO)
        self.assertEqual(len(self.sitzungen(sport, DI)), 1)

    def test_zusatz_ueber_die_woche_hoechstens_der_wunsch(self):
        film = self.habit("Filmabend", stunden=2.0, dauer=120, category="hobby")
        for tag in (MO, DI, MI, MO + timedelta(days=3), MO + timedelta(days=4)):
            self.urlaub(tag)
        schedule_week(self.db, MO)
        # Wunsch 2 h + hoechstens 2 h Zusatz: nicht sieben Filmabende in einer Woche.
        self.assertLessEqual(self.minuten(self.sitzungen(film)), 240 + 1)

    def test_fuellgrad_null_fuellt_nicht(self):
        sport = self.habit("Sport (zuhause)", stunden=0.5, dauer=30)
        self.urlaub(DI)
        self.db.info["_fuellgrad_probe"] = 0
        schedule_week(self.db, MO)
        self.assertLessEqual(self.minuten(self.sitzungen(sport)), 30 + 1)

    def test_arbeitstag_wird_nicht_gefuellt(self):
        sport = self.habit("Sport (zuhause)", stunden=0.0, dauer=30)
        self.db.add(Event(calendar_id=DAYTYPE_CALENDARS["arbeit"], title="Arbeit",
                          start=um(MO, 7), end=um(MO, 15, 45)))
        self.db.commit()
        schedule_week(self.db, MO)
        self.assertEqual(self.sitzungen(sport, MO), [])

    def test_fokusphase_lernt_an_freien_tagen_in_bloecken_mit_pause(self):
        ihk = self.habit("Lagerlogistik", stunden=5.0, dauer=30, category="lernen")
        self.urlaub(DI)
        self.db.add(Event(calendar_id=DAYTYPE_CALENDARS["arbeit"], title="Arbeit",
                          start=um(MI, 7), end=um(MI, 15, 45)))
        self.db.commit()
        fokus.anlegen(self.db, "IHK", MO, MO + timedelta(days=6), [ihk.id], [],
                      fuell_gewohnheit=ihk.id)
        bloecke = sorted(self.sitzungen(ihk, DI), key=lambda s: s.start)
        self.assertTrue(bloecke, "Urlaubstag in der Fokusphase lernt")
        for s in bloecke:
            self.assertLessEqual((s.end - s.start).total_seconds() / 60, FUELL_LERNBLOCK_MINUTEN)
        for a, b in zip(bloecke, bloecke[1:]):
            self.assertGreaterEqual((b.start - a.end).total_seconds() / 60, budget.pause_nach(FUELL_LERNBLOCK_MINUTEN))
        self.assertLessEqual(self.minuten(bloecke), 240 + 1)
        self.assertEqual(self.sitzungen(ihk, MI), [], "am Arbeitstag ruht sie weiter")

    def test_ohne_fuell_gewohnheit_ruht_sie_auch_im_urlaub(self):
        ihk = self.habit("Lagerlogistik", stunden=5.0, dauer=30, category="lernen")
        self.urlaub(DI)
        fokus.anlegen(self.db, "IHK", MO, MO + timedelta(days=6), [ihk.id], [])
        in_phase = [s for s in self.sitzungen(ihk) if s.start.date() <= MO + timedelta(days=6)]
        self.assertEqual(in_phase, [])


class ReglerTest(Grundlage):
    def test_vorschau_mit_fuellgrad_und_laenge_rollt_zurueck(self):
        sport = self.habit("Sport (zuhause)", stunden=1.0, dauer=30)
        self.urlaub(DI)
        antwort = zeitbudget_vorschau(BudgetIn(woche=MO, fuellgrad=0, laengen={sport.id: 45}), db=self.db)
        zeile = next(z for z in antwort["gewohnheiten"] if z["habit_id"] == sport.id)
        self.assertEqual(zeile["sitzung_eingestellt"], 45)
        self.assertEqual(antwort["fuellgrad"], 0)
        self.assertIn(DI.isoformat(), antwort["freie_tage"])
        self.db.refresh(sport)
        self.assertEqual(sport.session_duration_minutes, 30, "Probe schreibt nichts fest")
        self.assertEqual(budget.fuellgrad(self.db), budget.FUELLGRAD_VORGABE)

    def test_ruhende_gewohnheit_bleibt_in_der_liste(self):
        ihk = self.habit("Lagerlogistik", stunden=5.0, category="lernen")
        fokus.anlegen(self.db, "IHK", MO, MO + timedelta(days=6), [ihk.id], [])
        antwort = zeitbudget_vorschau(BudgetIn(woche=MO), db=self.db)
        zeile = next(z for z in antwort["gewohnheiten"] if z["habit_id"] == ihk.id)
        self.assertTrue(zeile["ruht"])
        self.assertFalse(zeile["fuellt"])


class WegeBeimTagestypwechselTest(Grundlage):
    def test_urlaub_loescht_die_wege_des_arbeitstags(self):
        _tagestyp_setzen(self.db, DI, "arbeit")
        arbeit = self.db.query(Event).filter(Event.calendar_id == DAYTYPE_CALENDARS["arbeit"]).one()
        for titel, s, e, art in (("Weg zu Arbeit", um(DI, 6, 42), um(DI, 6, 55), None),
                                 ("Weg nach Hause", um(DI, 15, 53), um(DI, 16, 7), "heim")):
            self.db.add(Event(calendar_id=WEGE_CALENDAR_ID, title=titel, start=s, end=e,
                              travel_for_event_id=arbeit.id, travel_kind=art))
        fremd = Event(calendar_id=WEGE_CALENDAR_ID, title="Weg zu Arzt", start=um(DI, 9), end=um(DI, 9, 20),
                      travel_for_event_id="anderer-termin")
        self.db.add(fremd)
        self.db.commit()
        _tagestyp_setzen(self.db, DI, "urlaub")
        wege = [w.title for w in self.db.query(Event).filter(Event.calendar_id == WEGE_CALENDAR_ID).all()]
        self.assertEqual(wege, ["Weg zu Arzt"], "nur die Wege des Arbeitstags fallen weg")


if __name__ == "__main__":
    unittest.main()


class KuerzereLernbloeckeTest(Grundlage):
    """Gemessen 09.11. an echten Daten: Mittagessen und Termine teilen den Tag, die
    Luecke vor dem Mittag passte keinen 2-h-Block samt Pause, und der zweite
    Lernblock fiel ganz weg. Jetzt kommt ein kuerzerer (FUELL_LERNBLOCK_STUFEN)."""

    def test_volle_vier_stunden_trotz_geteiltem_tag(self):
        ihk = self.habit("Lagerlogistik", stunden=5.0, dauer=30, category="lernen")
        self.urlaub(DI)
        self.db.add(Event(calendar_id=TERMINE_CAL_ID, title="Besuch", start=um(DI, 10), end=um(DI, 11)))
        self.db.add(Event(calendar_id=TERMINE_CAL_ID, title="Kurs", start=um(DI, 14), end=um(DI, 18)))
        self.db.commit()
        fokus.anlegen(self.db, "IHK", MO, MO + timedelta(days=6), [ihk.id], [],
                      fuell_gewohnheit=ihk.id)
        bloecke = self.sitzungen(ihk, DI)
        self.assertAlmostEqual(self.minuten(bloecke), 240, delta=1)
        self.assertTrue(any((s.end - s.start).total_seconds() < 120 * 60 for s in bloecke))
