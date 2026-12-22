"""Formal charges from restraint files reach RDKit and the generated CCD."""

import unittest
from types import SimpleNamespace

from deposition_toolkit.stages.ccd_creation.ccd_creator import (
    AtomRow,
    BondRow,
    CifProcessingError,
    _build_chem_comp_atom_rows,
    _formal_charge,
)

try:
    from deposition_toolkit.stages.ccd_creation.rdkit_ligand import analyze_ligand

    RDKIT_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on local environment
    RDKIT_AVAILABLE = False


def _atom(atom_id: str, type_symbol: str, formal_charge: int = 0) -> AtomRow:
    return AtomRow(
        comp_id="HTX",
        atom_id=atom_id,
        type_symbol=type_symbol,
        ideal_x="0",
        ideal_y="0",
        ideal_z="0",
        partial_charge=None,
        formal_charge=formal_charge,
    )


def _bond(atom_1: str, atom_2: str, bond_type: str = "single") -> BondRow:
    return BondRow(comp_id="HTX", atom_id_1=atom_1, atom_id_2=atom_2, bond_type=bond_type)


# Methylammonium (CH3-NH3+) with explicit hydrogens: the neutral N has four bonds,
# which is the valence error seen in CD044823_D05-3 and CD044144_D05-1.
METHYLAMMONIUM_ATOMS = [
    _atom("C", "C"),
    _atom("H1", "H"),
    _atom("H2", "H"),
    _atom("H3", "H"),
    _atom("N", "N"),
    _atom("H4", "H"),
    _atom("H5", "H"),
    _atom("H6", "H"),
]
METHYLAMMONIUM_BONDS = [
    _bond("C", "H1"),
    _bond("C", "H2"),
    _bond("C", "H3"),
    _bond("C", "N"),
    _bond("N", "H4"),
    _bond("N", "H5"),
    _bond("N", "H6"),
]


class FormalChargeFromRestraintRowTests(unittest.TestCase):
    def test_whole_number_partial_charge_is_formal_charge(self):
        self.assertEqual(_formal_charge({"partial_charge": "1.000"}), 1)
        self.assertEqual(_formal_charge({"partial_charge": "-1.000"}), -1)

    def test_fractional_partial_charge_is_not_formal_charge(self):
        self.assertEqual(_formal_charge({"partial_charge": "0.245"}), 0)
        self.assertEqual(_formal_charge({"partial_charge": "0.000"}), 0)

    def test_missing_charge_information_is_neutral(self):
        self.assertEqual(_formal_charge({}), 0)
        self.assertEqual(_formal_charge({"partial_charge": "?"}), 0)

    def test_explicit_charge_column_takes_precedence(self):
        self.assertEqual(_formal_charge({"charge": "-1", "partial_charge": "0.000"}), -1)
        self.assertEqual(_formal_charge({"charge": "1", "partial_charge": "1.000"}), 1)

    def test_unknown_explicit_charge_falls_back_to_partial_charge(self):
        self.assertEqual(_formal_charge({"charge": "?", "partial_charge": "1.000"}), 1)

    def test_non_integer_explicit_charge_is_rejected(self):
        with self.assertRaises(CifProcessingError):
            _formal_charge({"charge": "0.5"})


class ChemCompAtomOutputTests(unittest.TestCase):
    def test_output_charge_column_carries_formal_charge(self):
        atoms = [_atom("N", "N", formal_charge=1), _atom("C", "C")]
        bonds = [_bond("N", "C")]
        instance = SimpleNamespace(comp_id="HTX", instance_index=1, rows=())

        rows = _build_chem_comp_atom_rows(atoms, bonds, instance, "restraint.cif")

        charges = {row["atom_id"]: row["charge"] for row in rows}
        self.assertEqual(charges, {"N": "1", "C": "0"})


@unittest.skipUnless(RDKIT_AVAILABLE, "RDKit is not installed")
class RdkitFormalChargeTests(unittest.TestCase):
    def _analyse(self, atoms):
        instance = SimpleNamespace(comp_id="HTX", instance_index=1, rows=())
        return analyze_ligand(atoms=atoms, bonds=METHYLAMMONIUM_BONDS, instance=instance)

    def test_charged_amine_sanitises_with_formal_charge(self):
        atoms = [
            _atom(a.atom_id, a.type_symbol, formal_charge=1 if a.atom_id == "N" else 0)
            for a in METHYLAMMONIUM_ATOMS
        ]
        analysis = self._analyse(atoms)
        self.assertIsNotNone(analysis.isomeric_smiles)
        self.assertIn("+", analysis.isomeric_smiles)

    def test_neutral_amine_with_four_bonds_still_fails(self):
        # Documents the original failure: without the charge, RDKit rejects the N.
        with self.assertRaises(Exception):
            self._analyse(METHYLAMMONIUM_ATOMS)


if __name__ == "__main__":
    unittest.main()
