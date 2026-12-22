"""Annotator review of restraint components that carry formal charges (PDBE-9115).

CCDs are not created silently for charged components. Each charged component gets a
review entry in the structure manifest (``ccd_charge_review``); an annotator decides to
``accept`` the charges, ``neutralize`` the component, or ``refuse`` CCD pre-creation so
the component is processed manually in OneDep.
"""

from __future__ import annotations

import csv
import hashlib
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from deposition_toolkit.stages.common.manifest import (
    discover_structure_dirs,
    load_manifest,
    set_top_level_fields,
)


REVIEW_FIELD = "ccd_charge_review"
ACCEPT = "accept"
NEUTRALIZE = "neutralize"
REFUSE = "refuse"
DECISIONS = (ACCEPT, NEUTRALIZE, REFUSE)
DECISION_ALIASES = {"neutralise": NEUTRALIZE}
SHEET_COLUMNS = (
    "structure", "comp_id", "restraint", "charged_atoms", "net_charge",
    "diagram", "error", "decision", "annotator", "note",
)
HYDROGEN_BOND_LENGTHS = {"O": 0.97, "N": 1.01, "S": 1.34}
DEFAULT_HYDROGEN_BOND_LENGTH = 1.0
TETRAHEDRAL_ANGLE = math.radians(109.5)
BOND_ORDER_INCREMENT = {"single": "double", "sing": "double", "double": "triple", "doub": "triple"}


class ChargeReviewError(ValueError):
    """Raised when a review decision cannot be applied."""


class AtomLike(Protocol):
    comp_id: str
    atom_id: str
    type_symbol: str
    ideal_x: str
    ideal_y: str
    ideal_z: str
    formal_charge: int


class BondLike(Protocol):
    comp_id: str
    atom_id_1: str
    atom_id_2: str
    bond_type: str


@dataclass(frozen=True)
class NeutralizedComponent:
    atoms: tuple[Any, ...]
    bonds: tuple[Any, ...]
    removed_atom_ids: tuple[str, ...]
    changes: tuple[str, ...]


