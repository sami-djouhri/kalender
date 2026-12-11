"""Fokusphasen, Lernziele, Zeitbudget, Konflikt loesen, Lernplan (Owner 2026-11-08)."""

import json
import os
import unittest
from datetime import date, datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-planung.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine, get_db
import backend.tenant  # noqa: F401
from backend import budget, fokus, konflikt_loesen, konflikte, lernplan, lernziele
from backend.models import Calendar, Event, Habit, HabitSession
from backend.routers.planung import BudgetIn, zeitbudget_vorschau
from backend.scheduler import BERLIN, _week_start_from_date, schedule_week
from backend.system_calendars import DAYTYPE_CALENDARS, TERMINE_CAL_ID, WEGE_CALENDAR_ID

MO = date(2027, 3, 8)


def um(tag, h, m=0):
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

    def sitzungen(self, habit):
        return [s for s in self.db.query(HabitSession).filter(HabitSession.habit_id == habit.id).all()
                if s.status in ("pending", "accepted")]


class FokusTest(Grundlage):
    def test_gewohnheit_ruht_und_serie_wird_ausgesetzt_und_zurueckgenommen(self):
        h = self.habit("CompTIA")
        serie = self.termin("CompTIA-Abend", um(MO - timedelta(weeks=4), 17), um(MO - timedelta(weeks=4), 18),
                            recurrence_rule="FREQ=WEEKLY;BYDAY=MO", recurrence_exdates="2027-01-01")
        p = fokus.anlegen(self.db, "Pruefung", MO, MO + timedelta(days=6), [h.id], [serie.id])
        self.assertTrue(fokus.ruht(self.db, h.id, MO))
        self.assertIn("2027-03-08", serie.recurrence_exdates)
        in_phase = [s for s in self.sitzungen(h) if MO <= s.start.date() <= MO + timedelta(days=6)]
        self.assertEqual(in_phase, [])
        fokus.loeschen(self.db, p)
        self.db.refresh(serie)
        self.assertEqual(serie.recurrence_exdates, "2027-01-01", "Hand-EXDATE bleibt, Phasen-EXDATE weg")


