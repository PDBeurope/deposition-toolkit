---
title: enrich-metadata internals
---

[All commands](index.md) · Previous: [chains](analyse-chains.md) · Next: [CCD creation](ccd-creation.md)

# enrich-metadata

**Wrapper:** `commands/enrich_metadata.py` → **stage:** `stages/metadata_enrichment/enrich_cif.py`, `enrich_cif_file()`.

The wrapper passes each selected coordinate path as both input and output. Unlike the earlier shell recipe, it does not create an `_enriched_struc.cif` sibling.

```mermaid
flowchart TD
    A[Read first CIF block and metadata JSON; retain additional blocks] --> B[Normalize entry ID and listed entry references]
    B --> C[Normalize entity IDs and asym IDs; rewrite listed references]
    C --> D[Overlay JSON items and handle additional_metadata]
    D --> E[Rebuild chemistry categories from cached CCDs, excluding LIG]
    E --> F[Write coordinate file in place]
    F --> G{Validation enabled?}
    G -->|Yes| H[Validate written output and record errors/warnings]
    G -->|No| I[Return output path]
    H --> J[Wrapper writes manifest status]
    I --> J
```

## Metadata format

Top-level category names map to item dictionaries. Scalars become one-element lists, lists remain lists, and JSON nulls are skipped. Values replace whole item columns; this is not a row-key merge.

```json
{
  "_audit_author": {
    "name": ["Example, A.", "Example, B."],
    "pdbx_ordinal": ["1", "2"]
  },
  "additional_metadata": {
    "xray_exp_type": "single"
  }
}
```

This is a minimal shape example, not a complete deposition metadata record. Provide internally consistent column lengths and appropriate categories for the dataset. One JSON file applies across the batch; assigning one identical `_struct.title` across structures conflicts with the report's title-uniqueness check.

## Transformations and order

| Operation | Exact rule |
| --- | --- |
| Entry normalization | Set `_entry.id`, selected entry references and output block name to `--entry-id` (default `model`) |
| Entity IDs | First-seen unique `_entity.id` values become `1`, `2`, … |
| Asym IDs | First-seen unique `_struct_asym.id` values become `A` … `Z`, `AA`, … |
| Reference rewrites | Entity references in `_struct_asym`, `_atom_site`, `_entity_poly`, `_entity_src_gen`, `_entity_poly_seq`; asym references in `_atom_site` and both `_struct_conn` partners |
| JSON overlay | Runs after normalization, so metadata can overwrite normalized items |
| X-ray enrichment | `single`, `laue`, `mad` only; require exactly one radiation row, set `diffrn_id=1`, fill empty protocol/monochromatic/scattering values |
| CCD enrichment | Unique atom-site components excluding literal `LIG`; rebuild `_chem_comp`, `_chem_comp_atom`, `_chem_comp_bond` with selected columns, sequential ordinals and lowercase bond orders |
| Serialization | Convert `?` values to null representation in the enriched first block; update its sequences in isolation, then write it with all additional blocks preserved in their original order |

CCD downloads use the PDBe CCD endpoint constructed in the source. Cache is `.ccd_cache/` under the process working directory, with `cache_details.json` timestamps and a 30-day expiry. HTTP requests time out after 15 seconds. This is separate from the finaliser's MySQL descriptor snapshot.

**Outputs:** a concise batch summary; per-structure `results/logs/metadata_enrichment/<structure-relative-path>/run.log` linked by the manifest step’s `log` field; edited coordinates and `results/logs/metadata_enrichment/<structure>/<stem>_validation_errors.txt` unless validation is skipped. Manifest step counts validation errors and warnings. Errors fail; warnings alone do not. Per-file exceptions, including `SystemExit` from validation assumptions, are collected by the wrapper.

**Edges:** writing happens **before** output validation, with no automatic restore on validation failure. Only the first data block is enriched; additional blocks (such as component dictionaries) retain their names and contents. Formatting may change during serialization. An entry ID that conflicts with an additional block name is rejected before writing. Sequence processing uses a temporary single-block file, so a sequence-update failure leaves the original file intact. Reference normalization covers a fixed list, not every dictionary-defined foreign key. CCD-fetch failures are logged and add a minimal component fallback; they do not automatically fail the wrapper. The JSON overlay's chemistry categories can subsequently be replaced by CCD enrichment. Do enrichment before creating ligand provenance; subsequent ID changes can invalidate it.
