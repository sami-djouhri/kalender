"""Urlaubskonto und Zeitkonto (Entscheide 2026-11-06).

Gesichert wird, was sich still verrechnen kann:

1. Der Vorjahresrest wird VOR dem Anspruch aufgezehrt und verfaellt nach dem
   Stichtag, nicht vorher und nicht gar nicht.
2. Wochenende und Feiertage zaehlen nicht als Urlaubstag.
3. Ein Arbeitstag ohne Eintrag laesst das Zeitkonto in Ruhe; Schule, Urlaub
   und Krank gelten als Soll erfuellt.
4. Die alten Felder der Bilanz bleiben, die Apps lesen sie.
"""
import os
import unittest
from datetime import date

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-urlaub-zeitkonto.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend.database import Base, engine
from backend.main import app, create_jwt_token
from backend.urlaub_zeitkonto import PLAN_VORGABE, jahresrechnung, tagesrechnung


def _tage(*liste):
    je = {}
    for t, a in liste:
        je.setdefault(t.year, []).append((t, a))
    return je


class JahresrechnungTest(unittest.TestCase):
    def test_ohne_anspruch_kein_rest_aber_genommen_und_geplant(self):
        tage = _tage((date(2027, 2, 1), 1.0), (date(2027, 8, 2), 1.0))
        r = jahresrechnung(tage, 2027, None, "03-31", date(2027, 5, 1))
        self.assertEqual((r["genommen"], r["geplant"], r["verbraucht"]), (1.0, 1.0, 2.0))
        self.assertIsNone(r["rest_nach_plan"])
        self.assertIsNone(r["uebertrag"])

    def test_vorjahresrest_wird_zuerst_aufgezehrt_und_der_rest_verfaellt(self):
        # 2026: 28 von 30 genommen, also 2 Tage Rest. 2027: einer im Februar.
        tage = _tage(*[(date(2026, 6, 1 + i), 1.0) for i in range(28)], (date(2027, 2, 3), 1.0))
        vorher = jahresrechnung(tage, 2027, 30.0, "03-31", date(2027, 3, 15))
        self.assertEqual(vorher["uebertrag"]["tage"], 2.0)
        self.assertEqual(vorher["uebertrag"]["genutzt"], 1.0)
        self.assertEqual(vorher["uebertrag"]["offen"], 1.0)
        # Der Februartag kam aus dem Rest: der Anspruch 2027 ist noch voll.
        self.assertEqual(vorher["rest_nach_plan"], 31.0)

        nachher = jahresrechnung(tage, 2027, 30.0, "03-31", date(2027, 4, 1))
        self.assertEqual(nachher["uebertrag"]["verfallen"], 1.0)
        self.assertEqual(nachher["uebertrag"]["offen"], 0.0)
        self.assertEqual(nachher["rest_nach_plan"], 30.0)

    def test_geplanter_tag_vor_dem_stichtag_nutzt_den_rest(self):
        tage = _tage(*[(date(2026, 6, 1 + i), 1.0) for i in range(29)], (date(2027, 3, 20), 1.0))
        r = jahresrechnung(tage, 2027, 30.0, "03-31", date(2027, 1, 10))
        self.assertEqual(r["geplant"], 1.0)
        self.assertEqual(r["uebertrag"]["genutzt"], 1.0)
        self.assertEqual(r["rest_nach_plan"], 30.0)
        self.assertEqual(r["rest_genommen"], 31.0)

    def test_halbe_tage_zaehlen_halb(self):
        tage = _tage((date(2027, 5, 3), 0.5), (date(2027, 5, 4), 1.0))
        r = jahresrechnung(tage, 2027, 30.0, "03-31", date(2027, 6, 1))
        self.assertEqual(r["verbraucht"], 1.5)
        self.assertEqual(r["rest_nach_plan"], 28.5)


