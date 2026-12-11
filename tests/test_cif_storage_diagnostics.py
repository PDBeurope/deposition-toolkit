"""Diagnostics for inconsistent columns introduced by metadata overrides."""

import tempfile
import unittest
from pathlib import Path

import gemmi

from deposition_toolkit.stages.metadata_enrichment.enrich_cif import (
    CifDataStorage,
    enrich_from_json,
)


class CifStorageDiagnosticsTests(unittest.TestCase):
    def test_reports_all_mismatched_categories_and_preserves_existing_output(self):
        storage = CifDataStorage()
        storage.set_items("_entity", {"id": ["1", "2"], "pdbx_description": ["Protein", "Ligand", "Water"]})
        storage.set_items("_struct_ref", {"id": ["1"], "entity_id": ["1", "2"]})
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.cif"
            output.write_text("existing output")
            with self.assertLogs("enrich", level="ERROR") as logs:
                with self.assertRaises(ValueError) as error:
                    storage.write_to_cif(str(output))
            self.assertEqual(output.read_text(), "existing output")
        message = "\n".join(logs.output)
        for item, rows in (("_entity.id", 2), ("_entity.pdbx_description", 3),
                           ("_struct_ref.id", 1), ("_struct_ref.entity_id", 2)):
            self.assertIn(f"{item}: rows={rows}; values=", message)
            self.assertIn(f"{item}={rows} rows", str(error.exception))
        self.assertIn("['Protein', 'Ligand', 'Water']", message)

    def test_logs_json_row_count_changes_and_scalar_replacements(self):
        storage = CifDataStorage()
        storage.set_items("_entity", {"id": ["1", "2", "3"], "type": ["polymer"] * 3})
        with self.assertLogs("enrich", level="INFO") as logs:
            enrich_from_json(storage, {"_entity": {"id": ["1", "2"], "type": "polymer"}})
        message = "\n".join(logs.output)
        self.assertIn("JSON override _entity.id changes row count from 3 to 2", message)
        self.assertIn("previous=['1', '2', '3']; replacement=['1', '2']", message)
        self.assertIn("JSON override _entity.type changes row count from 3 to 1", message)

    def test_large_value_previews_are_bounded(self):
        storage = CifDataStorage()
        storage.set_items("_entity", {"id": ["1"], "pdbx_description": ["x" * 10000] * 1000})
        with tempfile.TemporaryDirectory() as directory:
            with self.assertLogs("enrich", level="ERROR") as logs:
                with self.assertRaises(ValueError):
                    storage.write_to_cif(str(Path(directory) / "output.cif"))
        message = "\n".join(logs.output)
        self.assertIn("rows=1000", message)
        self.assertIn("...", message)
        self.assertLess(len(message), 2000)

    def test_equal_length_and_empty_columns_still_write(self):
        for values in (["1", "2"], []):
            with self.subTest(values=values), tempfile.TemporaryDirectory() as directory:
                storage = CifDataStorage()
                storage.set_items("_entity", {"id": values, "type": ["polymer"] * len(values)})
                output = Path(directory) / "output.cif"
                storage.write_to_cif(str(output))
                self.assertEqual(len(gemmi.cif.read_file(str(output))), 1)


if __name__ == "__main__":
    unittest.main()
