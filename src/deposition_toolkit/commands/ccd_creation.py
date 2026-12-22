from __future__ import annotations

import argparse
from pathlib import Path

from deposition_toolkit.stages.common.manifest import load_manifest, relative_to_work_dir, update_step

from .shared import (
    print_run_summary,
    structure_log,
    STEP_CCD_CREATION,
    LOGGER,
    relative_outputs,
    require_structures,
    results_path,
    stage_log_handler,
)


NEEDS_REVIEW = "needs review"
MANUAL_CCD = "manual ccd"
REVIEW_SHEET = "charge_review.csv"


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("ccd-creation", help="Stage 1: Create CCD CIFs per structure.")
    parser.add_argument("work_dir")
    parser.add_argument(
        "--audit-details",
        help="Audit details for generated CCDs. Defaults to 'Created for OpenBind'.",
    )
    parser.add_argument(
        "--only-needs-review",
        action="store_true",
        help="Process only structures held for ligand charge review.",
    )
    parser.add_argument(
        "--charge-decisions",
        metavar="CSV",
        help=f"Import annotator charge decisions from a filled-in results/ccd/{REVIEW_SHEET} before running.",
    )
    parser.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    from deposition_toolkit.stages.ccd_creation.ccd_creator import CcdDirectoryBuilder, LOGGER as CCD_CREATOR_LOGGER
    from deposition_toolkit.stages.ccd_creation.charge_review import (
        ChargeReviewError,
        import_review_sheet,
        write_review_sheet,
    )

    work_dir = Path(args.work_dir).resolve()
    sheet_path = results_path(work_dir, "ccd") / REVIEW_SHEET

    if getattr(args, "charge_decisions", None):
        try:
            applied = import_review_sheet(work_dir, Path(args.charge_decisions))
        except (ChargeReviewError, OSError) as error:
            print(error)
            return 1
        print(f"Imported {applied} charge decision(s) from {args.charge_decisions}.")

    structure_dirs = require_structures(work_dir, STEP_CCD_CREATION)
    if not structure_dirs:
        return 1
    if getattr(args, "only_needs_review", False):
        structure_dirs = [
            path for path in structure_dirs
            if load_manifest(path)["steps"].get(STEP_CCD_CREATION, {}).get("status") == NEEDS_REVIEW
        ]
        if not structure_dirs:
            print("ccd-creation: no structures are waiting for charge review.")
            write_review_sheet(work_dir, sheet_path)
            return 0

    output_root = results_path(work_dir, "ccd", "stage_1")
    log_root = results_path(work_dir, "logs", "ccd_creation")
    any_failed = False
    for structure_dir in structure_dirs:
        with structure_log(work_dir, structure_dir, STEP_CCD_CREATION):
            output_dir = output_root / structure_dir.name
            log_path = log_root / f"{structure_dir.name}.log"
            try:
                with stage_log_handler(CCD_CREATOR_LOGGER, log_path):
                    builder = CcdDirectoryBuilder(
                        input_dir=structure_dir,
                        output_dir=output_dir,
                        audit_details=args.audit_details,
                        work_dir=work_dir,
                    )
                    outputs = builder.run()
                manual = {"manual_ccd_components": builder.manual_components} if builder.manual_components else {}
                if builder.pending_review:
                    update_step(
                        structure_dir,
                        STEP_CCD_CREATION,
                        NEEDS_REVIEW,
                        outputs=relative_outputs(builder.review_diagrams, work_dir),
                        extra={"pending_components": builder.pending_review},
                    )
                elif outputs:
                    update_step(
                        structure_dir,
                        STEP_CCD_CREATION,
                        "done",
                        outputs=relative_outputs(outputs, work_dir),
                        extra={"ccd_count": len(outputs), **manual},
                    )
                elif builder.manual_components:
                    update_step(structure_dir, STEP_CCD_CREATION, MANUAL_CCD, extra=manual)
                else:
                    any_failed = True
                    update_step(
                        structure_dir,
                        STEP_CCD_CREATION,
                        "failed",
                        output=relative_to_work_dir(output_dir, work_dir),
                        error="No CCD files generated.",
                    )
            except Exception as exc:
                LOGGER.exception("CCD creation failed for %s", structure_dir.name)
                any_failed = True
                update_step(
                    structure_dir,
                    STEP_CCD_CREATION,
                    "failed",
                    output=relative_to_work_dir(log_path, work_dir),
                    error=f"{type(exc).__name__}: {exc}",
                )
    failed = print_run_summary(work_dir, STEP_CCD_CREATION, structure_dirs)
    pending_rows = write_review_sheet(work_dir, sheet_path)
    if pending_rows:
        print(f"Charge review: {pending_rows} ligand(s) awaiting an annotator decision; fill in {sheet_path} "
              "and re-run with --charge-decisions <sheet> --only-needs-review.")
    return 1 if any_failed or failed else 0