class TagesrechnungTest(unittest.TestCase):
    MO = PLAN_VORGABE["0"]
    FR = PLAN_VORGABE["4"]

    def test_beginn_ende_abzueglich_pause(self):
        r = tagesrechnung({"art": "arbeit", "von": "07:00", "bis": "16:45"}, "arbeit", self.MO)
        self.assertEqual((r["soll"], r["ist"], r["abweichung"]), (480, 540, 60))

    def test_freitag_eigene_pause(self):
        r = tagesrechnung({"art": "arbeit", "von": "07:00", "bis": "12:45"}, "arbeit", self.FR)
        self.assertEqual(r["abweichung"], 0)

    def test_ausgleich_zieht_das_soll_ab(self):
        self.assertEqual(tagesrechnung({"art": "ausgleich"}, "arbeit", self.MO)["abweichung"], -480)

    def test_krank_frueher_ist_soll_erfuellt(self):
        self.assertEqual(tagesrechnung({"art": "krank_frueher"}, "arbeit", self.MO)["abweichung"], 0)

    def test_schultag_ist_soll_erfuellt_arbeit_am_samstag_ist_plus(self):
        self.assertEqual(tagesrechnung({"art": "ausgleich"}, "schule", self.MO)["abweichung"], 0)
        r = tagesrechnung({"art": "arbeit", "ist": 120}, "wochenende", PLAN_VORGABE["5"])
        self.assertEqual(r["abweichung"], 120)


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

    def _setzen(self, tag, typ, **extra):
        r = self.client.post("/api/day-type/set", headers=self.kopf,
                             params={"date": tag.isoformat(), "type": typ, **extra})
        self.assertEqual(r.status_code, 200, r.text)

    def test_bilanz_traegt_alte_und_neue_felder_und_zaehlt_kein_wochenende(self):
        self.client.put("/api/day-type/urlaub-einstellung", headers=self.kopf,
                        json={"anspruch": 30, "verfall": "03-31"})
        self._setzen(date(2028, 7, 3), "urlaub")             # Montag
        self._setzen(date(2028, 7, 4), "urlaub", half="true")  # Dienstag, halb
        self._setzen(date(2028, 7, 8), "urlaub")             # Samstag: zaehlt nicht
        b = self.client.get("/api/day-type/urlaub-bilanz", headers=self.kopf,
                            params={"jahr": 2028}).json()
        for feld in ("ganze_tage", "halbe_tage", "verbraucht", "tage"):
            self.assertIn(feld, b)
        self.assertEqual((b["ganze_tage"], b["halbe_tage"], b["verbraucht"]), (1, 1, 1.5))
        self.assertEqual(b["anspruch"], 30.0)
        self.assertEqual(b["rest_nach_plan"], 28.5)

    def test_einstellung_prueft_eingaben(self):
        r = self.client.put("/api/day-type/urlaub-einstellung", headers=self.kopf, json={"verfall": "13-01"})
        self.assertEqual(r.status_code, 400)
        r = self.client.put("/api/day-type/urlaub-einstellung", headers=self.kopf, json={"anspruch": -1})
        self.assertEqual(r.status_code, 400)

    def test_zeitkonto_saldo_ueber_eintraege(self):
        mo, di, mi = date(2028, 9, 4), date(2028, 9, 5), date(2028, 9, 6)
        self._setzen(mo, "arbeit")
        self._setzen(di, "arbeit")
        self._setzen(mi, "schule")
        k = self.kopf
        self.assertEqual(self.client.put(f"/api/day-type/zeitkonto/eintrag/{mo}", headers=k,
                                         json={"art": "arbeit", "von": "07:00", "bis": "17:15"}).status_code, 200)
        self.client.put(f"/api/day-type/zeitkonto/eintrag/{di}", headers=k, json={"art": "ausgleich"})
        self.client.put(f"/api/day-type/zeitkonto/eintrag/{mi}", headers=k, json={"art": "ausgleich"})
        z = self.client.get("/api/day-type/zeitkonto", headers=k).json()
        # Mo +90, Di -480, Mi (Schule) 0.
        self.assertEqual(z["saldo"], 90 - 480)
        self.assertEqual([e["datum"] for e in z["eintraege"]], [mi.isoformat(), di.isoformat(), mo.isoformat()])
        self.assertEqual(self.client.delete(f"/api/day-type/zeitkonto/eintrag/{di}", headers=k).status_code, 204)
        self.assertEqual(self.client.get("/api/day-type/zeitkonto", headers=k).json()["saldo"], 90)

    def test_zeitkonto_lehnt_unsinn_ab(self):
        k = self.kopf
        tag = date(2028, 9, 11)
        self.assertEqual(self.client.put(f"/api/day-type/zeitkonto/eintrag/{tag}", headers=k,
                                         json={"art": "arbeit", "von": "17:00", "bis": "07:00"}).status_code, 400)
        self.assertEqual(self.client.put(f"/api/day-type/zeitkonto/eintrag/{tag}", headers=k,
                                         json={"art": "urlaub"}).status_code, 400)
        self.assertEqual(self.client.put("/api/day-type/zeitkonto/plan", headers=k,
                                         json={"tage": [{"wochentag": 9, "soll": 1}]}).status_code, 400)


