"""Charged restraint components are held for annotator review (PDBE-9115)."""

import csv
import math
import tempfile
import unittest
from pathlib import Path

import gemmi

from deposition_toolkit.stages.ccd_creation.ccd_creator import AtomRow, BondRow
from deposition_toolkit.stages.ccd_creation.charge_review import (
    REVIEW_FIELD,
    ChargeReviewError,
    import_review_sheet,
    neutralize,
    new_entry,
    reconcile_entry,
    write_review_sheet,
)
from deposition_toolkit.stages.common.manifest import load_manifest, set_top_level_fields

try:
    import rdkit  # noqa: F401

    RDKIT_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on local environment
    RDKIT_AVAILABLE = False


def _atom(atom_id, type_symbol, xyz=(0.0, 0.0, 0.0), charge=0, comp_id="HTX"):
    x, y, z = (f"{value:.3f}" for value in xyz)
    return AtomRow(comp_id=comp_id, atom_id=atom_id, type_symbol=type_symbol,
                   ideal_x=x, ideal_y=y, ideal_z=z, partial_charge=None, formal_charge=charge)


def _bond(atom_1, atom_2, bond_type="single", comp_id="HTX"):
    return BondRow(comp_id=comp_id, atom_id_1=atom_1, atom_id_2=atom_2, bond_type=bond_type)


# CH3-NH3+
METHYLAMMONIUM = (
    [
        _atom("C", "C", (0.000, 0.000, 0.000)),
        _atom("N", "N", (1.480, 0.000, 0.000), charge=1),
        _atom("H1", "H", (-0.360, 1.030, 0.000)),
        _atom("H2", "H", (-0.360, -0.510, 0.890)),
        _atom("H3", "H", (-0.360, -0.510, -0.890)),
        _atom("H4", "H", (1.820, -0.960, 0.000)),
        _atom("H5", "H", (1.820, 0.480, 0.830)),
        _atom("H6", "H", (1.820, 0.480, -0.830)),
    ],
    [_bond("C", "N"), _bond("C", "H1"), _bond("C", "H2"), _bond("C", "H3"),
     _bond("N", "H4"), _bond("N", "H5"), _bond("N", "H6")],
)

# CH3-COO-
ACETATE = (
    [
        _atom("C1", "C", (0.000, 0.000, 0.000)),
        _atom("C2", "C", (1.520, 0.000, 0.000)),
        _atom("O1", "O", (2.150, 1.080, 0.000)),
        _atom("O2", "O", (2.150, -1.080, 0.000), charge=-1),
        _atom("H1", "H", (-0.360, 1.030, 0.000)),
        _atom("H2", "H", (-0.360, -0.510, 0.890)),
        _atom("H3", "H", (-0.360, -0.510, -0.890)),
    ],
    [_bond("C1", "C2"), _bond("C2", "O1", "double"), _bond("C2", "O2"),
     _bond("C1", "H1"), _bond("C1", "H2"), _bond("C1", "H3")],
)


class NeutralizeTests(unittest.TestCase):
    def test_protonated_amine_loses_one_hydrogen(self):
        result = neutralize(*METHYLAMMONIUM)
        self.assertEqual(result.removed_atom_ids, ("H6",))
        self.assertNotIn("H6", {atom.atom_id for atom in result.atoms})
        self.assertFalse(any("H6" in (bond.atom_id_1, bond.atom_id_2) for bond in result.bonds))
        self.assertTrue(all(atom.formal_charge == 0 for atom in result.atoms))

    def test_carboxylate_gains_hydrogen_at_tetrahedral_angle(self):
        result = neutralize(*ACETATE)
        added = [atom for atom in result.atoms if atom.atom_id not in {a.atom_id for a in ACETATE[0]}]
        self.assertEqual(len(added), 1)
        hydrogen = added[0]
        self.assertEqual(hydrogen.type_symbol, "H")
        self.assertIn(("O2", hydrogen.atom_id), {(b.atom_id_1, b.atom_id_2) for b in result.bonds})

        def xyz(atom):
            return [float(atom.ideal_x), float(atom.ideal_y), float(atom.ideal_z)]

        o2, c2 = xyz(ACETATE[0][3]), xyz(ACETATE[0][1])
        h = xyz(hydrogen)
        oh = [a - b for a, b in zip(h, o2)]
        oc = [a - b for a, b in zip(c2, o2)]
        self.assertAlmostEqual(math.dist(h, o2), 0.97, places=2)
        cos_angle = sum(a * b for a, b in zip(oh, oc)) / (math.hypot(*oh) * math.hypot(*oc))
        self.assertAlmostEqual(math.degrees(math.acos(cos_angle)), 109.5, delta=0.5)

    def test_adjacent_charge_pair_gains_bond_order(self):
        atoms = [_atom("N1", "N", charge=1), _atom("O1", "O", charge=-1), _atom("C1", "C")]
        bonds = [_bond("N1", "O1"), _bond("N1", "C1")]
        result = neutralize(atoms, bonds)
        self.assertEqual(result.bonds[0].bond_type, "double")
        self.assertEqual(result.removed_atom_ids, ())

    def test_quaternary_ammonium_cannot_be_neutralized(self):
        atoms = [_atom("N", "N", charge=1)] + [_atom(f"C{i}", "C") for i in range(1, 5)]
        bonds = [_bond("N", f"C{i}") for i in range(1, 5)]
        with self.assertRaisesRegex(ChargeReviewError, "permanent charge"):
            neutralize(atoms, bonds)


