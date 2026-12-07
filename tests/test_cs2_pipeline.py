import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from cs2infoscraper import pipeline as cs2_pipeline
from cs2infoscraper.pipeline import sort_matches_chronologically


class MatchChronologyTests(unittest.TestCase):
    def test_sorts_by_absolute_time_across_timezones(self):
        matches = [
            {"id": "utc-later", "finished_at": "2026-02-28T23:00:00Z"},
            {"id": "offset-earlier", "finished_at": "2026-03-01T00:30:00+02:00"},
        ]

        result = sort_matches_chronologically(matches)

        self.assertEqual([m["id"] for m in result], ["offset-earlier", "utc-later"])

    def test_normalizes_player_stats_and_match_result(self):
        previous_id = cs2_pipeline.STEAM_ID
        cs2_pipeline.STEAM_ID = "player-id"
        try:
            match = {
                "id": "match-id",
                "stats": [
                    {"steam64_id": "other-id", "total_kills": 50},
                    {
                        "steam64_id": "player-id",
                        "initial_team_number": 3,
                        "total_kills": 18,
                        "total_deaths": 12,
                        "total_assists": 7,
                        "rounds_won": 13,
                        "rounds_lost": 5,
                    },
                ],
                "team_scores": [
                    {"team_number": 2, "score": 5},
                    {"team_number": 3, "score": 13},
                ],
            }

            result = cs2_pipeline.normalize_match(match)
        finally:
            cs2_pipeline.STEAM_ID = previous_id

        self.assertEqual(
            {key: result[key] for key in (
                "outcome", "score_a", "score_b", "kills", "deaths",
                "assists", "rounds_won", "rounds_lost")},
            {"outcome": "win", "score_a": 13.0, "score_b": 5.0,
             "kills": 18.0, "deaths": 12.0, "assists": 7.0,
             "rounds_won": 13.0, "rounds_lost": 5.0},
        )

    def test_window_stats_counts_wins_losses_ties_and_assists(self):
        matches = [
            {"outcome": "win", "kills": 10, "deaths": 8, "assists": 4,
             "rating": -0.02, "preaim": None, "reaction_ms": None,
             "acc_head": None, "spray": None},
            {"outcome": "loss", "kills": 7, "deaths": 10, "assists": 2,
             "rating": 0.01, "preaim": None, "reaction_ms": None,
             "acc_head": None, "spray": None},
            {"outcome": "tie", "kills": 5, "deaths": 5, "assists": 1,
             "rating": 0.0, "preaim": None, "reaction_ms": None,
             "acc_head": None, "spray": None},
        ]

        result = cs2_pipeline.window_stats(matches)

        self.assertEqual(
            {key: result[key] for key in ("wins", "losses", "ties", "kills",
                                          "deaths", "assists", "kd_ratio")},
            {"wins": 1, "losses": 1, "ties": 1, "kills": 22,
             "deaths": 23, "assists": 7, "kd_ratio": 22 / 23},
        )
        self.assertAlmostEqual(result["rating"], -0.01 / 3)
        self.assertAlmostEqual(result["leetify_rating_points"], -1 / 3)

    def test_profile_rating_display_preserves_distinct_scales(self):
        self.assertEqual(cs2_pipeline.profile_rating_display("rating.aim", 25), 25)
        self.assertEqual(cs2_pipeline.profile_rating_display("rating.clutch", 0.025), 2.5)

    def test_export_has_raw_rating_and_display_points(self):
        with tempfile.TemporaryDirectory() as directory:
            previous_db_path = cs2_pipeline.DB_PATH
            previous_export_dir = cs2_pipeline.EXPORT_DIR
            cs2_pipeline.DB_PATH = str(Path(directory) / "stats.db")
            cs2_pipeline.EXPORT_DIR = Path(directory) / "export"
            try:
                con = cs2_pipeline.db()
                con.execute(
                    "INSERT INTO lf_match_stats "
                    "(id, finished_at, map, outcome, rating) VALUES (?, ?, ?, ?, ?)",
                    ("rated-match", "2026-01-01T00:00:00Z", "de_mirage", "win", 0.025),
                )
                con.executemany(
                    "INSERT INTO lf_snapshots (ts, name, value) VALUES (?, ?, ?)",
                    [(1, "rating.aim", 25), (1, "rating.clutch", 0.025)],
                )
                con.commit()
                con.close()

                cs2_pipeline.cmd_export()

                with (cs2_pipeline.EXPORT_DIR / "leetify_matches.csv").open(
                        newline="", encoding="utf-8") as file:
                    row = next(csv.DictReader(file))
                with (cs2_pipeline.EXPORT_DIR / "leetify_profile_snapshots.csv").open(
                        newline="", encoding="utf-8") as file:
                    profile = next(csv.DictReader(file))
                bundle = json.loads(
                    (cs2_pipeline.EXPORT_DIR / "analysis_bundle.json").read_text(
                        encoding="utf-8"))
            finally:
                cs2_pipeline.DB_PATH = previous_db_path
                cs2_pipeline.EXPORT_DIR = previous_export_dir

        self.assertEqual(row["rating"], "0.025")
        self.assertEqual(row["leetify_rating_raw"], "0.025")
        self.assertEqual(row["leetify_rating_points"], "2.5")
        self.assertEqual(profile["rating.aim"], "25.0")
        self.assertEqual(profile["rating.clutch"], "0.025")
        self.assertEqual(profile["rating.clutch_points"], "2.5")
        self.assertEqual(
            bundle["analysis"]["leetify"]["ratings_display"]["rating.aim"],
            {"value": 25.0, "unit": "0-100"},
        )
        self.assertEqual(
            bundle["analysis"]["leetify"]["ratings_display"]["rating.clutch"],
            {"value": 2.5, "unit": "LR points"},
        )

    def test_db_migrates_and_backfills_existing_raw_match(self):
        match = {
            "id": "old-match",
            "stats": [{
                "steam64_id": "player-id", "total_kills": 18,
                "total_deaths": 12, "total_assists": 7,
                "rounds_won": 13, "rounds_lost": 5,
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "old.db"
            old_db = sqlite3.connect(db_path)
            old_db.execute(
                "CREATE TABLE lf_match_stats (id TEXT PRIMARY KEY, outcome TEXT, "
                "score_a REAL, score_b REAL, raw TEXT)")
            old_db.execute(
                "INSERT INTO lf_match_stats VALUES (?, ?, ?, ?, ?)",
                ("old-match", None, None, None, json.dumps(match)),
            )
            old_db.commit()
            old_db.close()

            previous_path = cs2_pipeline.DB_PATH
            previous_id = cs2_pipeline.STEAM_ID
            cs2_pipeline.DB_PATH = str(db_path)
            cs2_pipeline.STEAM_ID = "player-id"
            try:
                con = cs2_pipeline.db()
                row = con.execute(
                    "SELECT outcome, score_a, score_b, kills, deaths, assists, "
                    "rounds_won, rounds_lost FROM lf_match_stats WHERE id=?",
                    ("old-match",),
                ).fetchone()
                con.close()
            finally:
                cs2_pipeline.DB_PATH = previous_path
                cs2_pipeline.STEAM_ID = previous_id

        self.assertEqual(row, ("win", 13.0, 5.0, 18.0, 12.0, 7.0, 13.0, 5.0))

    def test_normalizes_match_detail_scales_vs_recent_matches(self):
        previous_id = cs2_pipeline.STEAM_ID
        cs2_pipeline.STEAM_ID = "player-id"
        try:
            detail_match = {
                "id": "detail-id",
                "stats": [{
                    "steam64_id": "player-id",
                    "reaction_time": 0.625,
                    "accuracy_enemy_spotted": 0.2424,
                    "accuracy_head": 0.2,
                    "spray_accuracy": 0.25,
                }],
            }
            recent_match = {
                "id": "recent-id",
                "reaction_time_ms": 625,
                "accuracy_enemy_spotted": 24.24,
                "accuracy_head": 20,
                "spray_accuracy": 25,
            }
            detail_norm = cs2_pipeline.normalize_match(detail_match)
            recent_norm = cs2_pipeline.normalize_match(recent_match)
        finally:
            cs2_pipeline.STEAM_ID = previous_id

        for norm in (detail_norm, recent_norm):
            self.assertAlmostEqual(norm["reaction_ms"], 625.0)
            self.assertAlmostEqual(norm["acc_spotted"], 24.24)
            self.assertAlmostEqual(norm["acc_head"], 20.0)
            self.assertAlmostEqual(norm["spray"], 25.0)

    def test_db_fixes_legacy_unscaled_match_detail_rows(self):
        match = {
            "id": "legacy-scale",
            "stats": [{
                "steam64_id": "player-id",
                "reaction_time": 0.625,
                "accuracy_enemy_spotted": 0.2424,
                "accuracy_head": 0.2,
                "spray_accuracy": 0.25,
            }],
        }
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "legacy.db"
            old_db = sqlite3.connect(db_path)
            old_db.execute(
                "CREATE TABLE lf_match_stats ("
                "id TEXT PRIMARY KEY, finished_at TEXT, map TEXT, outcome TEXT, rating REAL, "
                "preaim REAL, reaction_ms REAL, acc_spotted REAL, acc_head REAL, spray REAL, "
                "data_source TEXT, rank_value TEXT, rank_type TEXT, score_a REAL, score_b REAL, "
                "kills INTEGER, deaths INTEGER, assists INTEGER, rounds_won INTEGER, "
                "rounds_lost INTEGER, raw TEXT)"
            )
            old_db.execute(
                "INSERT INTO lf_match_stats (id, reaction_ms, acc_spotted, acc_head, spray, raw) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("legacy-scale", 0.625, 0.2424, 0.2, 0.25, json.dumps(match)),
            )
            old_db.commit()
            old_db.close()

            previous_path = cs2_pipeline.DB_PATH
            previous_id = cs2_pipeline.STEAM_ID
            cs2_pipeline.DB_PATH = str(db_path)
            cs2_pipeline.STEAM_ID = "player-id"
            try:
                con = cs2_pipeline.db()
                row = con.execute(
                    "SELECT reaction_ms, acc_spotted, acc_head, spray "
                    "FROM lf_match_stats WHERE id=?",
                    ("legacy-scale",),
                ).fetchone()
                con.close()
            finally:
                cs2_pipeline.DB_PATH = previous_path
                cs2_pipeline.STEAM_ID = previous_id

        self.assertAlmostEqual(row[0], 625.0)
        self.assertAlmostEqual(row[1], 24.24)
        self.assertAlmostEqual(row[2], 20.0)
        self.assertAlmostEqual(row[3], 25.0)

    def test_export_sorts_matches_chronologically_across_timezones(self):
        with tempfile.TemporaryDirectory() as directory:
            previous_db_path = cs2_pipeline.DB_PATH
            previous_export_dir = cs2_pipeline.EXPORT_DIR
            cs2_pipeline.DB_PATH = str(Path(directory) / "stats.db")
            cs2_pipeline.EXPORT_DIR = Path(directory) / "export"
            try:
                con = cs2_pipeline.db()
                con.executemany(
                    "INSERT INTO lf_match_stats (id, finished_at) VALUES (?, ?)",
                    [
                        ("utc-later", "2026-02-28T23:00:00Z"),
                        ("offset-earlier", "2026-03-01T00:30:00+02:00"),
                    ],
                )
                con.commit()
                con.close()

                cs2_pipeline.cmd_export()

                with (cs2_pipeline.EXPORT_DIR / "leetify_matches.csv").open(
                        newline="", encoding="utf-8") as file:
                    ids = [row["id"] for row in csv.DictReader(file)]
            finally:
                cs2_pipeline.DB_PATH = previous_db_path
                cs2_pipeline.EXPORT_DIR = previous_export_dir

        self.assertEqual(ids, ["offset-earlier", "utc-later"])


if __name__ == "__main__":
    unittest.main()
