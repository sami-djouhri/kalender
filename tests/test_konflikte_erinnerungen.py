"""Konflikte inkl. Serien und die Uebergabe der Erinnerungen an die App.

Owner 2026-11-08.
(eine Wochenserie lag auf einem neuen Lernblock, keine Pruefung sah es) und
ZIELBILD 75: „ntfy nur bei Ausfaellen, Alltags-Erinnerungen als Push der App".
"""

import os
import unittest
from datetime import date, datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-konflikte.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine, get_db
import backend.tenant  # noqa: F401
from backend import config, erinnerungen, konflikte
from backend.models import Calendar, Event, Habit, HabitSession
from backend.routers.mobile import bootstrap_daten
from backend.scheduler import BERLIN
from backend.session_notifications import process_event_reminders
from backend.system_calendars import DAYTYPE_CALENDARS, TERMINE_CAL_ID, WEGE_CALENDAR_ID

DI = date(2027, 3, 9)


def um(tag: date, h: int, m: int = 0) -> datetime:
    return datetime(tag.year, tag.month, tag.day, h, m)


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

    def termin(self, titel, start, ende, **kw):
        e = Event(calendar_id=kw.pop("calendar_id", TERMINE_CAL_ID), title=titel,
                  start=start, end=ende, **kw)
        self.db.add(e)
        self.db.commit()
        return e


class KonflikteTest(Grundlage):
    def test_serie_auf_einzeltermin_wird_gefunden(self):
        self.termin("TryHackMe", um(DI - timedelta(weeks=8), 17), um(DI - timedelta(weeks=8), 18, 30),
                    recurrence_rule="FREQ=WEEKLY;BYDAY=TU", activity_type="lernen")
        self.termin("Lernen", um(DI, 17), um(DI, 19), activity_type="lernen")
        paare = konflikte.bereich(self.db, DI, DI)
        self.assertEqual(len(paare), 1)
        titel = {paare[0]["a"]["titel"], paare[0]["b"]["titel"]}
        self.assertEqual(titel, {"TryHackMe", "Lernen"})

    def test_ausgesetztes_vorkommen_ist_kein_konflikt(self):
        self.termin("TryHackMe", um(DI - timedelta(weeks=8), 17), um(DI - timedelta(weeks=8), 18, 30),
                    recurrence_rule="FREQ=WEEKLY;BYDAY=TU", recurrence_exdates=DI.isoformat())
        self.termin("Lernen", um(DI, 17), um(DI, 19))
        self.assertEqual(konflikte.bereich(self.db, DI, DI), [])

    def test_beruehren_tagestyp_und_eigener_weg_sind_keine_konflikte(self):
        self.termin("Arbeit", um(DI, 7), um(DI, 15, 45), calendar_id=DAYTYPE_CALENDARS["arbeit"])
        ziel = self.termin("Zahnarzt", um(DI, 9), um(DI, 10), location="Praxis")
        self.termin("Weg zu Zahnarzt", um(DI, 8, 40), um(DI, 9, 0),
                    calendar_id=WEGE_CALENDAR_ID, travel_for_event_id=ziel.id)
        self.termin("Lernen", um(DI, 10), um(DI, 12))
        self.assertEqual(konflikte.bereich(self.db, DI, DI), [])

    def test_sitzung_zaehlt_abgesagte_nicht(self):
        h = Habit(name="Sport", target_hours_per_week=1, session_duration_minutes=30,
                  weekday_start="17:00", weekday_end="21:00",
                  weekend_start="10:00", weekend_end="18:00", active=True)
        self.db.add(h)
        self.db.commit()
        self.db.add(HabitSession(habit_id=h.id, start=um(DI, 17, 30).replace(tzinfo=BERLIN),
                                 end=um(DI, 18).replace(tzinfo=BERLIN), status="pending", week_iso="2027-W10"))
        self.db.add(HabitSession(habit_id=h.id, start=um(DI, 18).replace(tzinfo=BERLIN),
                                 end=um(DI, 18, 30).replace(tzinfo=BERLIN), status="dismissed", week_iso="2027-W10"))
        self.db.commit()
        self.termin("Lernen", um(DI, 17), um(DI, 19))
        paare = konflikte.bereich(self.db, DI, DI)
        self.assertEqual(len(paare), 1)
        self.assertIn("sitzung", {paare[0]["a"]["art"], paare[0]["b"]["art"]})

    def test_bootstrap_traegt_konflikte_und_erinnerung(self):
        self.termin("TryHackMe", um(DI - timedelta(weeks=1), 17), um(DI - timedelta(weeks=1), 18, 30),
                    recurrence_rule="FREQ=WEEKLY;BYDAY=TU", reminder_minutes=15)
        self.termin("Lernen", um(DI, 17), um(DI, 19))
        antwort = bootstrap_daten(start=DI, end=DI, db=self.db)
        self.assertEqual(len(antwort["konflikte"]), 1)
        serie = [e for e in antwort["events"] if e["title"] == "TryHackMe"][0]
        self.assertEqual(serie["reminder_minutes"], 15)