class LernzielTest(Grundlage):
    def test_pensum_aus_rest_und_wochen_abzueglich_serie(self):
        h = self.habit("CompTIA", stunden=0.0, category="lernen")
        serie = self.termin("CompTIA-Abend", um(MO - timedelta(weeks=1), 17), um(MO - timedelta(weeks=1), 18),
                            recurrence_rule="FREQ=WEEKLY;BYDAY=MO")
        z = lernziele.anlegen(self.db, "A+ Core 1", MO + timedelta(weeks=10), 50, h.id, [serie.id], termin=True)
        r = lernziele.rechnung(self.db, z, ab=MO)
        self.assertAlmostEqual(r["pensum_minuten"], 50 * 60 / 10, delta=1)
        bedarf = lernziele.wochenbedarf_minuten(self.db, h.id, MO)
        self.assertAlmostEqual(bedarf, 600 - 60, delta=1, msg="Serie (1 h) zaehlt mit")
        self.assertEqual(budget.vorrang(self.db, h), budget.VORRANG_LERNZIEL)
        termin = self.db.get(Event, z.termin_id)
        self.assertTrue(termin.all_day)

    def test_termin_folgt_festes_pensum_und_wochenerinnerung(self):
        h = self.habit("Lagerlogistik", stunden=5.0, category="lernen")
        mi = MO + timedelta(days=2)
        serie = self.termin("IHK Logistik lernen", um(mi - timedelta(weeks=1), 17), um(mi - timedelta(weeks=1), 18),
                            recurrence_rule="FREQ=WEEKLY;BYDAY=WE")
        z = lernziele.anlegen(self.db, "Praktische Prüfung", None, 10, h.id, [serie.id],
                              wochen_stunden=2, erinnerung_ab=um(MO, 15))
        self.assertIsNone(z.termin_id, "ohne Datum kein Ganztagstermin")
        r = lernziele.rechnung(self.db, z, ab=MO)
        self.assertEqual(r["pensum_minuten"], 120)
        self.assertIsNone(r["lerntage"])
        self.assertAlmostEqual(lernziele.wochenbedarf_minuten(self.db, h.id, MO), 60, delta=1,
                               msg="2 h Pensum abzueglich der Mittwochsserie (1 h)")
        self.assertEqual(budget.vorrang(self.db, h), budget.VORRANG_LERNZIEL)
        erinnerung = self.db.get(Event, z.erinnerung_id)
        self.assertEqual(erinnerung.recurrence_rule, "FREQ=WEEKLY")
        self.assertEqual(erinnerung.start, um(MO, 15))
        self.assertIn("Praktische Prüfung", erinnerung.title)
        zeile = lernziele.plan(self.db)[0]
        self.assertTrue(zeile["termin_offen"])
        self.assertIsNone(zeile["pruefung"])
        self.assertTrue(zeile["erinnerung"])

    def test_pensum_ohne_termin_hoechstens_der_rest(self):
        h = self.habit("Lagerlogistik", category="lernen")
        z = lernziele.anlegen(self.db, "Praxis", None, 3, h.id, wochen_stunden=5, stunden_vorher=2,
                              erinnerung_wochen=0)
        self.assertIsNone(z.erinnerung_id)
        self.assertEqual(lernziele.rechnung(self.db, z, ab=MO)["pensum_minuten"], 60)

    def test_ohne_termin_und_ohne_wochenstunden_abgelehnt(self):
        with self.assertRaises(ValueError):
            lernziele.anlegen(self.db, "Praxis", None, 10, None)

    def test_termin_eintragen_beendet_erinnerung_und_rechnet_bis_dahin(self):
        h = self.habit("Lagerlogistik", category="lernen")
        vor_zwei_wochen = datetime.now(BERLIN).replace(tzinfo=None, microsecond=0) - timedelta(weeks=2)
        z = lernziele.anlegen(self.db, "Praxis", None, 10, h.id, wochen_stunden=2, erinnerung_ab=vor_zwei_wochen)
        serie_id = z.erinnerung_id
        lernziele.aendern(self.db, z, pruefung=MO + timedelta(weeks=5))
        self.assertIsNone(z.erinnerung_id)
        serie = self.db.get(Event, serie_id)
        self.assertIn("UNTIL=", serie.recurrence_rule, "vergangene Erinnerungen bleiben, die Serie endet")
        termin = self.db.get(Event, z.termin_id)
        self.assertTrue(termin.all_day)
        self.assertEqual(termin.start.date(), MO + timedelta(weeks=5))
        r = lernziele.rechnung(self.db, z, ab=MO)
        self.assertAlmostEqual(r["pensum_minuten"], 10 * 60 / 5, delta=1)

    def test_kuenftige_erinnerung_verschwindet_beim_eintragen(self):
        h = self.habit("Lagerlogistik", category="lernen")
        z = lernziele.anlegen(self.db, "Praxis", None, 10, h.id, wochen_stunden=2, erinnerung_ab=um(MO, 15))
        serie_id = z.erinnerung_id
        lernziele.aendern(self.db, z, pruefung=MO + timedelta(weeks=5))
        self.assertIsNone(self.db.get(Event, serie_id))

    def test_datum_zuruecknehmen_gibt_termin_folgt_mit_erinnerung(self):
        h = self.habit("Lagerlogistik", category="lernen")
        z = lernziele.anlegen(self.db, "Praxis", None, 10, h.id, wochen_stunden=2, erinnerung_ab=um(MO, 15))
        lernziele.aendern(self.db, z, pruefung=MO + timedelta(weeks=5))
        termin_id = z.termin_id
        self.assertIsNone(z.erinnerung_id)
        lernziele.aendern(self.db, z, termin_offen=True)
        self.assertIsNone(z.pruefung)
        self.assertIsNone(z.termin_id)
        self.assertIsNone(self.db.get(Event, termin_id), "der Prüfungstag gilt nicht mehr")
        serie = self.db.get(Event, z.erinnerung_id)
        self.assertEqual(serie.recurrence_rule, "FREQ=WEEKLY")
        self.assertEqual(lernziele.rechnung(self.db, z, ab=MO)["pensum_minuten"], 120)
        self.assertTrue(lernziele.plan(self.db)[0]["termin_offen"])
        # Zweimal zuruecknehmen legt keine zweite Serie an.
        lernziele.aendern(self.db, z, termin_offen=True)
        self.assertEqual(self.db.query(Event).filter(Event.title.like("Prüfungstermin erfragen%")).count(), 1)

    def test_zuruecknehmen_braucht_wochenstunden_und_kein_datum(self):
        h = self.habit("CompTIA", category="lernen")
        z = lernziele.anlegen(self.db, "Core 1", MO + timedelta(weeks=4), 20, h.id)
        with self.assertRaises(ValueError):
            lernziele.aendern(self.db, z, termin_offen=True)
        with self.assertRaises(ValueError):
            lernziele.aendern(self.db, z, termin_offen=True, pruefung=MO + timedelta(weeks=6))
        self.db.rollback()
        lernziele.aendern(self.db, z, termin_offen=True, wochen_stunden=3, erinnerung_wochen=2)
        self.assertIsNone(z.pruefung)
        self.assertEqual(self.db.get(Event, z.erinnerung_id).recurrence_rule, "FREQ=WEEKLY;INTERVAL=2")

    def test_ergebnis_schliesst_ziel_und_erinnerung(self):
        h = self.habit("Lagerlogistik", category="lernen")
        z = lernziele.anlegen(self.db, "Praxis", None, 10, h.id, wochen_stunden=2, erinnerung_ab=um(MO, 15))
        lernziele.aendern(self.db, z, ergebnis="bestanden")
        self.assertTrue(z.erledigt)
        self.assertIsNone(z.erinnerung_id)
        self.assertEqual(lernziele.offen(self.db), [])
        self.assertNotEqual(budget.vorrang(self.db, h), budget.VORRANG_LERNZIEL)
        fertig = lernziele.abgeschlossen(self.db)
        self.assertEqual([(f["titel"], f["ergebnis"]) for f in fertig], [("Praxis", "bestanden")])
        with self.assertRaises(ValueError):
            lernziele.aendern(self.db, z, ergebnis="vielleicht")
        lernziele.aendern(self.db, z, erledigt=False)
        self.assertIsNone(z.ergebnis, "zuruecknehmen loescht das Ergebnis")

    def test_ziel_ohne_termin_steht_hinter_datierten(self):
        h = self.habit("CompTIA", category="lernen")
        ohne = lernziele.anlegen(self.db, "Später", None, 10, h.id, wochen_stunden=2, erinnerung_wochen=0)
        mit = lernziele.anlegen(self.db, "Core 1", MO + timedelta(weeks=4), 20, h.id)
        self.assertEqual(lernziele.aktuelles(self.db, h.id).id, mit.id)
        self.assertEqual([z["id"] for z in lernziele.plan(self.db)], [mit.id, ohne.id])
        self.assertEqual(lernziele._beginn(self.db, ohne), MO + timedelta(weeks=4, days=1))

    def test_dichte_termine_rechnen_als_kette(self):
        # Core 1 und Core 2 einen Tag auseinander: nacheinander gerechnet hatte
        # Core 2 keinen Lerntag und brauchte 50 h x 7 pro Woche.
        h = self.habit("CompTIA", stunden=0.0, category="lernen")
        c1 = lernziele.anlegen(self.db, "Core 1", MO + timedelta(weeks=8), 50, h.id, termin=False)
        c2 = lernziele.anlegen(self.db, "Core 2", MO + timedelta(weeks=8, days=1), 50, h.id, termin=False)
        r1 = lernziele.rechnung(self.db, c1, ab=MO)
        r2 = lernziele.rechnung(self.db, c2, ab=MO)
        self.assertAlmostEqual(r1["pensum_minuten"] / 60, 50 / 8, delta=0.05)
        self.assertAlmostEqual(r2["pensum_minuten"] / 60, 100 / (57 / 7), delta=0.05,
                               msg="Core 2 rechnet bis zu seinem Termin samt Core 1")
        self.assertEqual(r2["lerntage"], 57)
        self.assertEqual(r2["kette"], 2)
        self.assertAlmostEqual(r2["rest_minuten"], 50 * 60, delta=1)
        self.assertAlmostEqual(lernziele.pensum_minuten(self.db, h.id, ab=MO), r2["pensum_minuten"], delta=1,
                               msg="das engste Ziel bestimmt das Wochenpensum")
        zeilen = {z["id"]: z for z in lernziele.plan(self.db, kapazitaet_minuten_woche=20 * 60)}
        self.assertTrue(zeilen[c2.id]["machbar"])

    def test_ueberschuss_beim_ersten_ziel_zaehlt_fuers_naechste(self):
        h = self.habit("CompTIA", stunden=0.0, category="lernen")
        c1 = lernziele.anlegen(self.db, "Core 1", MO + timedelta(weeks=4), 10, h.id, termin=False,
                               stunden_vorher=14)
        c2 = lernziele.anlegen(self.db, "Core 2", MO + timedelta(weeks=8), 10, h.id, termin=False)
        self.assertEqual(lernziele.rechnung(self.db, c1, ab=MO)["rest_minuten"], 0)
        r2 = lernziele.rechnung(self.db, c2, ab=MO)
        self.assertAlmostEqual(r2["rest_minuten"], 6 * 60, delta=1)
        self.assertAlmostEqual(r2["gelernt_minuten"], 4 * 60, delta=1)

    def test_andere_gewohnheit_mit_lernziel_teilt_die_kapazitaet(self):
        a = self.habit("CompTIA", stunden=0.0, category="lernen")
        b = self.habit("Lagerlogistik", stunden=0.0, category="lernen")
        lernziele.anlegen(self.db, "Core 1", MO + timedelta(weeks=10), 50, a.id, termin=False)
        lernziele.anlegen(self.db, "Praxis", None, 10, b.id, wochen_stunden=2, erinnerung_wochen=0)
        zeilen = {z["titel"]: z for z in lernziele.plan(self.db, kapazitaet_minuten_woche=6 * 60)}
        self.assertEqual(zeilen["Core 1"]["kapazitaet_stunden_woche"], 4.0, "6 h frei minus 2 h Praxis")

    def test_loeschen_beendet_erinnerung(self):
        z = lernziele.anlegen(self.db, "Praxis", None, 10, None, wochen_stunden=2, erinnerung_ab=um(MO, 15))
        serie_id = z.erinnerung_id
        lernziele.loeschen(self.db, z)
        self.assertIsNone(self.db.get(Event, serie_id))


