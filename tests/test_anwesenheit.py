"""Anwesenheit aus Home Assistant (`backend/anwesenheit.py`).

Die Szenarien der Planung vom 2026-12-05 als Tests:

* **Frueher heim** fragt, aber erst nach zehn stabilen Minuten, nur waehrend
  Arbeit/Schule und nur, wenn noch mindestens 45 Minuten frei werden.
* **Kurz Sachen holen** fragt nicht (wieder weg), ein **Wackler** unter 15 Minuten
  ist keine Abwesenheit.
* **Gar nicht los** fragt eine Stunde nach Beginn; Schule kennt kein Homeoffice.
* **Ein stummer Sensor fragt nicht**, ein beantworteter Tag auch nicht.
* **Ohne Antwort aendert sich nichts**: Melden allein setzt nie einen Tagestyp.
* **Noch nicht da**: Zuhause-Sitzungen aus der Abwesenheit werden neu gelegt,
  Sprache (geht unterwegs) nicht, und nach „Handy vergessen" gar nichts.
* **Antworten wirken ueber die vorhandenen Wege**: Feierabend kuerzt den Tag und
  schreibt das Zeitkonto, Krank setzt krank, Frei genommen macht den Tag frei
  und bucht einen Ausgleich, der das Soll abzieht.
"""

import json
import os
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-anwesenheit.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend import anwesenheit, handzeit
from backend.anwesenheit import frage_bestimmen
from backend.config import settings
from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
from backend.models import Event, Habit, HabitSession, MandantEinstellung
from backend.urlaub_zeitkonto import PLAN_VORGABE, tagesrechnung

MO = date(2030, 3, 4)  # ein Montag in der Zukunft: der Planer plant nicht rueckwaerts


def um(h, m=0, tag=MO):
    return datetime(tag.year, tag.month, tag.day, h, m)


def daten(wechsel, gemeldet, antworten=None):
    return {
        "wechsel": [{"z": z, "t": t.strftime("%Y-%m-%dT%H:%M")} for z, t in wechsel],
        "gemeldet": gemeldet.strftime("%Y-%m-%dT%H:%M") if gemeldet else None,
        "antworten": antworten or {},
    }


ARBEIT = ("arbeit", (um(7), um(16)))


