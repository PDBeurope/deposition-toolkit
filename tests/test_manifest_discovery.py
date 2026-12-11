"""Distinguish dataset containers from structures without losing manifest-only entries."""

from pathlib import Path
import tempfile
import unittest

from deposition_toolkit.stages.common.manifest import discover_structure_dirs, write_manifest


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_failure_manifests_on_containers_do_not_hide_nested_structures(self):
        container = self.root / "dataset"
        structure = container / "model"
        structure.mkdir(parents=True)
        (structure / "model_struc.cif").touch()
        for path in (self.root, container):
            write_manifest(path, {"steps": {"deposition": {"status": "failed"}}})
        self.assertEqual(discover_structure_dirs(self.root), [structure])
        self.assertEqual(discover_structure_dirs(container), [structure])

    def test_manifest_only_leaf_remains_discoverable(self):
        leaf = self.root / "dataset" / "model"
        leaf.mkdir(parents=True)
        write_manifest(leaf, {})
        write_manifest(leaf.parent, {})
        self.assertEqual(discover_structure_dirs(self.root), [leaf])

    def test_parent_with_its_own_structure_files_remains_discoverable(self):
        child = self.root / "child"
        child.mkdir()
        for path in (self.root, child):
            (path / "model_struc.cif").touch()
        self.assertEqual(discover_structure_dirs(self.root), [self.root, child])

    def test_matching_directory_name_is_not_a_structure_file(self):
        (self.root / "empty_struc.cif").mkdir()
        self.assertEqual(discover_structure_dirs(self.root), [])

    def test_results_manifests_do_not_make_a_leaf_into_a_container(self):
        write_manifest(self.root, {})
        results = self.root / "results" / "model"
        results.mkdir(parents=True)
        write_manifest(results, {})
        self.assertEqual(discover_structure_dirs(self.root), [self.root])