class BudgetTest(Grundlage):
    def test_vorrang_lernziel_vor_sport_vor_rest_und_kuerzen(self):
        lern = self.habit("CompTIA", stunden=0.0, category="lernen")
        sport = self.habit("Sport (zuhause)", stunden=2.0)
        rest = self.habit("Schach", stunden=200.0, category="hobby")
        lernziele.anlegen(self.db, "A+", MO + timedelta(weeks=2), 30, lern.id, termin=False)
        w = budget.woche(self.db, MO)
        self.assertGreater(w["zuteilung"][lern.id], 0)
        self.assertAlmostEqual(w["zuteilung"][sport.id], 120, delta=1)
        self.assertLess(w["zuteilung"][rest.id], 200 * 60)
        self.assertIn("hobby_abend", w["warnungen"])
        self.assertLessEqual(w["zuteilung"][rest.id], budget.HOBBY_ABEND_MINUTEN + 1)

    def test_fenster_ist_ganze_freie_zeit_arbeit_belegt(self):
        self.termin("Arbeit", um(MO, 7), um(MO, 15, 45), calendar_id=DAYTYPE_CALENDARS["arbeit"])
        frei = budget.freie_intervalle(self.db, MO)
        for s, e in frei:
            self.assertFalse(s < um(MO, 16, 15) and e > um(MO, 7), (s, e))

    def test_vorschau_rollt_zurueck(self):
        h = self.habit("Sport (zuhause)", stunden=1.0)
        vorher = h.target_hours_per_week
        antwort = zeitbudget_vorschau(BudgetIn(woche=MO, wuensche={h.id: 240}), db=self.db)
        self.assertTrue(any(s["habit_id"] == h.id for s in antwort["sitzungen"]))
        self.db.refresh(h)
        self.assertEqual(h.target_hours_per_week, vorher)
        self.assertEqual(self.sitzungen(h), [], "Probe darf nichts festschreiben")