class FrageTest(unittest.TestCase):
    """Rein, ohne Datenbank: wann gefragt wird und wann nicht."""

    def frage(self, wechsel, jetzt, typ=ARBEIT, gemeldet=None, antworten=None):
        d = daten(wechsel, gemeldet or jetzt, antworten)
        return frage_bestimmen(d, typ[0], typ[1], jetzt)

    def test_frueher_heim_fragt_nach_feierabend(self):
        f = self.frage([(True, um(6)), (False, um(6, 40)), (True, um(12))], um(12, 15))
        self.assertEqual(f["art"], "frueher_schluss")
        self.assertEqual(f["ankunft"], "2030-03-04T12:00")
        self.assertEqual([a["wert"] for a in f["antworten"]], ["feierabend", "krank", "nur_kurz"])

    def test_erst_nach_zehn_stabilen_minuten(self):
        self.assertIsNone(self.frage([(False, um(6, 40)), (True, um(12))], um(12, 5)))

    def test_kurz_sachen_holen_fragt_nicht(self):
        w = [(False, um(6, 40)), (True, um(12)), (False, um(12, 20))]
        self.assertIsNone(self.frage(w, um(12, 30)))

    def test_kurz_vor_ende_lohnt_nicht(self):
        self.assertIsNone(self.frage([(False, um(6, 40)), (True, um(15, 30))], um(15, 45)))

    def test_wackler_ist_keine_abwesenheit(self):
        # Zehn Minuten "weg" (Handshake veraltet): gilt als die ganze Zeit zuhause.
        w = [(True, um(6)), (False, um(9)), (True, um(9, 10))]
        f = self.frage(w, um(9, 30))
        self.assertEqual(f["art"], "was_ist_heute")

    def test_kurze_abwesenheit_ist_kein_frueher_heim(self):
        # 20 min weg mitten am Tag: kein Wackler, aber auch kein Heimkommen von der Arbeit.
        w = [(True, um(6)), (False, um(11, 40)), (True, um(12))]
        self.assertIsNone(self.frage(w, um(12, 30)))

    def test_gar_nicht_los_fragt_nach_einer_stunde(self):
        self.assertIsNone(self.frage([(True, um(6))], um(7, 30)))
        f = self.frage([(True, um(6))], um(8, 5))
        self.assertEqual(f["art"], "was_ist_heute")
        self.assertIn("homeoffice", [a["wert"] for a in f["antworten"]])

    def test_schule_kennt_kein_homeoffice(self):
        f = self.frage([(True, um(6))], um(9, 30), typ=("schule", (um(8), um(14, 40))))
        werte = [a["wert"] for a in f["antworten"]]
        self.assertNotIn("homeoffice", werte)
        self.assertIn("frei", werte)

    def test_stummer_sensor_fragt_nicht(self):
        self.assertIsNone(self.frage([(True, um(6))], um(10), gemeldet=um(8)))

    def test_kein_arbeitstag_kein_fenster_nach_ende(self):
        self.assertIsNone(self.frage([(True, um(6))], um(10), typ=("frei", None)))
        self.assertIsNone(self.frage([(True, um(6))], um(16, 30)))

    def test_beantworteter_tag_fragt_nicht_mehr(self):
        antworten = {"2030-03-04": {"tag": "homeoffice"}}
        self.assertIsNone(self.frage([(True, um(6))], um(10), antworten=antworten))

    def test_nur_kurz_gilt_fuer_diese_heimkehr(self):
        antworten = {"2030-03-04": {"heim@2030-03-04T12:00": "nur_kurz"}}
        w = [(False, um(6, 40)), (True, um(12))]
        self.assertIsNone(self.frage(w, um(12, 30), antworten=antworten))
        # Danach wieder weg und spaeter endgueltig heim: neue Frage.
        w += [(False, um(12, 20)), (True, um(13, 30))]
        f = self.frage(w, um(13, 45), antworten=antworten)
        self.assertEqual(f["ankunft"], "2030-03-04T13:30")

    def test_ohne_meldungen_keine_frage(self):
        self.assertIsNone(frage_bestimmen(daten([], None), *ARBEIT, um(10)))


