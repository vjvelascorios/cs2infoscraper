import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cs2infoscraper import pipeline


class SteamProfileTests(unittest.TestCase):
    def test_parses_steamid_vanity_and_public_urls(self):
        steam_id = "76561198000000001"

        self.assertEqual(pipeline.parse_steam_profile(steam_id), (steam_id, None))
        self.assertEqual(pipeline.parse_steam_profile("perfilsteam"), (None, "perfilsteam"))
        self.assertEqual(
            pipeline.parse_steam_profile(
                "https://steamcommunity.com/id/perfilsteam/"),
            (None, "perfilsteam"),
        )
        self.assertEqual(
            pipeline.parse_steam_profile(
                f"https://steamcommunity.com/profiles/{steam_id}/"),
            (steam_id, None),
        )

    def test_profile_override_uses_isolated_paths_and_resolves_vanity(self):
        steam_id = "76561198000000002"
        previous = {
            name: getattr(pipeline, name)
            for name in ("STEAM_ID", "VANITY", "STEAM_KEY", "DB_PATH",
                         "EXPORT_DIR", "DEFAULT_DB_PATH", "DEFAULT_EXPORT_DIR")
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pipeline.STEAM_KEY = "test-key"
            pipeline.DEFAULT_DB_PATH = str(root / "cs2_stats.db")
            pipeline.DEFAULT_EXPORT_DIR = root / "export"
            try:
                with patch.object(
                    pipeline, "http_json",
                    return_value=(200, {
                        "response": {"success": 1, "steamid": steam_id},
                    }, ""),
                ) as request:
                    result = pipeline.configure_profile("perfilsteam")
                    configured_db = pipeline.DB_PATH
                    configured_export = pipeline.EXPORT_DIR
            finally:
                for name, value in previous.items():
                    setattr(pipeline, name, value)

        self.assertEqual(result, steam_id)
        request.assert_called_once_with(
            "https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/",
            {"key": "test-key", "vanityurl": "perfilsteam"},
        )
        self.assertEqual(configured_db, str(root / f"cs2_stats_{steam_id}.db"))
        self.assertEqual(configured_export, root / "export" / "profiles" / steam_id)

    def test_resolve_steamid_requires_id_or_vanity_when_unset(self):
        previous = (pipeline.STEAM_ID, pipeline.VANITY)
        pipeline.STEAM_ID = ""
        pipeline.VANITY = ""
        try:
            with self.assertRaises(SystemExit) as ctx:
                pipeline.resolve_steamid()
        finally:
            pipeline.STEAM_ID, pipeline.VANITY = previous

        self.assertIn("STEAM_ID", str(ctx.exception))