class KonfliktLoesenTest(Grundlage):
    def test_tagestyp_eintraege_sind_gesperrt(self):
        # Durchsicht 112: dieser Weg umging den Schreibschutz von /api/events.
        arbeit = self.termin("Arbeit", um(MO, 6), um(MO, 14), calendar_id=DAYTYPE_CALENDARS["arbeit"])
        for aktion in ("loeschen", "verschieben"):
            with self.assertRaises(PermissionError):
                konflikt_loesen.loesen(self.db, "termin", arbeit.id, aktion, um(MO, 15), um(MO, 16))
        self.db.refresh(arbeit)
        self.assertEqual(arbeit.start, um(MO, 6))

    def test_flexibles_serienvorkommen_weicht_und_wird_verschoben(self):
        serie = self.termin("TryHackMe", um(MO - timedelta(weeks=1), 17), um(MO - timedelta(weeks=1), 18, 30),
                            recurrence_rule="FREQ=WEEKLY;BYDAY=MO", activity_type="lernen")
        self.termin("Zahnarzt", um(MO, 17), um(MO, 18))
        paar = konflikte.bereich(self.db, MO, MO)[0]
        v = konflikt_loesen.vorschlag(self.db, paar["a"], paar["b"])
        self.assertEqual(v["weicht"]["titel"], "TryHackMe")
        ziel = next(o for o in v["optionen"] if o["aktion"] == "verschieben")
        konflikt_loesen.loesen(self.db, "termin", v["weicht"]["id"], "verschieben",
                               datetime.fromisoformat(ziel["start"]))
        self.assertEqual(konflikte.bereich(self.db, MO, MO), [])
        self.db.refresh(serie)
        self.assertIn("2027-03-08", serie.recurrence_exdates)


    def _paar(self):
        return konflikte.bereich(self.db, MO, MO)[0]

    def test_wege_nennen_ziel_und_zeiten_fuer_beide(self):
        # Hobby 17:00-19:00 (flexibel), Zahnarzt 18:00-19:00 (fest).
        self.termin("Modellbau", um(MO, 17), um(MO, 19), activity_type="hobby")
        self.termin("Zahnarzt", um(MO, 18), um(MO, 19))
        paar = self._paar()
        v = konflikt_loesen.vorschlag(self.db, paar["a"], paar["b"])
        nach = {(w["aktion"], w["ziel"]["titel"]): w for w in v["wege"]}
        # Der Weichende (Hobby) steht vorn.
        self.assertEqual(v["wege"][0]["ziel"]["titel"], "Modellbau")
        self.assertEqual(nach[("kuerzen", "Modellbau")]["ende"], um(MO, 18).isoformat(timespec="minutes"))
        self.assertEqual(nach[("verschieben", "Zahnarzt")]["start"], um(MO, 19).isoformat(timespec="minutes"))
        self.assertEqual(nach[("verschieben", "Modellbau")]["start"], um(MO, 16).isoformat(timespec="minutes"))
        self.assertIn(("loeschen", "Zahnarzt"), nach)
        # Der feste Zahnarzt wird nicht gekuerzt.
        self.assertNotIn(("kuerzen", "Zahnarzt"), nach)
        for w in v["wege"]:
            self.assertTrue(w["text"])

    def test_zwei_feste_termine_bekommen_wege_aber_keinen_weichenden(self):
        self.termin("Arzt", um(MO, 9), um(MO, 10))
        self.termin("Amt", um(MO, 9, 30), um(MO, 10, 30))
        paar = self._paar()
        v = konflikt_loesen.vorschlag(self.db, paar["a"], paar["b"])
        self.assertIsNone(v["weicht"])
        self.assertEqual(v["optionen"], [])
        aktionen = {(w["aktion"], w["ziel"]["titel"]) for w in v["wege"]}
        self.assertIn(("verschieben", "Amt"), aktionen)
        self.assertIn(("verschieben", "Arzt"), aktionen)
        self.assertNotIn("kuerzen", {a for a, _ in aktionen})

    def test_kuerzen_eines_serienvorkommens_laesst_die_serie_stehen(self):
        serie = self.termin("Film", um(MO - timedelta(weeks=1), 20), um(MO - timedelta(weeks=1), 23),
                            recurrence_rule="FREQ=WEEKLY;BYDAY=MO", activity_type="hobby")
        self.termin("Anruf", um(MO, 22), um(MO, 23))
        paar = self._paar()
        w = next(x for x in konflikt_loesen.wege(self.db, paar["a"], paar["b"])
                 if x["aktion"] == "kuerzen" and x["ziel"]["titel"] == "Film")
        konflikt_loesen.loesen(self.db, "termin", w["ziel"]["id"], "kuerzen",
                               datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["ende"]))
        self.assertEqual(konflikte.bereich(self.db, MO, MO), [])
        self.db.refresh(serie)
        self.assertIn("2027-03-08", serie.recurrence_exdates)
        self.assertEqual(serie.end, um(MO - timedelta(weeks=1), 23), "Basis unveraendert")
        kurz = self.db.query(Event).filter(Event.title == "Film", Event.recurrence_rule.is_(None)).one()
        self.assertEqual((kurz.start, kurz.end), (um(MO, 20), um(MO, 22)))

    def test_loeschen_eines_einzeltermins_und_kuerzen_ohne_ende_lehnt_ab(self):
        self.termin("Modellbau", um(MO, 17), um(MO, 19), activity_type="hobby")
        fest = self.termin("Zahnarzt", um(MO, 18), um(MO, 19))
        with self.assertRaises(ValueError):
            konflikt_loesen.loesen(self.db, "termin", fest.id, "kuerzen")
        konflikt_loesen.loesen(self.db, "termin", fest.id, "loeschen")
        self.assertIsNone(self.db.get(Event, fest.id))
        self.assertEqual(konflikte.bereich(self.db, MO, MO), [])

    def test_einzeltermin_mit_datumskennung_wird_verschoben_nicht_kopiert(self):
        """/api/events gibt auch Einzelterminen `basis::datum` (2026-12-05).

        Vorher galt jedes `::` als Serien-Vorkommen: ein EXDATE am Einzeltermin
        (wirkungslos) plus eine Kopie am neuen Platz, der Termin stand zweimal da.
        """
        ev = self.termin("Zahnarzt", um(MO, 10), um(MO, 11), projekt="garten")
        konflikt_loesen.loesen(self.db, "termin", f"{ev.id}::{MO.isoformat()}", "verschieben",
                               um(MO + timedelta(days=1), 10))
        alle = self.db.query(Event).filter(Event.title == "Zahnarzt").all()
        self.assertEqual(len(alle), 1)
        self.assertEqual(alle[0].start.replace(tzinfo=None), um(MO + timedelta(days=1), 10).replace(tzinfo=None))
        self.assertFalse(alle[0].recurrence_exdates)

    def test_einzeltermin_mit_datumskennung_wird_nicht_ausgesetzt(self):
        self.termin("Modellbau", um(MO, 17), um(MO, 19), activity_type="hobby")
        self.termin("Zahnarzt", um(MO, 18), um(MO, 19))
        paar = self._paar()
        aktionen = {(w["aktion"], w["ziel"]["titel"]) for w in konflikt_loesen.wege(self.db, paar["a"], paar["b"])}
        self.assertNotIn(("aussetzen", "Modellbau"), aktionen)
        self.assertIn(("loeschen", "Modellbau"), aktionen)

    def test_verschobenes_vorkommen_behaelt_ganztaegig_und_projekt(self):
        serie = self.termin("Muell raus", um(MO - timedelta(weeks=1), 0), um(MO - timedelta(weeks=1), 23, 59),
                            recurrence_rule="FREQ=WEEKLY;BYDAY=MO", all_day=True, projekt="haushalt")
        konflikt_loesen.loesen(self.db, "termin", f"{serie.id}::{MO.isoformat()}", "verschieben",
                               um(MO + timedelta(days=1), 0))
        kopie = self.db.query(Event).filter(Event.title == "Muell raus", Event.recurrence_rule.is_(None)).one()
        self.assertTrue(kopie.all_day)
        self.assertEqual(kopie.projekt, "haushalt")

    def test_kuerzen_einer_sitzung_pinnt_sie(self):
        h = self.habit("Lesen", stunden=4.0, dauer=120)
        schedule_week(self.db, _week_start_from_date(MO))
        s = self.sitzungen(h)[0]
        start = s.start.replace(tzinfo=None)
        konflikt_loesen.loesen(self.db, "sitzung", s.id, "kuerzen", ende=start + timedelta(minutes=30))
        self.db.refresh(s)
        self.assertTrue(s.pinned)
        self.assertEqual((s.end - s.start), timedelta(minutes=30))