class ErinnerungsUebergabeTest(Grundlage):
    def setUp(self):
        super().setUp()
        self._alt = (config.settings.NTFY_URL, config.settings.NTFY_TOPIC)
        config.settings.NTFY_URL = "http://ntfy.example"
        config.settings.NTFY_TOPIC = "test"

    def tearDown(self):
        config.settings.NTFY_URL, config.settings.NTFY_TOPIC = self._alt
        super().tearDown()

    def _faelliger_termin(self, jetzt):
        self.termin("Zahnarzt", (jetzt + timedelta(minutes=10)).replace(tzinfo=None),
                    (jetzt + timedelta(minutes=40)).replace(tzinfo=None), reminder_minutes=15)

    def test_ohne_quittung_erinnert_ntfy(self):
        jetzt = datetime.now(BERLIN).replace(second=0, microsecond=0)
        self._faelliger_termin(jetzt)
        gesendet = []
        process_event_reminders(self.db, sender=lambda p: gesendet.append(p) or True, now=jetzt)
        self.assertEqual(len(gesendet), 1)

    def test_mit_quittung_schweigt_ntfy(self):
        jetzt = datetime.now(BERLIN).replace(second=0, microsecond=0)
        self._faelliger_termin(jetzt)
        erinnerungen.quittieren(self.db, config.settings.DEFAULT_OWNER_SUB, jetzt + timedelta(hours=24))
        gesendet = []
        process_event_reminders(self.db, sender=lambda p: gesendet.append(p) or True, now=jetzt)
        self.assertEqual(gesendet, [])

    def test_abgelaufene_quittung_laesst_ntfy_wieder_zu(self):
        jetzt = datetime.now(BERLIN).replace(second=0, microsecond=0)
        self._faelliger_termin(jetzt)
        erinnerungen.quittieren(self.db, config.settings.DEFAULT_OWNER_SUB, jetzt - timedelta(minutes=30),
                                jetzt=jetzt - timedelta(hours=1))
        gesendet = []
        process_event_reminders(self.db, sender=lambda p: gesendet.append(p) or True, now=jetzt)
        self.assertEqual(len(gesendet), 1, "Handy aus: ntfy muss wieder einspringen")

    def test_quittung_ist_gedeckelt(self):
        jetzt = datetime(2027, 3, 9, 12, 0, tzinfo=BERLIN)
        bis = erinnerungen.quittieren(self.db, config.settings.DEFAULT_OWNER_SUB,
                                      jetzt + timedelta(days=30), jetzt=jetzt)
        self.assertEqual(bis, jetzt + timedelta(hours=erinnerungen.HOECHSTENS_STUNDEN))


class Jahrestage(Grundlage):
    """Owner 2026-11-13: Geburtstage erinnert die Kalender-App, ntfy schweigt solange."""

    def setUp(self):
        super().setUp()
        from backend.models import Contact
        self.heute = datetime(2027, 3, 9, 9, 0, tzinfo=BERLIN)
        self.db.add(Contact(id="c1", name="Anna", birthday=date(1990, 3, 9),
                            owner_sub=config.settings.DEFAULT_OWNER_SUB))
        self.db.commit()
        self._alt = (config.settings.NTFY_URL, config.settings.NTFY_TOPIC)
        config.settings.NTFY_URL, config.settings.NTFY_TOPIC = "http://ntfy.invalid", "test"

    def tearDown(self):
        config.settings.NTFY_URL, config.settings.NTFY_TOPIC = self._alt
        super().tearDown()

    def _lauf(self, jetzt=None):
        from backend.session_notifications import process_birthday_reminders
        gesendet = []
        process_birthday_reminders(self.db, sender=lambda p: gesendet.append(p) or True, now=jetzt or self.heute)
        return gesendet

    def test_ohne_zusage_erinnert_ntfy(self):
        self.assertEqual([p["message"] for p in self._lauf()], ["Heute: Anna wird 37."])

    def test_mit_zusage_schweigt_ntfy_auch_spaeter_am_tag(self):
        erinnerungen.quittieren(self.db, config.settings.DEFAULT_OWNER_SUB, self.heute + timedelta(hours=1),
                                jetzt=self.heute, schluessel=erinnerungen.SCHLUESSEL_JAHRESTAGE)
        self.assertEqual(self._lauf(), [])
        # Zusage abgelaufen, gleicher Tag: kein Nachschlag.
        self.assertEqual(self._lauf(self.heute + timedelta(hours=5)), [])

    def test_terminzusage_allein_reicht_nicht(self):
        erinnerungen.quittieren(self.db, config.settings.DEFAULT_OWNER_SUB, self.heute + timedelta(hours=24),
                                jetzt=self.heute)
        self.assertEqual(len(self._lauf()), 1, "aeltere App ohne jahrestage_bis: ntfy bleibt zustaendig")


if __name__ == "__main__":
    unittest.main()
