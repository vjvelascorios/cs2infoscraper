import csv
import json
import tempfile
import unittest
from pathlib import Path

from cs2infoscraper.report import _read_matches, build_report_assets


class ReportAssetTests(unittest.TestCase):
    def test_builds_quarto_source_and_charts_from_exports(self):
        project_dir = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as directory:
            export_dir = Path(directory)
            rows = [
                ["id", "finished_at", "map", "outcome", "rating", "kills",
                 "deaths", "assists", "rounds_won", "rounds_lost"],
                ["1", "2026-01-01T00:00:00Z", "de_mirage", "win", "0.1",
                 "20", "15", "5", "13", "8"],
                ["2", "2026-01-02T00:00:00Z", "de_mirage", "loss", "-0.1",
                 "10", "20", "2", "8", "13"],
                ["3", "2026-01-03T00:00:00Z", "de_mirage", "tie", "0.0",
                 "15", "15", "3", "12", "12"],
            ]
            with (export_dir / "leetify_matches.csv").open(
                    "w", newline="", encoding="utf-8") as file:
                csv.writer(file).writerows(rows)
            (export_dir / "analysis_bundle.json").write_text(json.dumps({
                "analysis": {
                    "matches": {
                        "recent_10": {
                            "n": 3, "wins": 1, "losses": 1, "ties": 1,
                            "winrate_pct": 33.3, "kills": 45, "deaths": 50,
                            "assists": 10, "kd_ratio": 0.9, "rating": 0.0,
                        },
                    },
                    "leetify": {"ratings": {"rating.aim": 25}},
                },
                "validation": [],
            }), encoding="utf-8")

            qmd_path = build_report_assets(
                export_dir, project_dir / "cs2_report_template.qmd")

            self.assertTrue(qmd_path.is_file())
            source = qmd_path.read_text(encoding="utf-8")
            self.assertIn("3 partidas", source)
            self.assertIn("1-1-1 W-L-E", source)
            self.assertIn("LR medio (puntos)", source)
            self.assertIn("25.00/100", source)
            self.assertIn("+0.00 puntos LR", source)
            self.assertNotIn("@@", source)
            for name in ("resultados.png", "kda_promedio.png",
                         "mapas.png", "rating.png"):
                self.assertGreater((qmd_path.parent / "charts" / name).stat().st_size, 0)

    def test_reads_explicit_raw_and_display_rating_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "leetify_matches.csv"
            path.write_text(
                "finished_at,leetify_rating_raw,leetify_rating_points\n"
                "2026-01-01T00:00:00Z,0.025,2.5\n",
                encoding="utf-8",
            )

            row = _read_matches(path)[0]

        self.assertEqual(row["rating"], 0.025)
        self.assertEqual(row["leetify_rating_points"], 2.5)

    def test_builds_report_assets_when_map_has_missing_outcomes(self):
        project_dir = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as directory:
            export_dir = Path(directory)
            rows = [
                ["id", "finished_at", "map", "outcome", "rating", "kills",
                 "deaths", "assists", "rounds_won", "rounds_lost"],
                ["1", "2026-01-01T00:00:00Z", "de_inferno", "", "0.0",
                 "10", "10", "2", "", ""],
                ["2", "2026-01-02T00:00:00Z", "de_inferno", "", "0.0",
                 "12", "11", "3", "", ""],
                ["3", "2026-01-03T00:00:00Z", "de_inferno", "", "0.0",
                 "14", "12", "4", "", ""],
            ]
            with (export_dir / "leetify_matches.csv").open(
                    "w", newline="", encoding="utf-8") as file:
                csv.writer(file).writerows(rows)
            (export_dir / "analysis_bundle.json").write_text(
                json.dumps({"analysis": {}, "validation": []}),
                encoding="utf-8",
            )

            qmd_path = build_report_assets(
                export_dir, project_dir / "cs2_report_template.qmd")

            self.assertTrue(qmd_path.is_file())
            self.assertGreater((qmd_path.parent / "charts" / "mapas.png").stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