class LernplanTest(Grundlage):
    def test_vorschau_legt_in_freie_zeit_und_schreibt_nichts(self):
        self.termin("TryHackMe", um(MO - timedelta(weeks=1), 17), um(MO - timedelta(weeks=1), 18, 30),
                    recurrence_rule="FREQ=WEEKLY;BYDAY=MO")
        v = lernplan.Vorgaben(titel="IHK", von=MO, pruefungen=[
            lernplan.Pruefung("Pruefung", um(MO + timedelta(days=8), 8), um(MO + timedelta(days=8), 10, 30))])
        anzahl = self.db.query(Event).count()
        vs = lernplan.vorschau(self.db, v)
        self.assertEqual(self.db.query(Event).count(), anzahl)
        self.assertTrue(any(e["art"] == "probe" for e in vs["eintraege"]))
        for e in vs["eintraege"]:
            s = datetime.fromisoformat(e["start"])
            if s.date() == MO and e["art"] == "lernen":
                self.assertFalse(s < um(MO, 18, 30) and datetime.fromisoformat(e["ende"]) > um(MO, 17),
                                 "nicht auf die Serie")

    def test_anlegen_und_als_ganzes_loeschen(self):
        v = lernplan.Vorgaben(titel="IHK", von=MO, pruefungen=[
            lernplan.Pruefung("Pruefung", um(MO + timedelta(days=3), 8), um(MO + timedelta(days=3), 10))])
        vorher = self.db.query(Event).count()
        plan = lernplan.anlegen(self.db, v)
        self.assertGreater(self.db.query(Event).count(), vorher)
        lernplan.loeschen(self.db, plan)
        self.assertEqual(self.db.query(Event).count(), vorher)


if __name__ == "__main__":
    unittest.main()