class StundenplanTest(unittest.TestCase):
    """Ausfall antippen kuerzt den Schultag; der Tagestyp bleibt Schule."""

    MO = date(2028, 10, 2)  # Montag

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.kopf = {"Authorization": f"Bearer {create_jwt_token()}"}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        # Ausfaelle des vorigen Tests zuruecknehmen.
        for von in ("08:00", "09:45", "11:30"):
            self.client.post("/api/day-type/stundenplan/ausfall", headers=self.kopf,
                             json={"datum": self.MO.isoformat(), "von": von, "ausgefallen": False})

    def _plan(self):
        r = self.client.put("/api/day-type/stundenplan", headers=self.kopf, json={"stunden": {"0": [
            {"fach": "Deutsch", "von": "08:00", "bis": "09:30"},
            {"fach": "Mathe", "von": "09:45", "bis": "11:15"},
            {"fach": "Sport", "von": "11:30", "bis": "13:00"},
        ]}})
        self.assertEqual(r.status_code, 200, r.text)

    def _ha(self):
        return self.client.get("/api/day-type/bereich", headers=self.kopf,
                               params={"start": self.MO.isoformat(), "tage": 1}).json()

    def test_letzte_stunde_faellt_aus_tag_endet_frueher(self):
        self._plan()
        # set-range schaltet nie um (set wuerde einen schon gesetzten Tag leeren).
        self.client.post("/api/day-type/set-range", headers=self.kopf, params={
            "von": self.MO.isoformat(), "bis": self.MO.isoformat(), "type": "schule"})
        r = self.client.post("/api/day-type/stundenplan/ausfall", headers=self.kopf,
                             json={"datum": self.MO.isoformat(), "von": "11:30", "ausgefallen": True})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["zeiten"], {"von": "08:00", "bis": "11:15"})
        self.assertEqual(self._ha()[0]["type"], "schule")
        # Zuruecknehmen stellt das volle Ende wieder her.
        r = self.client.post("/api/day-type/stundenplan/ausfall", headers=self.kopf,
                             json={"datum": self.MO.isoformat(), "von": "11:30", "ausgefallen": False})
        self.assertEqual(r.json()["zeiten"], {"von": "08:00", "bis": "13:00"})

    def test_alles_faellt_aus_tag_bleibt_und_antwort_sagt_es(self):
        self._plan()
        # set-range schaltet nie um (set wuerde einen schon gesetzten Tag leeren).
        self.client.post("/api/day-type/set-range", headers=self.kopf, params={
            "von": self.MO.isoformat(), "bis": self.MO.isoformat(), "type": "schule"})
        for von in ("08:00", "09:45", "11:30"):
            r = self.client.post("/api/day-type/stundenplan/ausfall", headers=self.kopf,
                                 json={"datum": self.MO.isoformat(), "von": von, "ausgefallen": True})
        self.assertTrue(r.json()["alle_ausgefallen"])
        self.assertEqual(self._ha()[0]["type"], "schule")

    def test_unbekannte_stunde_ist_404(self):
        self._plan()
        r = self.client.post("/api/day-type/stundenplan/ausfall", headers=self.kopf,
                             json={"datum": self.MO.isoformat(), "von": "07:00", "ausgefallen": True})
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()
