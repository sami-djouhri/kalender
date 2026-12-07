"""Umbau `lernziele`: `pruefung` darf leer sein (2026-11-25).

SQLite hebt NOT NULL nicht per ALTER auf, `_migrate_lernziel_termin_offen` legt die
Tabelle neu an und kopiert um. Geprueft wird gegen eine Tabelle im alten Schema,
in einem eigenen Prozess (Grund siehe test_migration_alt.py): Bestand bleibt,
`pruefung` ist danach nullable, ein zweiter Lauf aendert nichts.
"""

import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

DB = "/tmp/kalender-unittest-lernziel-umbau.db"
_WURZEL = Path(__file__).resolve().parents[1]

_ALT = """
CREATE TABLE lernziele (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    titel VARCHAR(200) NOT NULL,
    pruefung DATE NOT NULL,
    stunden_bedarf FLOAT NOT NULL,
    stunden_vorher FLOAT NOT NULL,
    habit_id VARCHAR(36),
    serien TEXT NOT NULL,
    termin_id VARCHAR(36),
    erledigt BOOLEAN NOT NULL,
    owner_sub VARCHAR(128) DEFAULT 'owner' NOT NULL,
    created_at DATETIME NOT NULL
);
CREATE INDEX ix_lernziele_owner_sub ON lernziele (owner_sub);
INSERT INTO lernziele VALUES ('z1', 'A+ Core 1', '2027-02-26', 50, 0, 'h1', '["s1"]', 't1', 0, 'sub-a', '2026-11-08 17:00:00');
"""

_LAUF = """
from backend.main import _migrate_lernziel_termin_offen
_migrate_lernziel_termin_offen()
_migrate_lernziel_termin_offen()
"""


class LernzielUmbauTest(unittest.TestCase):
    def setUp(self):
        if os.path.exists(DB):
            os.remove(DB)
        with sqlite3.connect(DB) as c:
            c.executescript(_ALT)

    def tearDown(self):
        if os.path.exists(DB):
            os.remove(DB)

    def test_umbau_behaelt_bestand_und_erlaubt_leeren_termin(self):
        umgebung = {**os.environ, "DATABASE_URL": f"sqlite:///{DB}"}
        lauf = subprocess.run([sys.executable, "-c", _LAUF], cwd=str(_WURZEL), env=umgebung,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(lauf.returncode, 0, lauf.stderr)
        with sqlite3.connect(DB) as c:
            spalten = {r[1]: r[3] for r in c.execute("PRAGMA table_info(lernziele)")}
            self.assertEqual(spalten["pruefung"], 0)
            for neu in ("wochen_stunden", "erinnerung_id", "ergebnis"):
                self.assertIn(neu, spalten)
            zeile = c.execute("SELECT id, titel, pruefung, serien, termin_id, owner_sub FROM lernziele").fetchall()
            self.assertEqual(zeile, [("z1", "A+ Core 1", "2027-02-26", '["s1"]', "t1", "sub-a")])
            indizes = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='lernziele'")}
            self.assertIn("ix_lernziele_owner_sub", indizes)
            self.assertFalse(c.execute("SELECT name FROM sqlite_master WHERE name='lernziele_alt'").fetchall())
            c.execute("INSERT INTO lernziele (id, titel, pruefung, stunden_bedarf, stunden_vorher, serien, erledigt, owner_sub,"
                      " created_at) VALUES ('z2', 'Praxis', NULL, 10, 0, '[]', 0, 'sub-a', '2026-11-25 18:00:00')")


if __name__ == "__main__":
    unittest.main()