class PauseZwischenAllemTest(Grundlage):
    """Owner 2026-11-08: „Grundsaetzlich Pause zwischen allem". Vorher begann Sport in
    der Minute, in der der Heimweg endete, und Lernen direkt hinter Homelab."""

    def _arbeitstag_mit_heimweg(self):
        arbeit = self.termin("Arbeit", um(MO, 7), um(MO, 15, 45), calendar_id=DAYTYPE_CALENDARS["arbeit"])
        self.termin("Weg nach Hause", um(MO, 15, 53), um(MO, 16, 7), calendar_id=WEGE_CALENDAR_ID,
                    travel_for_event_id=arbeit.id, travel_kind="heim")

    def test_freie_zeit_beginnt_erst_nach_der_pause(self):
        self._arbeitstag_mit_heimweg()
        frei = budget.freie_intervalle(self.db, MO)
        nach = [s for s, _ in frei if s > um(MO, 12)]
        self.assertEqual(min(nach), um(MO, 16, 37))

    def test_sitzung_beruehrt_den_heimweg_nicht(self):
        self._arbeitstag_mit_heimweg()
        h = self.habit("Sport (zuhause)", stunden=2.0, dauer=20)
        schedule_week(self.db, MO)
        am_montag = [s for s in self.sitzungen(h) if s.start.date() == MO]
        self.assertTrue(am_montag)
        for s in am_montag:
            self.assertGreaterEqual(s.start.replace(tzinfo=None), um(MO, 16, 37))

    def test_zwei_sitzungen_halten_die_pause(self):
        self._arbeitstag_mit_heimweg()
        self.habit("Sport (zuhause)", stunden=3.0, dauer=20)
        self.habit("Lesen", stunden=3.0, dauer=20, category="lesen")
        schedule_week(self.db, MO)
        liste = sorted((s for s in self.db.query(HabitSession).all()
                        if s.status == "pending" and s.start.date() == MO), key=lambda s: s.start)
        for a, b in zip(liste, liste[1:]):
            if a.habit_id != b.habit_id:
                dauer = (a.end - a.start).total_seconds() / 60
                art = budget.art_von_gewohnheit(self.db.get(Habit, a.habit_id))
                self.assertGreaterEqual((b.start - a.end).total_seconds(), budget.pause_nach(dauer, art) * 60)

    def test_lernplan_haelt_pause_zur_serie(self):
        self.termin("Arbeit", um(MO, 7), um(MO, 14, 30), calendar_id=DAYTYPE_CALENDARS["arbeit"])
        self.termin("Homelab-Zeit", um(MO - timedelta(weeks=1), 15), um(MO - timedelta(weeks=1), 17),
                    recurrence_rule="FREQ=WEEKLY;BYDAY=MO")
        v = lernplan.Vorgaben(titel="IHK", von=MO, probepruefungen=False, pruefungen=[
            lernplan.Pruefung("Pruefung", um(MO + timedelta(days=8), 8), um(MO + timedelta(days=8), 10))])
        am_montag = [datetime.fromisoformat(e["start"]) for e in lernplan.vorschau(self.db, v)["eintraege"]
                     if e["art"] == "lernen" and e["start"].startswith(MO.isoformat())
                     and e["start"] >= um(MO, 12).isoformat()]
        self.assertTrue(am_montag)
        self.assertEqual(min(am_montag), um(MO, 17, 30))


class KeineKruemelUndKeineVergangenheitTest(Grundlage):
    """Gemessen 2026-11-08: ein Lauf um 18:04 legte „Filmabend 08:07-08:24" in den Morgen."""

    def test_heute_nichts_vor_jetzt(self):
        jetzt = datetime.now(BERLIN)
        h = self.habit("Sport (zuhause)", stunden=10.0, dauer=20)
        schedule_week(self.db, _week_start_from_date(jetzt.date()))
        for s in self.sitzungen(h):
            if s.start.date() == jetzt.date():
                self.assertGreaterEqual(s.start.replace(tzinfo=BERLIN), jetzt, s.start)

    def test_rest_unter_halber_sitzung_wird_nicht_gelegt(self):
        h = self.habit("Filmabend", stunden=2.0, dauer=120, category="hobby")
        # 103 von 120 min liegen schon: der Rest von 17 min ist kein Filmabend.
        self.db.add(HabitSession(habit_id=h.id, start=um(MO, 18), end=um(MO, 19, 43),
                                 status="accepted", week_iso=f"{MO.isocalendar()[0]}-W{MO.isocalendar()[1]:02d}"))
        self.db.commit()
        self.db.info["_fuellgrad_probe"] = 0
        schedule_week(self.db, MO)
        self.assertEqual(len(self.sitzungen(h)), 1)


