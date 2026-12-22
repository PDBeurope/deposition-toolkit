"""Dedicated CVS commit logs and per-CCD result CSVs for ccd-finalise."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deposition_toolkit.stages.ccd_creation.finalise_step import commit_ccds_to_cvs, finalize_ccds


class CcdCommitLoggingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(commit_ccds_to_cvs.reset_logging)
        self.root = Path(temp.name).resolve()
        self.ccd_folder = self.root / "new_ccds"
        self.cvs_root = self.root / "ligand-dict-v3"
        self.output_dir = self.root / "final"
        self.ccd_folder.mkdir()
        self.cvs_root.mkdir()
        self.output_dir.mkdir()
        (self.ccd_folder / "AB1.cif").write_text("data_AB1\n", encoding="utf-8")
        (self.ccd_folder / "XY2.cif").write_text("data_XY2\n", encoding="utf-8")

    def test_dry_run_writes_commit_log_and_results_csv(self):
        log_file = self.output_dir / "ccd_commit.log"
        results_csv = self.output_dir / "ccd_commit_results.csv"

        exit_code = commit_ccds_to_cvs.main(
            [
                "--ccd_folder",
                str(self.ccd_folder),
                "--commit_message",
                "test commit",
                "--cvs_path",
                str(self.cvs_root),
                "--dry-run",
                "--log-file",
                str(log_file),
                "--results-csv",
                str(results_csv),
            ]
        )

        self.assertEqual(exit_code, 0)
        self.assertTrue(log_file.is_file())
        log_text = log_file.read_text(encoding="utf-8")
        self.assertIn("CVS commit log:", log_text)
        self.assertIn("Processing AB1:", log_text)
        self.assertIn("Processing XY2:", log_text)
        self.assertIn("[DRY RUN] would cvs commit", log_text)
        self.assertIn("Complete: total=2 failed=0", log_text)

        with results_csv.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual({row["ccd_id"] for row in rows}, {"AB1", "XY2"})
        self.assertTrue(all(row["status"] == "would_commit" for row in rows))
        self.assertTrue(all(row["error"] == "" for row in rows))

    def test_run_cvs_commit_passes_log_paths_and_mirrors_helper_output(self):
        command_holder: dict[str, list[str]] = {}

        class FakeResult:
            returncode = 0
            stdout = "INFO:Committed AB1\n"

        def fake_run(command, check=False, stdout=None, stderr=None, text=None):
            command_holder["command"] = [str(part) for part in command]
            return FakeResult()

        with patch.object(finalize_ccds.subprocess, "run", side_effect=fake_run):
            with self.assertLogs("ccd_finalizer", level="INFO") as captured:
                finalize_ccds.run_cvs_commit(
                    folder=self.ccd_folder,
                    commit_message="allocate and commit",
                    mode="dry-run",
                    cvs_path=str(self.cvs_root),
                    output_dir=self.output_dir,
                )

        command = command_holder["command"]
        self.assertIn("--log-file", command)
        self.assertIn(str(self.output_dir / "ccd_commit.log"), command)
        self.assertIn("--results-csv", command)
        self.assertIn(str(self.output_dir / "ccd_commit_results.csv"), command)
        self.assertIn("--dry-run", command)
        joined = "\n".join(captured.output)
        self.assertIn("CVS helper output:", joined)
        self.assertIn("Committed AB1", joined)


if __name__ == "__main__":
    unittest.main()
