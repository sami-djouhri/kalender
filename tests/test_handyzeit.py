"""Bildschirmzeit vom Handy und die Ist-Bloecke (`backend/handyzeit.py`).

Was hier geprueft wird und warum gerade das:

* **Die Quelle ist fest `handy`**, auch wenn die App etwas anderes schickt. Sonst
  koennte die angemeldete App als `schach` oder `lernstufe` schreiben, also an
  den Melder-Token vorbei.
* **Ein noch laufender Abschnitt wird verlaengert, nicht verdoppelt**, ueber
  `extern_id`. Die App schickt ihn bei jedem Abgleich erneut.
* **Eine Kennung ist Paketname, Kategorie oder `homelab`.** Freier Text (ein
  Fenstertitel, ein Videoname) wird abgelehnt statt gespeichert.
* **Die Ist-Bloecke sind zugeschnitten wie die Bilanz** und tragen die
  Gewohnheit, wenn eine Quelle zugeordnet ist.
* **Zwei Quellen eines Ziels zaehlen dieselbe Stunde einmal.**
"""

import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-handyzeit.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from fastapi.testclient import TestClient

from backend import handyzeit
from backend.database import Base, SessionLocal, engine
from backend.main import app, create_jwt_token
from backend.models import Habit, HabitQuelle, ZeitIst
from backend.wochenbilanz import gemessene_minuten


def _iso(dt: datetime) -> str:
    return dt.replace(second=0, microsecond=0).isoformat()


class HandyzeitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        cls.client = TestClient(app)
        cls.client.__enter__()
        cls.auth = {"Authorization": f"Bearer {create_jwt_token()}"}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        Base.metadata.drop_all(bind=engine)

    def setUp(self):
        with SessionLocal() as db:
            for modell in (ZeitIst, HabitQuelle, Habit):
                db.query(modell).delete()
            db.commit()
        # Fester Nachmittag, damit kein Abschnitt ueber Mitternacht faellt.
        self.jetzt = datetime.now().replace(hour=18, minute=0, second=0, microsecond=0)
        uhr = mock.patch.object(handyzeit, "_jetzt", return_value=self.jetzt)
        uhr.start()
        self.addCleanup(uhr.stop)

    def _eintrag(self, kennung, von_min, bis_min, **mehr):
        """Ein Abschnitt `von_min` bis `bis_min` Minuten vor jetzt."""
        start = self.jetzt - timedelta(minutes=von_min)
        return {
            "taetigkeit": kennung,
            "start": _iso(start),
            "ende": _iso(self.jetzt - timedelta(minutes=bis_min)),
            "extern_id": f"{kennung}@{_iso(start)}",
            **mehr,
        }

    def _senden(self, *eintraege):
        return self.client.post("/api/zeit/handy", json={"eintraege": list(eintraege)},
                                headers=self.auth)

    def _ist(self):
        tag = self.jetzt.date().isoformat()
        antwort = self.client.get(f"/api/zeit/ist?von={tag}&bis={tag}", headers=self.auth)
        self.assertEqual(antwort.status_code, 200, antwort.text)
        return antwort.json()["bloecke"]

    def _habit(self, name, *quellen):
        with SessionLocal() as db:
            habit = Habit(name=name, category="lernen", target_hours_per_week=2)
            db.add(habit)
            db.flush()
            for dienst, kennung in quellen:
                db.add(HabitQuelle(habit_id=habit.id, dienst=dienst, kennung=kennung))
            db.commit()
            return habit.id

    def _bilanz(self, habit_id):
        with SessionLocal() as db:
            habit = db.get(Habit, habit_id)
            tag = self.jetzt.date()
            return gemessene_minuten(db, habit, tag - timedelta(days=tag.weekday()))

    # ── Eingang ─────────────────────────────────────────────────────────

    def test_quelle_ist_fest_handy_auch_wenn_die_app_etwas_anderes_schickt(self):
        antwort = self._senden(self._eintrag("com.google.android.youtube", 60, 20,
                                             titel="YouTube", quelle="schach",
                                             bestaetigt="manuell"))
        self.assertEqual(antwort.status_code, 200, antwort.text)
        self.assertEqual(antwort.json()["aufgenommen"], 1)
        with SessionLocal() as db:
            zeile = db.query(ZeitIst).one()
            self.assertEqual(zeile.quelle, "handy")
            self.assertEqual(zeile.bestaetigt, "automatisch")
            self.assertEqual(zeile.art, "handy")
            self.assertEqual(zeile.titel, "YouTube")

    def test_laufender_abschnitt_wird_verlaengert_nicht_verdoppelt(self):
        erst = self._eintrag("com.duolingo", 30, 10)
        self._senden(erst)
        spaeter = dict(erst, ende=_iso(self.jetzt))
        antwort = self._senden(spaeter).json()
        self.assertEqual((antwort["aufgenommen"], antwort["aktualisiert"]), (0, 1))
        with SessionLocal() as db:
            zeile = db.query(ZeitIst).one()
            self.assertEqual(zeile.end.replace(tzinfo=None), self.jetzt)

    def test_dieselbe_kennung_zweimal_im_stapel_gibt_keinen_500(self):
        erst = self._eintrag("com.duolingo", 30, 10)
        spaeter = dict(erst, ende=_iso(self.jetzt))
        antwort = self._senden(erst, spaeter)
        self.assertEqual(antwort.status_code, 200, antwort.text)
        self.assertEqual((antwort.json()["aufgenommen"], antwort.json()["aktualisiert"]), (1, 1))
        with SessionLocal() as db:
            zeile = db.query(ZeitIst).one()
            self.assertEqual(zeile.end.replace(tzinfo=None), self.jetzt)

    def test_freier_text_als_kennung_wird_abgelehnt_der_rest_geschrieben(self):
        antwort = self._senden(
            self._eintrag("Ein Videotitel mit Leerzeichen", 60, 30),
            self._eintrag("kategorie:video", 60, 30),
            self._eintrag("homelab", 25, 5),
        ).json()
        self.assertEqual(antwort["aufgenommen"], 2)
        self.assertEqual(antwort["abgelehnt"], 1)
        self.assertEqual(antwort["fehler"][0]["index"], 0)

    def test_zukunft_und_zu_alt_werden_abgelehnt(self):
        zukunft = self._eintrag("com.duolingo", 10, -60)
        alt = self._eintrag("com.duolingo", 60 * 24 * 20, 60 * 24 * 20 - 30)
        antwort = self._senden(zukunft, alt).json()
        self.assertEqual((antwort["aufgenommen"], antwort["abgelehnt"]), (0, 2))

    def test_umbenennen_im_fenster_ersetzt_statt_zu_verdoppeln(self):
        """Erst als Kategorie gemeldet, dann benannt: dieselbe Stunde zaehlt einmal."""
        fenster = {"fenster_von": _iso(self.jetzt - timedelta(hours=3)), "fenster_bis": _iso(self.jetzt)}
        alt = self._eintrag("kategorie:video", 90, 30, titel="Video-Apps")
        self.client.post("/api/zeit/handy", json={"eintraege": [alt], **fenster}, headers=self.auth)
        neu = self._eintrag("com.google.android.youtube", 90, 30, titel="YouTube")
        antwort = self.client.post("/api/zeit/handy", json={"eintraege": [neu], **fenster},
                                   headers=self.auth).json()
        self.assertEqual(antwort["entfernt"], 1)
        bloecke = self._ist()
        self.assertEqual([[a["titel"] for a in b["anteile"]] for b in bloecke], [["YouTube"]])
        self.assertEqual(bloecke[0]["minuten"], 60)

    def _fenster(self, *eintraege, stunden=3):
        fenster = {"fenster_von": _iso(self.jetzt - timedelta(hours=stunden)), "fenster_bis": _iso(self.jetzt)}
        return self.client.post("/api/zeit/handy", json={"eintraege": list(eintraege), **fenster},
                                headers=self.auth).json()

    def test_eine_abgelehnte_zeile_loescht_ihren_bisherigen_stand_nicht(self):
        """Fenster mit einer ungueltigen Zeile: nur hinzufuegen, nichts entfernen."""
        video = self._eintrag("kategorie:video", 90, 60)
        lernen = self._eintrag("com.duolingo", 50, 30)
        self._fenster(video, lernen)
        kaputt = dict(lernen, art="quatsch")
        antwort = self._fenster(video, kaputt)
        self.assertEqual(antwort["abgelehnt"], 1)
        self.assertEqual(antwort["entfernt"], 0)
        self.assertIs(antwort["ersetzt"], False)
        with SessionLocal() as db:
            kennungen = sorted(z.extern_id for z in db.query(ZeitIst).all())
        self.assertEqual(kennungen, sorted([video["extern_id"], lernen["extern_id"]]))

    def test_ganz_ungueltiger_stapel_leert_das_fenster_nicht(self):
        self._fenster(self._eintrag("kategorie:video", 90, 60), self._eintrag("com.duolingo", 50, 30))
        antwort = self._fenster(self._eintrag("Freier Text", 90, 60), self._eintrag("noch einer", 50, 30))
        self.assertEqual((antwort["aufgenommen"], antwort["abgelehnt"]), (0, 2))
        self.assertEqual(antwort["entfernt"], 0)
        self.assertIs(antwort["ersetzt"], False)
        with SessionLocal() as db:
            self.assertEqual(db.query(ZeitIst).count(), 2)

    def test_gueltiges_leeres_fenster_ersetzt_weiter(self):
        self._fenster(self._eintrag("kategorie:video", 90, 60))
        antwort = self._fenster()
        self.assertIs(antwort["ersetzt"], True)
        self.assertEqual(antwort["entfernt"], 1)
        with SessionLocal() as db:
            self.assertEqual(db.query(ZeitIst).count(), 0)

    def test_ohne_fenster_wird_nicht_ersetzt(self):
        self.assertIs(self._senden(self._eintrag("kategorie:video", 90, 60)).json()["ersetzt"], False)

    def test_ohne_fenster_bleibt_altes_stehen_und_ausserhalb_wird_nichts_entfernt(self):
        frueh = self._eintrag("kategorie:video", 300, 260)
        self._senden(frueh)
        fenster = {"fenster_von": _iso(self.jetzt - timedelta(hours=2)), "fenster_bis": _iso(self.jetzt)}
        antwort = self.client.post("/api/zeit/handy", json={"eintraege": [], **fenster},
                                   headers=self.auth).json()
        self.assertEqual(antwort["entfernt"], 0)
        with SessionLocal() as db:
            self.assertEqual(db.query(ZeitIst).count(), 1)

    def test_unbekannte_art_wird_abgelehnt(self):
        antwort = self._senden(self._eintrag("com.duolingo", 30, 10, art="quatsch")).json()
        self.assertEqual(antwort["abgelehnt"], 1)

    def test_ohne_anmeldung_kein_zugang(self):
        antwort = self.client.post("/api/zeit/handy", json={"eintraege": []})
        self.assertIn(antwort.status_code, (401, 403))

    # ── Ist-Bloecke ─────────────────────────────────────────────────────

    def test_ist_bloecke_verbinden_kurze_luecken_und_verwerfen_blicke(self):
        self._senden(
            # Zwei Abschnitte YouTube mit 5 min Luecke: ein Block von 40 min.
            self._eintrag("com.google.android.youtube", 90, 70, titel="YouTube"),
            self._eintrag("com.google.android.youtube", 65, 50, titel="YouTube"),
            # Drei Minuten Video-App ohne Namen: kein Block.
            self._eintrag("kategorie:video", 30, 27),
        )
        bloecke = self._ist()
        self.assertEqual(len(bloecke), 1)
        self.assertEqual(bloecke[0]["spur"], "handy")
        self.assertEqual(bloecke[0]["titel"], "Handy")
        self.assertEqual(bloecke[0]["anteile"][0]["titel"], "YouTube")
        # 35 und nicht 40: die fuenf Minuten dazwischen war der Bildschirm aus.
        self.assertEqual(bloecke[0]["minuten"], 35)
        self.assertEqual(bloecke[0]["art_name"], "Handy")

    def test_app_wechsel_ist_ein_handy_block_ohne_ueberlappung(self):
        """Owner 04.12.: am Handy wird staendig gewechselt, in der Woche zaehlt nur
        „Handy". Vorher: drei Streifen, die sich nach dem Ueberbruecken ueberdeckten."""
        self._senden(
            self._eintrag("kategorie:video", 60, 45, titel="Video"),
            self._eintrag("kategorie:social", 45, 40, titel="Social"),
            self._eintrag("kategorie:video", 40, 25, titel="Video"),
            self._eintrag("kategorie:social", 25, 20, titel="Social"),
        )
        bloecke = self._ist()
        self.assertEqual(len(bloecke), 1)
        self.assertEqual(bloecke[0]["minuten"], 40)
        self.assertEqual([a["titel"] for a in bloecke[0]["anteile"]], ["Video", "Social"])
        self.assertEqual([a["minuten"] for a in bloecke[0]["anteile"]], [30, 10])
        self.assertIsNone(bloecke[0]["habit_id"])

    def test_melder_und_handy_liegen_in_getrennten_spuren(self):
        """YouTube am Handy waehrend eines Spiels am Laptop ist kein Widerspruch."""
        self._senden(self._eintrag("kategorie:video", 60, 20, titel="Video"))
        with SessionLocal() as db:
            db.add(ZeitIst(
                date=self.jetzt.date(), start=self.jetzt - timedelta(minutes=60),
                end=self.jetzt - timedelta(minutes=10), art="spiel", quelle="laptop",
                extern_id="spiel-1", taetigkeit="Minecraft", bestaetigt="automatisch",
            ))
            db.commit()
        spuren = {b["spur"]: b for b in self._ist()}
        self.assertEqual(set(spuren), {"handy", "taetigkeit"})
        self.assertEqual(spuren["taetigkeit"]["minuten"], 50)
        self.assertEqual(spuren["handy"]["minuten"], 40)

    def test_fremde_app_in_der_luecke_zaehlt_nicht_aufs_ziel(self):
        """Zwei Minuten Duolingo, zehn Minuten etwas anderes, zwei Minuten Duolingo
        sind vier Minuten Sprachen und nicht vierzehn."""
        habit_id = self._habit("Sprachen", ("handy", "com.duolingo"))
        self._senden(
            self._eintrag("com.duolingo", 30, 28, titel="Duolingo", art="lernen", genau=True),
            self._eintrag("kategorie:social", 28, 18, titel="Social"),
            self._eintrag("com.duolingo", 18, 16, titel="Duolingo", art="lernen", genau=True),
        )
        self.assertEqual(self._bilanz(habit_id)["minuten"], 4)
        block = self._ist()[0]
        # Social fuellt den Block ueberwiegend: er traegt das Ziel nicht.
        self.assertIsNone(block["habit_id"])

    def test_genaue_gewohnheits_app_zaehlt_ab_einer_minute_und_traegt_das_ziel(self):
        habit_id = self._habit("Sprachen", ("handy", "com.duolingo"))
        self._senden(self._eintrag("com.duolingo", 20, 15, titel="Duolingo",
                                   art="lernen", genau=True))
        bloecke = self._ist()
        self.assertEqual(len(bloecke), 1)
        self.assertEqual(bloecke[0]["habit_name"], "Sprachen")
        self.assertEqual(bloecke[0]["anteile"][0]["habit_name"], "Sprachen")
        self.assertEqual(bloecke[0]["habit_id"], habit_id)
        self.assertEqual(self._bilanz(habit_id)["minuten"], 5)

    def test_zwei_quellen_eines_ziels_zaehlen_dieselbe_stunde_einmal(self):
        habit_id = self._habit("Schach", ("handy", "de.saganta.schach"), ("schach", ""))
        self._senden(self._eintrag("de.saganta.schach", 60, 0, genau=True))
        with SessionLocal() as db:
            db.add(ZeitIst(
                date=self.jetzt.date(), start=self.jetzt - timedelta(minutes=60),
                end=self.jetzt - timedelta(minutes=10), art="spiel", quelle="schach",
                extern_id="partie-1#0", taetigkeit="", bestaetigt="automatisch", genau=True,
            ))
            db.commit()
        self.assertEqual(self._bilanz(habit_id)["minuten"], 60)

    def test_ist_zeitraum_ist_begrenzt(self):
        antwort = self.client.get("/api/zeit/ist?von=2026-01-01&bis=2026-06-01", headers=self.auth)
        self.assertEqual(antwort.status_code, 400)


if __name__ == "__main__":
    unittest.main()