class LernenMehrTest(Grundlage):
    """Mehr Lernen in der freien Zeit (Owner 2026-12-07): Puffer und Untergrenze,
    Hobby-Abend, Pruefungsphase, Lernstand aus der Lernplattform."""

    def test_pensum_geplant_mit_puffer_und_untergrenze(self):
        h = self.habit("CompTIA")
        lernziele.anlegen(self.db, "A+ Core 1", MO + timedelta(weeks=10), 50, h.id, [], termin=False)
        r = lernziele.rechnung(self.db, lernziele.offen(self.db, h.id)[0], ab=MO)
        self.assertAlmostEqual(r["pensum_minuten"], 300, delta=5)
        # 300 x 1,2 = 360 liegt unter der Untergrenze: geplant werden 10 h.
        self.assertAlmostEqual(lernziele.pensum_geplant_minuten(self.db, h.id, ab=MO), 600, delta=1)
        self.assertAlmostEqual(lernziele.wochenbedarf_minuten(self.db, h.id, MO), 600, delta=1)
        zeile = lernziele.plan(self.db)[0]
        # plan() rechnet ab heute, also ueber mehr Wochen: das Pensum ist kleiner,
        # geplant wird trotzdem die Untergrenze.
        self.assertLess(zeile["pensum_stunden_woche"], 10.0)
        self.assertEqual(zeile["pensum_geplant_stunden_woche"], 10.0)

    def test_grosses_pensum_bekommt_zwanzig_prozent_puffer(self):
        h = self.habit("CompTIA")
        lernziele.anlegen(self.db, "A+", MO + timedelta(weeks=10), 200, h.id, [], termin=False)
        geplant = lernziele.pensum_geplant_minuten(self.db, h.id, ab=MO)
        self.assertAlmostEqual(geplant, 1200 * 1.2, delta=10)

    def test_termin_folgt_bleibt_beim_eigenen_pensum(self):
        h = self.habit("Praxis")
        lernziele.anlegen(self.db, "Praktische", None, 40, h.id, [], wochen_stunden=5, erinnerung_wochen=None)
        self.assertAlmostEqual(lernziele.pensum_geplant_minuten(self.db, h.id, ab=MO), 300, delta=1)
        self.assertFalse(lernziele.datiertes_ziel_offen(self.db))

    def test_fertig_gelerntes_ziel_plant_nichts(self):
        h = self.habit("CompTIA")
        lernziele.anlegen(self.db, "A+", MO + timedelta(weeks=10), 10, h.id, [], stunden_vorher=10, termin=False)
        self.assertEqual(lernziele.pensum_geplant_minuten(self.db, h.id, ab=MO), 0)

    def test_hobby_abend_deckelt_die_uebrigen_und_legt_sie_auf_einen_tag(self):
        lern = self.habit("CompTIA", stunden=2)
        self.habit("Laufen", stunden=3, dauer=45, category="sport")
        film = self.habit("Filmabend", stunden=4, dauer=120, category="hobby")
        schach = self.habit("Schach", stunden=3, dauer=60, category="hobby")
        lernziele.anlegen(self.db, "A+", MO + timedelta(weeks=10), 50, lern.id, [], termin=False)
        w = budget.woche(self.db, MO)
        rest = sum(w["zuteilung"][h] for h in (film.id, schach.id))
        self.assertLessEqual(rest, budget.HOBBY_ABEND_MINUTEN + 1)
        self.assertIn("hobby_abend", w["warnungen"])
        abend = budget.hobby_abend_tag(self.db, MO)
        self.assertIsNotNone(abend)
        self.assertIn(abend.weekday(), (5, 6), "ohne Arbeitstage ist das Wochenende der freie Tag")
        self.db.info["_fuellgrad_probe"] = 0
        schedule_week(self.db, MO)
        tage = {s.start.date() for h in (film, schach) for s in self.sitzungen(h)}
        self.assertTrue(tage, "der Hobby-Abend findet statt")
        self.assertEqual(tage, {abend}, "alle Hobby-Sitzungen liegen am Hobby-Abend")

    def test_ohne_datiertes_ziel_kein_hobby_abend(self):
        self.habit("Filmabend", stunden=4, dauer=120, category="hobby")
        self.habit("Schach", stunden=3, dauer=60, category="hobby")
        w = budget.woche(self.db, MO)
        self.assertNotIn("hobby_abend", w["warnungen"])
        self.assertIsNone(budget.hobby_abend_tag(self.db, MO))

    def test_pruefungsphase_wird_angelegt_und_waechst_mit_dem_termin(self):
        from backend.models import Fokusphase
        h = self.habit("CompTIA")
        heute = date.today()
        z = lernziele.anlegen(self.db, "A+ Core 1", heute + timedelta(weeks=8), 50, h.id, [], termin=False)
        phasen = self.db.query(Fokusphase).filter(Fokusphase.fuell_gewohnheit == h.id).all()
        self.assertEqual(len(phasen), 1)
        p = phasen[0]
        self.assertEqual((p.von, p.bis), (heute, heute + timedelta(weeks=8)))
        self.assertTrue(p.titel.startswith(lernziele.PRUEFUNGSPHASE_PRAEFIX))
        self.assertEqual(json.loads(p.gewohnheiten), [], "nichts ruht")
        self.assertEqual(fokus.fuell_gewohnheit(self.db, heute + timedelta(days=3)), h.id)
        # Zweites Ziel der Kette spaeter: die Phase bleibt bei der NAECHSTEN Pruefung,
        # es entsteht keine zweite.
        z2 = lernziele.anlegen(self.db, "A+ Core 2", heute + timedelta(weeks=9), 50, h.id, [], termin=False)
        lernziele.pruefungsphase_sichern(self.db)
        phasen = self.db.query(Fokusphase).filter(Fokusphase.fuell_gewohnheit == h.id).all()
        self.assertEqual(len(phasen), 1)
        self.assertEqual(phasen[0].bis, heute + timedelta(weeks=8))
        # Termin verschoben: die Phase folgt dem naechsten Termin, in beide Richtungen.
        lernziele.aendern(self.db, z, pruefung=heute + timedelta(weeks=12))
        self.assertEqual(phasen[0].bis, heute + timedelta(weeks=9), "jetzt ist Core 2 die naechste")
        self.assertIn("Core 2", phasen[0].titel)
        lernziele.aendern(self.db, z, pruefung=heute + timedelta(weeks=6))
        self.assertEqual(phasen[0].bis, heute + timedelta(weeks=6))
        # Bestanden: die folgende Pruefung rueckt nach.
        lernziele.aendern(self.db, z, ergebnis="bestanden")
        self.assertEqual(phasen[0].bis, z2.pruefung)

    def test_ohne_datiertes_ziel_keine_pruefungsphase(self):
        from backend.models import Fokusphase
        h = self.habit("Praxis")
        lernziele.anlegen(self.db, "Praktische", None, 40, h.id, [], wochen_stunden=5, erinnerung_wochen=None)
        self.assertEqual(lernziele.pruefungsphase_sichern(self.db), [])
        self.assertEqual(self.db.query(Fokusphase).count(), 0)

    def test_lernstand_landet_ueber_die_quelle_am_ziel(self):
        from backend.models import HabitQuelle
        from backend.tenant import _session_sub
        h = self.habit("CompTIA")
        self.db.add(HabitQuelle(habit_id=h.id, dienst="lernstufe", kennung="comptia-aplus"))
        self.db.commit()
        lernziele.anlegen(self.db, "A+", MO + timedelta(weeks=10), 50, h.id, [], stunden_vorher=20, termin=False)
        self.assertIsNone(lernziele.plan(self.db)[0]["lernstand"])
        n = lernziele.lernstand_setzen(self.db, _session_sub(self.db), "lernstufe", [
            {"kennung": "comptia-aplus", "reife_prozent": 40, "bestehensgrenze": 70,
             "rest_minuten": 600, "grund": "vorschlag", "stand": "2026-12-07T18:00"},
            {"kennung": "ihk-wiso", "reife_prozent": 90, "rest_minuten": 0},
        ])
        self.assertEqual(n, 2)
        stand = lernziele.plan(self.db)[0]["lernstand"]
        self.assertEqual(stand["reife_prozent"], 40)
        self.assertEqual(stand["kurse"], ["comptia-aplus"])
        self.assertEqual(stand["rest_minuten"], 600)
        # Vorschlag = schon gelernt (20 h vorher) + geschaetzter Rest (10 h).
        self.assertEqual(stand["bedarf_vorschlag_stunden"], 30.0)
        # Der Bedarf selbst bleibt unangetastet: uebernommen wird nur per Knopf.
        self.assertEqual(lernziele.plan(self.db)[0]["stunden_bedarf"], 50)
        # Ohne Quelle am Ziel kein Stand.
        g = self.habit("Netzwerk")
        lernziele.anlegen(self.db, "Network+", MO + timedelta(weeks=20), 50, g.id, [], termin=False)
        zeile = next(z for z in lernziele.plan(self.db) if z["titel"] == "Network+")
        self.assertIsNone(zeile["lernstand"])