def charged_atoms(atoms: Iterable[AtomLike]) -> dict[str, int]:
    return {atom.atom_id: atom.formal_charge for atom in atoms if atom.formal_charge != 0}


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def normalize_decision(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    text = DECISION_ALIASES.get(text, text)
    if text not in DECISIONS:
        raise ChargeReviewError(f"Unknown charge decision {value!r}; expected one of: {', '.join(DECISIONS)}.")
    return text


def new_entry(restraint_name: str, charges: dict[str, int], sha256: str) -> dict[str, Any]:
    return {
        "restraint": restraint_name,
        "charged_atoms": dict(charges),
        "net_charge": sum(charges.values()),
        "restraint_sha256": sha256,
        "diagram": None,
        "decision": None,
        "annotator": None,
        "note": None,
        "error": None,
    }


def reconcile_entry(previous: dict[str, Any] | None, current: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Carry an earlier decision forward only if the restraint file is unchanged.

    Returns the entry and whether an earlier decision was discarded as stale.
    """
    if not previous:
        return current, False
    if previous.get("restraint_sha256") != current["restraint_sha256"]:
        return current, previous.get("decision") is not None
    merged = dict(current)
    merged["decision"] = normalize_decision(previous.get("decision"))
    merged["annotator"] = previous.get("annotator")
    merged["note"] = previous.get("note")
    return merged, False


def is_pending(entry: dict[str, Any]) -> bool:
    return entry.get("decision") is None or bool(entry.get("error"))


def audit_suffix(entry: dict[str, Any]) -> str:
    who = entry.get("annotator") or "annotator review"
    if entry["decision"] == ACCEPT:
        return f"; formal charges accepted by {who}"
    return f"; neutralized to formal charge 0 by {who}"


def neutralize(atoms: Sequence[AtomLike], bonds: Sequence[BondLike]) -> NeutralizedComponent:
    """Return the neutral form of a component by adjusting hydrogens and bond orders.

    - Adjacent +1/-1 atoms: the bond between them gains one order.
    - +1 atom with an attached hydrogen: one hydrogen is removed.
    - -1 atom: one hydrogen is added, with ideal coordinates placed geometrically.
    Anything else (e.g. a quaternary ammonium) cannot be neutralized.
    """
    atoms = list(atoms)
    bonds = list(bonds)
    charges = charged_atoms(atoms)
    changes: list[str] = []

    for index, bond in enumerate(bonds):
        charge_1 = charges.get(bond.atom_id_1, 0)
        charge_2 = charges.get(bond.atom_id_2, 0)
        if abs(charge_1) == 1 and charge_1 == -charge_2:
            new_type = BOND_ORDER_INCREMENT.get(bond.bond_type.lower())
            if new_type is None:
                raise ChargeReviewError(
                    f"Cannot neutralize charge pair {bond.atom_id_1}/{bond.atom_id_2}: "
                    f"bond type {bond.bond_type!r} cannot gain an order."
                )
            bonds[index] = replace(bond, bond_type=new_type)
            charges[bond.atom_id_1] = 0
            charges[bond.atom_id_2] = 0
            changes.append(f"{bond.atom_id_1}-{bond.atom_id_2} bond {bond.bond_type} -> {new_type}")

    removed: list[str] = []
    for atom_id, charge in charges.items():
        if charge == 0:
            continue
        if charge == 1:
            hydrogen = _last_attached_hydrogen(atom_id, atoms, bonds)
            if hydrogen is None:
                raise ChargeReviewError(
                    f"Cannot neutralize {atom_id} (+1): no attached hydrogen to remove "
                    "(permanent charge; accept or refuse instead)."
                )
            atoms = [atom for atom in atoms if atom.atom_id != hydrogen]
            bonds = [bond for bond in bonds if hydrogen not in (bond.atom_id_1, bond.atom_id_2)]
            removed.append(hydrogen)
            changes.append(f"removed {hydrogen} from {atom_id}")
        elif charge == -1:
            hydrogen = _new_hydrogen(atom_id, atoms, bonds)
            atoms.append(hydrogen)
            bonds.append(replace(bonds[0], atom_id_1=atom_id, atom_id_2=hydrogen.atom_id, bond_type="single"))
            changes.append(f"added {hydrogen.atom_id} to {atom_id}")
        else:
            raise ChargeReviewError(f"Cannot neutralize {atom_id}: formal charge {charge:+d} is not supported.")

    atoms = [replace(atom, formal_charge=0) if atom.formal_charge else atom for atom in atoms]
    return NeutralizedComponent(tuple(atoms), tuple(bonds), tuple(removed), tuple(changes))


def _neighbours(atom_id: str, bonds: Iterable[BondLike]) -> list[str]:
    result = []
    for bond in bonds:
        if bond.atom_id_1 == atom_id:
            result.append(bond.atom_id_2)
        elif bond.atom_id_2 == atom_id:
            result.append(bond.atom_id_1)
    return result


def _last_attached_hydrogen(atom_id: str, atoms: Sequence[AtomLike], bonds: Sequence[BondLike]) -> str | None:
    neighbours = set(_neighbours(atom_id, bonds))
    hydrogens = [atom.atom_id for atom in atoms if atom.atom_id in neighbours and atom.type_symbol.upper() == "H"]
    return hydrogens[-1] if hydrogens else None


def _new_hydrogen(atom_id: str, atoms: Sequence[AtomLike], bonds: Sequence[BondLike]) -> Any:
    by_id = {atom.atom_id: atom for atom in atoms}
    heavy = by_id[atom_id]
    used = set(by_id)
    serial = 1
    while f"H{atom_id}{serial}" in used:
        serial += 1
    hydrogen_id = f"H{atom_id}{serial}"
    if len(hydrogen_id) > 4:
        serial = 1
        while f"H{serial}" in used:
            serial += 1
        hydrogen_id = f"H{serial}"

    position = _hydrogen_position(heavy, by_id, bonds)
    x, y, z = ("?", "?", "?") if position is None else (f"{value:.3f}" for value in position)
    return replace(heavy, atom_id=hydrogen_id, type_symbol="H", ideal_x=x, ideal_y=y, ideal_z=z, formal_charge=0)


def _coords(atom: AtomLike) -> tuple[float, float, float] | None:
    try:
        return float(atom.ideal_x), float(atom.ideal_y), float(atom.ideal_z)
    except (TypeError, ValueError):
        return None


def _hydrogen_position(heavy: AtomLike, by_id: dict[str, AtomLike], bonds: Sequence[BondLike]) -> tuple[float, ...] | None:
    origin = _coords(heavy)
    if origin is None:
        return None
    length = HYDROGEN_BOND_LENGTHS.get(heavy.type_symbol.upper(), DEFAULT_HYDROGEN_BOND_LENGTH)
    neighbour_ids = _neighbours(heavy.atom_id, bonds)
    neighbour_coords = [c for c in (_coords(by_id[n]) for n in neighbour_ids if n in by_id) if c is not None]
    units = [_unit(_sub(origin, c)) for c in neighbour_coords]
    units = [u for u in units if u is not None]

    if len(units) >= 2:
        direction = _unit(tuple(sum(component) for component in zip(*units)))
        if direction is not None:
            return _add(origin, _scale(direction, length))
    if units:
        # One neighbour: put H at the tetrahedral angle, in the plane of a second-shell atom when possible.
        axis = units[0]
        reference = None
        neighbour = neighbour_ids[0]
        for second in _neighbours(neighbour, bonds):
            if second != heavy.atom_id and second in by_id and _coords(by_id[second]) is not None:
                reference = _sub(_coords(by_id[second]), _coords(by_id[neighbour]))
                break
        perpendicular = _perpendicular(axis, reference)
        angle = math.pi - TETRAHEDRAL_ANGLE
        direction = _add(_scale(axis, math.cos(angle)), _scale(perpendicular, math.sin(angle)))
        return _add(origin, _scale(direction, length))
    return _add(origin, (length, 0.0, 0.0))


def _perpendicular(axis: tuple[float, ...], reference: tuple[float, ...] | None) -> tuple[float, ...]:
    candidates = [reference] if reference is not None else []
    candidates += [(1.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    for candidate in candidates:
        projected = _sub(candidate, _scale(axis, _dot(candidate, axis)))
        unit = _unit(projected)
        if unit is not None:
            return unit
    return (0.0, 0.0, 1.0)


def _add(a, b):
    return tuple(x + y for x, y in zip(a, b))


def _sub(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _scale(a, factor):
    return tuple(x * factor for x in a)


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _unit(a):
    norm = math.sqrt(_dot(a, a))
    return None if norm < 1e-6 else _scale(a, 1.0 / norm)


def format_charges(charges: dict[str, int]) -> str:
    return " ".join(f"{atom_id}:{charge:+d}" for atom_id, charge in charges.items())


def write_review_sheet(work_dir: Path, sheet_path: Path) -> int:
    """Write every pending charge review in the work directory; return the row count.

    The sheet is removed when nothing is pending so a stale sheet is never re-imported.
    """
    rows = []
    for structure_dir in discover_structure_dirs(work_dir):
        reviews = load_manifest(structure_dir).get(REVIEW_FIELD) or {}
        for comp_id, entry in sorted(reviews.items()):
            if not is_pending(entry):
                continue
            rows.append({
                "structure": structure_dir.relative_to(work_dir).as_posix(),
                "comp_id": comp_id,
                "restraint": entry.get("restraint") or "",
                "charged_atoms": format_charges(entry.get("charged_atoms") or {}),
                "net_charge": entry.get("net_charge", ""),
                "diagram": entry.get("diagram") or "",
                "error": entry.get("error") or "",
                "decision": entry.get("decision") or "",
                "annotator": entry.get("annotator") or "",
                "note": entry.get("note") or "",
            })
    if not rows:
        sheet_path.unlink(missing_ok=True)
        return 0
    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    with sheet_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=SHEET_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def import_review_sheet(work_dir: Path, sheet_path: Path) -> int:
    """Copy filled-in decisions from the sheet into manifests; return the number applied.

    All rows are validated first; on any error nothing is written.
    """
    structures = {path.relative_to(work_dir).as_posix(): path for path in discover_structure_dirs(work_dir)}
    with sheet_path.open(newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))

    errors: list[str] = []
    applied = 0
    updates: dict[Path, dict[str, dict[str, Any]]] = {}
    for line, row in enumerate(rows, start=2):
        try:
            decision = normalize_decision(row.get("decision"))
        except ChargeReviewError as error:
            errors.append(f"line {line}: {error}")
            continue
        if decision is None:
            continue
        structure = (row.get("structure") or "").strip()
        comp_id = (row.get("comp_id") or "").strip()
        annotator = (row.get("annotator") or "").strip()
        structure_dir = structures.get(structure)
        if structure_dir is None:
            errors.append(f"line {line}: unknown structure {structure!r}")
            continue
        reviews = updates.setdefault(structure_dir, dict(load_manifest(structure_dir).get(REVIEW_FIELD) or {}))
        if comp_id not in reviews:
            errors.append(f"line {line}: {structure} has no charge review for component {comp_id!r}")
            continue
        if not annotator:
            errors.append(f"line {line}: annotator is required for {structure} {comp_id}")
            continue
        reviews[comp_id] = {
            **reviews[comp_id],
            "decision": decision,
            "annotator": annotator,
            "note": (row.get("note") or "").strip() or None,
            "error": None,
        }
        applied += 1

    if errors:
        raise ChargeReviewError("Charge decision sheet has errors; no manifest was updated:\n" + "\n".join(errors))

    for structure_dir, reviews in updates.items():
        set_top_level_fields(structure_dir, **{REVIEW_FIELD: reviews})
    return applied
