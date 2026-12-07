import unittest
from unittest.mock import patch

import main


class MainEntryPointTests(unittest.TestCase):
    def test_default_command_runs_full_pipeline_and_report(self):
        called = []
        with patch.dict(main.COMMANDS, {"run-report": lambda: called.append("run-report")}):
            main.main([])

        self.assertEqual(called, ["run-report"])

    def test_can_select_offline_report_command(self):
        called = []
        with patch.dict(main.COMMANDS, {"report": lambda: called.append("report")}):
            main.main(["report"])

        self.assertEqual(called, ["report"])

    def test_os_flag_configures_profile_before_full_run(self):
        called = []
        with patch.object(
                main, "configure_profile",
                return_value="76561198000000001") as configure:
            with patch.dict(
                    main.COMMANDS,
                    {"run-report": lambda: called.append("run-report")}):
                main.main(["--os", "perfilsteam"])

        configure.assert_called_once_with("perfilsteam")
        self.assertEqual(called, ["run-report"])


if __name__ == "__main__":
    unittest.main()