class ReconcileTests(unittest.TestCase):
    def test_decision_carried_forward_when_restraint_unchanged(self):
        previous = {**new_entry("r.cif", {"N": 1}, "abc"), "decision": "accept", "annotator": "DH"}
        entry, stale = reconcile_entry(previous, new_entry("r.cif", {"N": 1}, "abc"))
        self.assertEqual((entry["decision"], entry["annotator"], stale), ("accept", "DH", False))

    def test_decision_discarded_when_restraint_changed(self):
        previous = {**new_entry("r.cif", {"N": 1}, "abc"), "decision": "accept", "annotator": "DH"}
        entry, stale = reconcile_entry(previous, new_entry("r.cif", {"N": 1}, "xyz"))
        self.assertIsNone(entry["decision"])
        self.assertTrue(stale)

    def test_british_spelling_is_accepted(self):
        previous = {**new_entry("r.cif", {"N": 1}, "abc"), "decision": "Neutralise"}
        entry, _ = reconcile_entry(previous, new_entry("r.cif", {"N": 1}, "abc"))
        self.assertEqual(entry["decision"], "neutralize")

    def test_unknown_decision_is_rejected(self):
        previous = {**new_entry("r.cif", {"N": 1}, "abc"), "decision": "maybe"}
        with self.assertRaises(ChargeReviewError):
            reconcile_entry(previous, new_entry("r.cif", {"N": 1}, "abc"))


class ReviewSheetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.sheet = self.work / "results" / "ccd" / "charge_review.csv"
        for name in ("s1", "s2"):
            structure = self.work / name
            structure.mkdir()
            (structure / "model.cif").write_text("data_x\n_atom_site.id 1\n", encoding="utf-8")
            set_top_level_fields(structure, **{REVIEW_FIELD: {"HTX": new_entry("r.cif", {"N": 1}, "abc")}})

    def tearDown(self):
        self.tmp.cleanup()

    def _fill(self, updates):
        with self.sheet.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        for row in rows:
            row.update(updates.get(row["structure"], {}))
        with self.sheet.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)

    def test_sheet_round_trip_applies_decisions(self):
        self.assertEqual(write_review_sheet(self.work, self.sheet), 2)
        self._fill({"s1": {"decision": "refuse", "annotator": "DH", "note": "odd"}})
        self.assertEqual(import_review_sheet(self.work, self.sheet), 1)
        entry = load_manifest(self.work / "s1")[REVIEW_FIELD]["HTX"]
        self.assertEqual((entry["decision"], entry["annotator"], entry["note"]), ("refuse", "DH", "odd"))
        self.assertIsNone(load_manifest(self.work / "s2")[REVIEW_FIELD]["HTX"]["decision"])

    def test_invalid_sheet_updates_nothing(self):
        write_review_sheet(self.work, self.sheet)
        self._fill({"s1": {"decision": "accept", "annotator": "DH"}, "s2": {"decision": "accept", "annotator": ""}})
        with self.assertRaisesRegex(ChargeReviewError, "annotator is required"):
            import_review_sheet(self.work, self.sheet)
        self.assertIsNone(load_manifest(self.work / "s1")[REVIEW_FIELD]["HTX"]["decision"])

    def test_sheet_removed_when_nothing_pending(self):
        write_review_sheet(self.work, self.sheet)
        for name in ("s1", "s2"):
            entry = {**new_entry("r.cif", {"N": 1}, "abc"), "decision": "accept"}
            set_top_level_fields(self.work / name, **{REVIEW_FIELD: {"HTX": entry}})
        self.assertEqual(write_review_sheet(self.work, self.sheet), 0)
        self.assertFalse(self.sheet.exists())


