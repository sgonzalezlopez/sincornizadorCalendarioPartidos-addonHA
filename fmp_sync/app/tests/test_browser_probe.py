"""Pruebas offline del prototipo (sin instalar Chromium)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from browser_probe import classify_rows, configured_targets, load_config, ProbeError
from store import Store
import tempfile


class TestBrowserProbe(unittest.TestCase):
    def test_new_database_empty_and_local_config(self):
        with tempfile.TemporaryDirectory() as folder:
            db = str(Path(folder) / "local.db")
            store = Store(db)
            self.assertEqual(store.get_config()["teams"], [])
            with self.assertRaises(ProbeError):
                configured_targets(load_config(db))
            config = store.get_config()
            config["teams"] = [{"name": "Ejemplo A", "leagues": [90001, 90002]},
                               {"name": "Ejemplo B", "leagues": [90001]}]
            store.save_config(config)
            self.assertEqual(configured_targets(load_config(db)),
                             {"90001": ["Ejemplo A", "Ejemplo B"], "90002": ["Ejemplo A"]})
            self.assertEqual(configured_targets(load_config(db), ["90002"]),
                             {"90002": ["Ejemplo A"]})
            with self.assertRaises(ProbeError):
                configured_targets(load_config(db), ["99999"])

    def test_team_exact_and_date(self):
        rows = [["21/12/2026", "18:30", "Club Ficticio Alfa", "Otro"],
                ["22/12/2026", "12:00", "CLUB FICTICIO ALFAA", "Otro"]]
        found, skipped = classify_rows(rows, "CLUB FICTICIO ALFA")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["date"], "2026-12-21")
        self.assertEqual(found[0]["time_candidate"], "18:30")
        self.assertEqual(skipped["other"], 1)

    def test_rest_and_invalid_dates(self):
        rows = [["21/12/2026", "CLUB FICTICIO ALFA", "DESCANSO 1"],
                ["31/02/2026", "CLUB FICTICIO ALFA", "Otro"],
                ["", "CLUB FICTICIO ALFA", "Otro"]]
        found, skipped = classify_rows(rows, "CLUB FICTICIO ALFA")
        self.assertFalse(found)
        self.assertEqual(skipped["rest"], 1)
        self.assertEqual(skipped["missing_date"], 2)

    def test_pending_time(self):
        found, _ = classify_rows([["21/12/2026", "00:00", "CLUB FICTICIO BETA", "Otro"]],
                                 "CLUB FICTICIO BETA")
        self.assertIsNone(found[0]["time_candidate"])

    def test_line_and_accents(self):
        found, _ = classify_rows([["21/12/2026", "9:05", "CLÚB FICTICIO ALFA\nEscudo"]],
                                 "CLUB FICTICIO ALFA")
        self.assertEqual(found[0]["time_candidate"], "09:05")


if __name__ == "__main__":
    unittest.main()
