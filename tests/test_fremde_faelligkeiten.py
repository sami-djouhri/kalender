"""Faellige Aufgaben aus dem Aufgaben-Dienst in Vorschlaegen und Uebersicht (2026-12-13).

Anlass: `suggestions._todo_suggestions` und `dashboard.build_dashboard_data` lasen
die Todo-Tabelle des Kalenders, die seit dem Umzug der Aufgaben (03.11.) leer
ist. Der Kalender schlug deshalb nie eine faellige Aufgabe vor.
"""

import os
import unittest
from datetime import date, timedelta

os.environ['DATABASE_URL'] = 'sqlite:////tmp/kalender-unittest-faelligkeit.db'
os.environ['KALENDER_PASSWORD'] = 'test-password'
os.environ['SECRET_KEY'] = 'test-secret'

from backend.database import Base, engine, get_db
import backend.tenant  # noqa: F401
from backend import fremde_belegungen, suggestions
from backend.dashboard import build_dashboard_data
from backend.models import Calendar, FremdeFaelligkeit
from backend.system_calendars import (DAYTYPE_CALENDARS, FEIERTAG_CALENDAR_ID, TERMINE_CAL_ID,
                                      WEGE_CALENDAR_ID)
from backend.tenant import STRICT_TENANT_MODELS

HEUTE = date.today()


class FremdeFaelligkeitenTest(unittest.TestCase):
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
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    def _melden(self, eintraege):
        return fremde_belegungen.faelligkeiten_abgleichen(self.db, "aufgaben", eintraege)

    def _drei(self):
        return [
            {"id": "alt", "titel": "Steuer", "faellig": HEUTE - timedelta(days=2), "prioritaet": "hoch"},
            {"id": "heute", "titel": "Paket", "faellig": HEUTE, "energie": "niedrig", "dauer_min": 10},
            {"id": "spaeter", "titel": "Reifen", "faellig": HEUTE + timedelta(days=4)},
        ]

    def test_strict_mandant(self):
        self.assertIn(FremdeFaelligkeit, STRICT_TENANT_MODELS)

    def test_ganze_liste_ersetzt_den_bestand(self):
        self.assertEqual(self._melden(self._drei()), {"neu": 3, "geaendert": 0, "entfernt": 0})
        self.assertEqual(self._melden(self._drei()), {"neu": 0, "geaendert": 0, "entfernt": 0})
        zwei = self._drei()[:2]
        zwei[1]["titel"] = "Paket abholen"
        self.assertEqual(self._melden(zwei), {"neu": 0, "geaendert": 1, "entfernt": 1})
        self.assertEqual(self._melden([]), {"neu": 0, "geaendert": 0, "entfernt": 2})

    def test_unbekannte_quelle_und_werte(self):
        with self.assertRaises(fremde_belegungen.AbgleichFehler):
            fremde_belegungen.faelligkeiten_abgleichen(self.db, "fremd", [])
        self._melden([{"id": "x", "faellig": HEUTE.isoformat(), "prioritaet": "dringend", "energie": "?"}])
        z = self.db.query(FremdeFaelligkeit).one()
        self.assertEqual((z.prioritaet, z.energie, z.faellig), ("mittel", "mittel", HEUTE))

    def test_wiedervorlage_haelt_zurueck(self):
        self._melden([{"id": "w", "titel": "Warten", "faellig": HEUTE - timedelta(days=1),
                       "ab": HEUTE + timedelta(days=1)}])
        self.assertEqual(fremde_belegungen.faellige(self.db, HEUTE), [])
        self.assertEqual(len(fremde_belegungen.faellige(self.db, HEUTE + timedelta(days=1))), 1)

    def test_vorschlaege_nennen_faellige_aufgaben(self):
        self._melden(self._drei())
        out = suggestions._todo_suggestions(self.db, HEUTE, {})
        self.assertEqual([s["id"] for s in out], ["aufgabe:alt", "aufgabe:heute"])
        self.assertEqual(out[0]["action"], {"type": "aufgabe", "aufgabe_id": "alt"})
        self.assertIn("überfällig", out[0]["subtitle"])
        self.assertEqual((out[1]["energy"], out[1]["duration_min"]), ("niedrig", 10))
        self.assertGreater(out[0]["score"], 72.0)  # hoch zaehlt mit

    def test_uebersicht_zeigt_faellige_aufgaben(self):
        self._melden(self._drei())
        todos = build_dashboard_data(self.db)["todos"]
        self.assertEqual([t["id"] for t in todos["overdue"]], ["alt"])
        self.assertEqual([t["id"] for t in todos["today"]], ["heute"])
        self.assertEqual(todos["total_open"], 2)
        self.assertEqual(todos["overdue"][0]["quelle"], "aufgaben")
        self.assertEqual([t["id"] for t in todos["important"]], ["alt"])


if __name__ == "__main__":
    unittest.main()