def _write_restraint(path, comp_id, atoms, bonds):
    lines = [f"data_comp_{comp_id}", "loop_"]
    lines += [f"_chem_comp_atom.{c}" for c in ("comp_id", "atom_id", "type_symbol", "partial_charge", "x", "y", "z")]
    for atom in atoms:
        lines.append(f"{comp_id} {atom.atom_id} {atom.type_symbol} {atom.formal_charge:.3f} "
                     f"{atom.ideal_x} {atom.ideal_y} {atom.ideal_z}")
    lines += ["loop_"] + [f"_chem_comp_bond.{c}" for c in ("comp_id", "atom_id_1", "atom_id_2", "type")]
    lines += [f"{comp_id} {bond.atom_id_1} {bond.atom_id_2} {bond.bond_type}" for bond in bonds]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_model(path, components):
    columns = ("group_PDB", "id", "type_symbol", "label_atom_id", "label_alt_id", "label_comp_id",
               "label_asym_id", "label_entity_id", "label_seq_id", "pdbx_PDB_ins_code", "Cartn_x", "Cartn_y",
               "Cartn_z", "occupancy", "auth_seq_id", "auth_asym_id", "pdbx_PDB_model_num")
    lines = ["data_model", "loop_"] + [f"_atom_site.{c}" for c in columns]
    serial = 0
    for asym, (comp_id, atoms) in zip("BCD", components):
        for atom in atoms:
            if atom.type_symbol == "H":
                continue
            serial += 1
            lines.append(f"HETATM {serial} {atom.type_symbol} {atom.atom_id} . {comp_id} {asym} 2 . ? "
                         f"{atom.ideal_x} {atom.ideal_y} {atom.ideal_z} 1.0 501 A 1")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@unittest.skipUnless(RDKIT_AVAILABLE, "RDKit is not installed")
class BuilderChargeGateTests(unittest.TestCase):
    def setUp(self):
        from deposition_toolkit.stages.ccd_creation.ccd_creator import CcdDirectoryBuilder

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.structure = root / "structure"
        self.output = root / "out"
        self.structure.mkdir()
        neutral_atoms = [_atom("C1", "C", (0, 0, 0), comp_id="NEU"), _atom("O1", "O", (1.43, 0, 0), comp_id="NEU")]
        neutral_bonds = [_bond("C1", "O1", comp_id="NEU")]
        _write_restraint(self.structure / "htx.cif", "HTX", *METHYLAMMONIUM)
        _write_restraint(self.structure / "neu.cif", "NEU", neutral_atoms, neutral_bonds)
        _write_model(self.structure / "model.cif", [("HTX", METHYLAMMONIUM[0]), ("NEU", neutral_atoms)])
        self.builder = CcdDirectoryBuilder(self.structure, self.output)

    def tearDown(self):
        self.tmp.cleanup()

    def _decide(self, decision):
        reviews = load_manifest(self.structure)[REVIEW_FIELD]
        reviews["HTX"].update(decision=decision, annotator="DH")
        set_top_level_fields(self.structure, **{REVIEW_FIELD: reviews})

    def _cif_names(self):
        return sorted(path.name for path in self.output.glob("*.cif"))

    def test_charged_component_holds_whole_structure(self):
        self.assertEqual(self.builder.run(), [])
        self.assertEqual(self.builder.pending_review, ["HTX"])
        self.assertEqual(self._cif_names(), [])
        self.assertTrue((self.output / "HTX__review.png").exists())
        manifest = load_manifest(self.structure)
        self.assertEqual(manifest["ccd_ligands"], [])
        self.assertEqual(manifest[REVIEW_FIELD]["HTX"]["charged_atoms"], {"N": 1})

    def test_accept_keeps_charge_and_records_audit(self):
        self.builder.run()
        self._decide("accept")
        self.builder.run()
        self.assertEqual(self._cif_names(), ["HTX__001.cif", "NEU__001.cif"])
        block = gemmi.cif.read_file(str(self.output / "HTX__001.cif")).sole_block()
        charges = dict(zip(block.find_values("_chem_comp_atom.atom_id"), block.find_values("_chem_comp_atom.charge")))
        self.assertEqual(charges["N"], "1")
        self.assertIn("accepted by DH", block.find_value("_pdbx_chem_comp_audit.details"))

    def test_neutralize_writes_neutral_ccd(self):
        self.builder.run()
        self._decide("neutralize")
        self.builder.run()
        block = gemmi.cif.read_file(str(self.output / "HTX__001.cif")).sole_block()
        atom_ids = list(block.find_values("_chem_comp_atom.atom_id"))
        self.assertNotIn("H6", atom_ids)
        self.assertEqual(set(block.find_values("_chem_comp_atom.charge")), {"0"})
        self.assertFalse(self.builder.pending_review)

    def test_refuse_skips_only_that_component(self):
        self.builder.run()
        self._decide("refuse")
        outputs = self.builder.run()
        self.assertEqual([path.name for path in outputs], ["NEU__001.cif"])
        self.assertEqual(self.builder.manual_components, ["HTX"])
        self.assertEqual(self._cif_names(), ["NEU__001.cif"])
        ligands = load_manifest(self.structure)["ccd_ligands"]
        self.assertEqual([ligand["original_comp_id"] for ligand in ligands], ["NEU"])

    def test_changed_restraint_invalidates_decision(self):
        self.builder.run()
        self._decide("accept")
        with (self.structure / "htx.cif").open("a", encoding="utf-8") as handle:
            handle.write("# regenerated\n")
        self.assertEqual(self.builder.run(), [])
        self.assertEqual(self.builder.pending_review, ["HTX"])
        self.assertIsNone(load_manifest(self.structure)[REVIEW_FIELD]["HTX"]["decision"])

    def test_impossible_neutralization_stays_in_review(self):
        atoms = [_atom("N", "N", charge=1)] + [_atom(f"C{i}", "C", (i, 0, 0)) for i in range(1, 5)]
        _write_restraint(self.structure / "htx.cif", "HTX", atoms, [_bond("N", f"C{i}") for i in range(1, 5)])
        _write_model(self.structure / "model.cif", [("HTX", atoms)])
        (self.structure / "neu.cif").unlink()
        self.builder.run()
        self._decide("neutralize")
        self.assertEqual(self.builder.run(), [])
        entry = load_manifest(self.structure)[REVIEW_FIELD]["HTX"]
        self.assertEqual(entry["decision"], "neutralize")
        self.assertIn("permanent charge", entry["error"])


