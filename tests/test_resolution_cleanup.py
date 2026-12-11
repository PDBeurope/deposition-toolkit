"""Resolution cleanup uses shared coordinate discovery in both entry points."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from deposition_toolkit.cli import build_parser
from deposition_toolkit.commands import resolution_cleanup as command
from deposition_toolkit.stages.common.manifest import load_manifest
from deposition_toolkit.stages.resolution_cleanup import resolution_cleanup as stage


class ResolutionDiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def coordinate(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("data_model\n_reflns.d_resolution_high 1.2345\n")
        return path

    def test_batch_uses_shared_formats_and_enriched_preference(self):
        self.coordinate("one/sample_struc.cif")
        enriched = self.coordinate("one/sample_enriched_struc.mmcif")
        mmcif = self.coordinate("two/sample_struc.mmcif")
        model = self.coordinate("three/sample_model.cif")
        self.coordinate("two/sample_lig.cif")
        self.coordinate("two/sample_sf.cif")
        self.coordinate("results/copy_struc.cif")
        self.assertEqual(
            stage.ResolutionWorkflow.find_batch_files(self.root),
            sorted([enriched, mmcif, model]),
        )

    def test_process_batch_defaults_to_shared_discovery_without_writing(self):
        coordinate = self.coordinate("sample_model.cif")
        before = coordinate.read_bytes()
        with patch.object(stage.ResolutionWorkflow, "process", wraps=stage.ResolutionWorkflow.process) as process:
            self.assertEqual(
                stage.ResolutionWorkflow.process_batch(self.root, do_round=True, dry_run=True, block_index=0),
                (1, 0),
            )
        self.assertEqual(process.call_args.args, (coordinate,))
        self.assertEqual(coordinate.read_bytes(), before)

    def test_explicit_pattern_keeps_recursive_selection(self):
        self.coordinate("sample_struc.cif")
        custom = self.coordinate("nested/custom.cif")
        (custom.parent / "directory.cif").mkdir()
        self.assertEqual(stage.ResolutionWorkflow.find_batch_files(self.root, "*.cif"),
                         sorted([self.root / "sample_struc.cif", custom]))

    def test_command_uses_shared_discovery_and_records_selected_files(self):
        self.coordinate("sample/raw_struc.cif")
        enriched = self.coordinate("sample/raw_enriched_struc.mmcif")
        model = self.coordinate("other/other_model.cif")
        args = build_parser().parse_args(["resolution-cleanup", str(self.root), "--dry-run"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(command.run(args), 0)
        for coordinate in (enriched, model):
            step = load_manifest(coordinate.parent)["steps"]["resolution_cleanup"]
            self.assertEqual(step["status"], "done")
            self.assertEqual([result["file"] for result in step["files"]],
                             [str(coordinate.relative_to(self.root))])

    def test_yaml_pattern_and_cli_override_are_preserved(self):
        self.coordinate("sample/raw_struc.cif")
        self.coordinate("sample/custom.cif")
        selected = self.coordinate("sample/override.cif")
        config = self.root / "cleanup.yaml"
        config.write_text("coordinate_file_pattern: custom.cif\n")
        self.assertIsNone(stage.BatchConfig().coordinate_file_pattern)
        self.assertEqual(stage.BatchConfig.from_yaml(config).coordinate_file_pattern, "custom.cif")
        args = build_parser().parse_args([
            "resolution-cleanup", str(self.root), "--dry-run", "--config", str(config),
            "--pattern", "override.cif",
        ])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(command.run(args), 0)
        step = load_manifest(selected.parent)["steps"]["resolution_cleanup"]
        self.assertEqual([result["file"] for result in step["files"]], ["sample/override.cif"])

    def test_standalone_confirmation_matches_processed_files(self):
        self.coordinate("sample/raw_struc.cif")
        enriched = self.coordinate("sample/raw_enriched_struc.mmcif")
        with patch("sys.argv", ["resolution_cleanup.py", "-i", str(self.root), "--batch"]), \
                patch.object(stage, "setup_logging"), \
                patch.object(stage, "confirm_overwrite", return_value=True) as confirm, \
                patch.object(stage.ResolutionWorkflow, "process", wraps=stage.ResolutionWorkflow.process) as process:
            self.assertEqual(stage.main(), 0)
        confirm.assert_called_once_with([enriched], assume_yes=False)
        self.assertEqual([call.args[0] for call in process.call_args_list], [enriched])


if __name__ == "__main__":
    unittest.main()