class VerpasstTest(Grundlage):
    """Block auf eine abgelaufene, wohl nicht gemachte Sitzung gezogen (Owner 2026-12-08)."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        from backend import handzeit
        uhr = mock.patch.object(handzeit, "jetzt", return_value=um(MO, 21))
        uhr.start()
        self.addCleanup(uhr.stop)

    def _sitzung(self, habit, s, e, status="pending"):
        sitzung = HabitSession(habit_id=habit.id, start=s, end=e, status=status, week_iso="2027-W10")
        self.db.add(sitzung)
        self.db.commit()
        return sitzung

    def _video(self, s, minuten):
        from backend.models import ZeitIst
        self.db.add(ZeitIst(date=s.date(), start=s, end=s + timedelta(minutes=minuten), art="handy",
                            titel="Video-Apps", quelle="handy", extern_id=f"v@{s.isoformat()}",
                            taetigkeit="kategorie:video"))
        self.db.commit()

    def _paar(self):
        return konflikte.bereich(self.db, MO, MO)[0]

    def test_abgelaufene_sitzung_mit_video_bekommt_den_weg_verpasst_vorn(self):
        lesen = self.habit("Lesen", category="lesen")
        sitzung = self._sitzung(lesen, um(MO, 17), um(MO, 18))
        self._video(um(MO, 17), 60)
        self.termin("Videospiel", um(MO, 17), um(MO, 18), activity_type="hobby")
        paar = self._paar()
        wege = konflikt_loesen.wege(self.db, paar["a"], paar["b"])
        self.assertEqual(wege[0]["aktion"], "verpasst")
        self.assertEqual(wege[0]["ziel"]["id"], sitzung.id)
        self.assertEqual(wege[0]["wahrscheinlichkeit"], 0.0)
        self.assertIn("Video-Apps 60 min", wege[0]["grund"])
        self.assertEqual(wege[0]["text"], "„Lesen“ als verpasst werten, „Videospiel“ übernimmt die Zeit")
        self.assertEqual([w["aktion"] for w in wege].count("verpasst"), 1)

        konflikt_loesen.loesen(self.db, "sitzung", sitzung.id, "verpasst")
        self.db.refresh(sitzung)
        self.assertEqual(sitzung.status, "missed")
        from backend.models import ZeitRueckfrage
        frage = self.db.query(ZeitRueckfrage).filter(ZeitRueckfrage.session_id == sitzung.id).one()
        self.assertEqual((frage.antwort, frage.wahrscheinlichkeit), ("nein", 0.0))
        self.assertEqual(konflikte.bereich(self.db, MO, MO), [])

    def test_ohne_handydaten_oder_kuenftig_kein_weg_verpasst(self):
        lesen = self.habit("Lesen", category="lesen")
        # Abgelaufen, aber Handy aus: 0.5, keine Aussage.
        self._sitzung(lesen, um(MO, 17), um(MO, 18))
        self.termin("Videospiel", um(MO, 17), um(MO, 18), activity_type="hobby")
        paar = self._paar()
        aktionen = [w["aktion"] for w in konflikt_loesen.wege(self.db, paar["a"], paar["b"])]
        self.assertNotIn("verpasst", aktionen)
        # Kuenftig, selbst mit Video daneben.
        self._sitzung(lesen, um(MO, 22), um(MO, 23))
        self._video(um(MO, 22), 60)
        self.termin("Serie", um(MO, 22), um(MO, 23), activity_type="hobby")
        spaet = konflikte.bereich(self.db, MO, MO)[-1]
        self.assertNotIn("verpasst", [w["aktion"] for w in konflikt_loesen.wege(self.db, spaet["a"], spaet["b"])])

    def test_verpasst_gilt_nur_fuer_sitzungen(self):
        t = self.termin("Arzt", um(MO, 9), um(MO, 10))
        with self.assertRaises(ValueError):
            konflikt_loesen.loesen(self.db, "termin", t.id, "verpasst")