class ZeitkontoAusgleichTest(unittest.TestCase):
    def test_ausgleich_am_freien_werktag_zieht_das_soll_ab(self):
        self.assertEqual(tagesrechnung({"art": "ausgleich"}, "frei", PLAN_VORGABE["0"])["abweichung"], -480)
        self.assertEqual(tagesrechnung({"art": "ausgleich"}, "frei", PLAN_VORGABE["5"])["abweichung"], 0)
        # Unveraendert: Arbeit an einem freien Tag ist Plus, Schule erfuellt.
        self.assertEqual(tagesrechnung({"art": "arbeit", "ist": 60}, "frei", PLAN_VORGABE["0"])["abweichung"], 60)
        self.assertEqual(tagesrechnung({"art": "ausgleich"}, "schule", PLAN_VORGABE["0"])["abweichung"], 0)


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

    def setUp(self):
        with SessionLocal() as db:
            db.query(HabitSession).delete()
            db.query(Habit).delete()
            db.query(MandantEinstellung).filter(MandantEinstellung.key.in_(
                ["anwesenheit", "zeitkonto"])).delete(synchronize_session=False)
            db.query(Event).filter(Event.calendar_id.like("daytype-%"),
                                   Event.calendar_id != "daytype-feiertag-0000-0000-000000000000"
                                   ).delete(synchronize_session=False)
            db.commit()
        tokens = mock.patch.object(settings, "ZEIT_INGEST_TOKENS", "anwesenheit:geheim,schach:anders")
        tokens.start()
        self.addCleanup(tokens.stop)
        self.uhr = mock.patch.object(handzeit, "jetzt", return_value=um(6))
        self.uhr.start()
        self.addCleanup(self.uhr.stop)

    def _jetzt(self, wert):
        handzeit.jetzt.return_value = wert

    def _melden(self, zuhause, wann, token="geheim"):
        self._jetzt(wann)
        return self.client.post("/api/zeit/anwesenheit", headers={"X-Zeit-Token": token},
                                json={"zuhause": zuhause})

    def _arbeitstag(self, von="07:00", bis="16:00"):
        r = self.client.post("/api/day-type/set", headers=self.kopf,
                             params={"date": MO.isoformat(), "type": "arbeit", "von": von, "bis": bis})
        self.assertEqual(r.status_code, 200, r.text)

    def _fenster(self):
        with SessionLocal() as db:
            return anwesenheit.heutiges_fenster(db, MO)

    def _habit(self, name, nur_zuhause=True):
        r = self.client.post("/api/habits", headers=self.kopf,
                             json={"name": name, "category": "lesen", "nur_zuhause": nur_zuhause})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    def _sitzung(self, habit_id, start, minuten=60):
        with SessionLocal() as db:
            s = HabitSession(habit_id=habit_id, start=start, end=start + timedelta(minutes=minuten),
                             status="pending", week_iso="2030-W10")
            db.add(s)
            db.commit()
            return s.id

    def _status(self, sid):
        with SessionLocal() as db:
            return db.get(HabitSession, sid).status

    # ── Melden ──

    def test_melden_braucht_den_token_dieser_quelle(self):
        self.assertEqual(self._melden(True, um(6), token="falsch").status_code, 401)
        self.assertEqual(self._melden(True, um(6), token="anders").status_code, 401)
        with mock.patch.object(settings, "ZEIT_INGEST_TOKENS", ""), \
                mock.patch.object(settings, "ZEIT_INGEST_TOKEN", ""):
            self.assertEqual(self._melden(True, um(6)).status_code, 403)

    def test_gleicher_zustand_ist_nur_lebenszeichen(self):
        self.assertTrue(self._melden(True, um(6)).json()["wechsel"])
        self.assertFalse(self._melden(True, um(6, 30)).json()["wechsel"])
        stand = self.client.get("/api/zeit/anwesenheit", headers=self.kopf).json()
        self.assertEqual((stand["zuhause"], stand["seit"], stand["gemeldet"]),
                         (True, "2030-03-04T06:00", "2030-03-04T06:30"))

    def test_melden_allein_aendert_den_tagestyp_nie(self):
        self._arbeitstag()
        self._melden(True, um(6))
        self._melden(True, um(9))
        self.client.get("/api/zeit/anwesenheit/frage", headers=self.kopf)
        typ, fenster = self._fenster()
        self.assertEqual((typ, fenster[1]), ("arbeit", um(16)))

    # ── Noch nicht da ──

    def test_heimkehr_legt_verpasste_zuhause_sitzungen_neu(self):
        lesen = self._habit("Lesen")
        sprache = self._habit("Sprache", nur_zuhause=False)
        verpasst = self._sitzung(lesen, um(17))
        unterwegs = self._sitzung(sprache, um(17, 30))
        knapp = self._sitzung(lesen, um(18, 55))  # begann fuenf Minuten vor der Heimkehr
        self._melden(True, um(6))
        self._melden(False, um(16, 30))
        r = self._melden(True, um(19)).json()
        self.assertEqual([g["vorher"] for g in r["neu_gelegt"]], ["2030-03-04T17:00"])
        with SessionLocal() as db:
            s = db.get(HabitSession, verpasst)
            self.assertTrue(s.status == "dismissed" or s.start >= um(19, 15), (s.status, s.start))
        self.assertEqual(self._status(unterwegs), "pending")
        self.assertEqual(self._status(knapp), "pending")

    def test_heimkehr_legt_zuerst_in_den_rest_des_tages(self):
        # Lernen ginge im Planer bevorzugt aufs Wochenende; abends ist aber Platz.
        mathe = self._habit("Mathe")
        with SessionLocal() as db:
            db.get(Habit, mathe).category = "lernen"
            db.commit()
        sid = self._sitzung(mathe, um(15, 15))
        self._melden(True, um(6))
        self._melden(False, um(15))
        r = self._melden(True, um(18)).json()
        self.assertEqual(len(r["neu_gelegt"]), 1, r)
        with SessionLocal() as db:
            s = db.get(HabitSession, sid)
            self.assertEqual((s.status, s.start.date()), ("pending", MO))
            self.assertGreaterEqual(s.start, um(18, 15))

    def test_wackler_legt_nichts_neu(self):
        sid = self._sitzung(self._habit("Lesen"), um(17))
        self._melden(True, um(6))
        self._melden(False, um(16, 55))
        self.assertEqual(self._melden(True, um(17, 5)).json()["neu_gelegt"], [])
        self.assertEqual(self._status(sid), "pending")

    def test_nach_handy_vergessen_legt_heimkehr_nichts_neu(self):
        self._arbeitstag()
        sid = self._sitzung(self._habit("Lesen"), um(17))
        self._melden(True, um(6))
        self._jetzt(um(8, 30))
        r = self.client.post("/api/zeit/anwesenheit/antwort", headers=self.kopf,
                             json={"art": "was_ist_heute", "antwort": "handy_vergessen"})
        self.assertEqual(r.status_code, 200, r.text)
        self._melden(False, um(16, 30))
        self.assertEqual(self._melden(True, um(19)).json()["neu_gelegt"], [])
        self.assertEqual(self._status(sid), "pending")

    # ── Fragen und Antworten ueber HTTP ──

    def test_frueher_heim_feierabend_kuerzt_tag_und_schreibt_zeitkonto(self):
        self._arbeitstag()
        self._melden(True, um(6))
        self._melden(False, um(6, 40))
        self._melden(True, um(12, 3))
        self._jetzt(um(12, 15))
        f = self.client.get("/api/zeit/anwesenheit/frage", headers=self.kopf).json()["frage"]
        self.assertEqual(f["art"], "frueher_schluss")
        r = self.client.post("/api/zeit/anwesenheit/antwort", headers=self.kopf,
                             json={"art": "frueher_schluss", "antwort": "feierabend",
                                   "ankunft": f["ankunft"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._fenster(), ("arbeit", (um(7), um(12))))
        konto = self.client.get("/api/day-type/zeitkonto", headers=self.kopf).json()
        eintrag = next(e for e in konto["eintraege"] if e["datum"] == MO.isoformat())
        self.assertEqual((eintrag["art"], eintrag["von"], eintrag["bis"]), ("arbeit", "07:00", "12:00"))
        # Danach keine Frage mehr an diesem Tag.
        self.assertIsNone(self.client.get("/api/zeit/anwesenheit/frage", headers=self.kopf).json()["frage"])

    def test_feierabend_ueberschreibt_keinen_eigenen_zeitkonto_eintrag(self):
        self._arbeitstag()
        self.client.put(f"/api/day-type/zeitkonto/eintrag/{MO}", headers=self.kopf,
                        json={"art": "arbeit", "von": "07:00", "bis": "11:30"})
        self._melden(False, um(6, 40))
        self._melden(True, um(12))
        self._jetzt(um(12, 15))
        self.client.post("/api/zeit/anwesenheit/antwort", headers=self.kopf,
                         json={"art": "frueher_schluss", "antwort": "feierabend",
                               "ankunft": "2030-03-04T12:00"})
        konto = self.client.get("/api/day-type/zeitkonto", headers=self.kopf).json()
        eintrag = next(e for e in konto["eintraege"] if e["datum"] == MO.isoformat())
        self.assertEqual(eintrag["bis"], "11:30")

    def test_krank_setzt_krank(self):
        self._arbeitstag()
        self._melden(True, um(6))
        self._jetzt(um(8, 30))
        r = self.client.post("/api/zeit/anwesenheit/antwort", headers=self.kopf,
                             json={"art": "was_ist_heute", "antwort": "krank"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._fenster()[0], "krank")

    def test_frei_genommen_macht_den_tag_frei_und_bucht_ausgleich(self):
        self._arbeitstag()
        self._melden(True, um(6))
        self._jetzt(um(8, 30))
        self.client.post("/api/zeit/anwesenheit/antwort", headers=self.kopf,
                         json={"art": "was_ist_heute", "antwort": "frei"})
        self.assertEqual(self._fenster()[0], "frei")
        konto = self.client.get("/api/day-type/zeitkonto", headers=self.kopf).json()
        eintrag = next(e for e in konto["eintraege"] if e["datum"] == MO.isoformat())
        self.assertEqual((eintrag["art"], eintrag["abweichung"]), ("ausgleich", -480))

    def test_homeoffice_aendert_nichts_und_beendet_die_fragen(self):
        self._arbeitstag()
        self._melden(True, um(6))
        self._jetzt(um(8, 30))
        self.client.post("/api/zeit/anwesenheit/antwort", headers=self.kopf,
                         json={"art": "was_ist_heute", "antwort": "homeoffice"})
        self.assertEqual(self._fenster(), ("arbeit", (um(7), um(16))))
        self._melden(True, um(9))
        self.assertIsNone(self.client.get("/api/zeit/anwesenheit/frage", headers=self.kopf).json()["frage"])

    def test_unpassende_antworten(self):
        self._jetzt(um(10))
        r = self.client.post("/api/zeit/anwesenheit/antwort", headers=self.kopf,
                             json={"art": "was_ist_heute", "antwort": "krank"})
        self.assertEqual(r.status_code, 409)  # kein Arbeitstag
        r = self.client.post("/api/day-type/set", headers=self.kopf,
                             params={"date": MO.isoformat(), "type": "schule", "von": "08:00", "bis": "14:40"})
        r = self.client.post("/api/zeit/anwesenheit/antwort", headers=self.kopf,
                             json={"art": "was_ist_heute", "antwort": "homeoffice"})
        self.assertEqual(r.status_code, 422)

    # ── Vorziehen ──

    def test_vorziehen_holt_die_abendsitzung_in_den_freien_nachmittag(self):
        lesen = self._habit("Lesen")
        sid = self._sitzung(lesen, um(19))
        with SessionLocal() as db:
            ergebnis = anwesenheit.vorziehen(db, um(12, 15))
        self.assertEqual(len(ergebnis), 1, ergebnis)
        with SessionLocal() as db:
            s = db.get(HabitSession, sid)
            self.assertLess(s.start, um(19))
            self.assertGreaterEqual(s.start, um(12, 25))
            self.assertEqual((s.status, s.end - s.start), ("pending", timedelta(minutes=60)))

    # ── Gewohnheit ──

    def test_nur_zuhause_vorgabe_aendern_und_null_ignorieren(self):
        hid = self._habit("Lesen")
        self.assertTrue(self.client.get(f"/api/habits/{hid}", headers=self.kopf).json()["nur_zuhause"])
        r = self.client.put(f"/api/habits/{hid}", headers=self.kopf, json={"nur_zuhause": False})
        self.assertFalse(r.json()["nur_zuhause"], r.text)
        r = self.client.put(f"/api/habits/{hid}", headers=self.kopf, json={"nur_zuhause": None})
        self.assertFalse(r.json()["nur_zuhause"], r.text)


if __name__ == "__main__":
    unittest.main()