@unittest.skipUnless(RDKIT_AVAILABLE, "RDKit is not installed")
class CcdCreationCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.charged = self.work / "charged"
        self.neutral = self.work / "neutral"
        neutral_atoms = [_atom("C1", "C", (0, 0, 0), comp_id="NEU"), _atom("O1", "O", (1.43, 0, 0), comp_id="NEU")]
        for structure in (self.charged, self.neutral):
            structure.mkdir()
            _write_restraint(structure / "neu.cif", "NEU", neutral_atoms, [_bond("C1", "O1", comp_id="NEU")])
        _write_restraint(self.charged / "htx.cif", "HTX", *METHYLAMMONIUM)
        _write_model(self.charged / "model_struc.cif", [("HTX", METHYLAMMONIUM[0]), ("NEU", neutral_atoms)])
        _write_model(self.neutral / "model_struc.cif", [("NEU", neutral_atoms)])
        self.sheet = self.work / "results" / "ccd" / "charge_review.csv"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, **options):
        import argparse
        import contextlib
        import io

        from deposition_toolkit.commands import ccd_creation

        args = argparse.Namespace(work_dir=str(self.work), audit_details=None,
                                  only_needs_review=False, charge_decisions=None)
        for key, value in options.items():
            setattr(args, key, value)
        with contextlib.redirect_stdout(io.StringIO()):
            return ccd_creation.run(args)

    def _step(self, structure):
        return load_manifest(structure)["steps"]["ccd_creation"]

    def test_review_sheet_and_targeted_rerun(self):
        self.assertEqual(self._run(), 0)
        self.assertEqual(self._step(self.charged)["status"], "needs review")
        self.assertEqual(self._step(self.neutral)["status"], "done")
        neutral_timestamp = self._step(self.neutral)["timestamp"]

        with self.sheet.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual([(row["structure"], row["comp_id"]) for row in rows], [("charged", "HTX")])
        rows[0].update(decision="refuse", annotator="DH")
        with self.sheet.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)

        self.assertEqual(self._run(only_needs_review=True, charge_decisions=str(self.sheet)), 0)
        step = self._step(self.charged)
        self.assertEqual((step["status"], step["manual_ccd_components"], step["ccd_count"]), ("done", ["HTX"], 1))
        self.assertEqual(self._step(self.neutral)["timestamp"], neutral_timestamp)
        self.assertFalse(self.sheet.exists())


if __name__ == "__main__":
    unittest.main()
