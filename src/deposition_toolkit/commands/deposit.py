from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from pathlib import Path

from deposition_toolkit.config import get_settings
from deposition_toolkit.stages.common.manifest import (
    load_manifest,
    relative_to_work_dir,
    set_top_level_fields,
    update_step,
)
from deposition_toolkit.stages.deposit.deposition import (
    LOGGER as DEPOSITION_LOGGER,
    dataset_from_manifest,
    deposit_structure,
)

from .progress import BatchProgress

from .shared import (
    print_run_summary,
    structure_log,
    STEP_DEPOSITION,
    dataclass_to_dict,
    require_structures,
    results_path,
    stage_log_handler,
)


LOGGER = logging.getLogger("deposition_toolkit")


def _registry_lookup_failure_reason(exc: Exception) -> str:
    """Explain failures without exposing driver messages or validation inputs."""
    from pydantic import ValidationError
    from sqlalchemy.exc import MultipleResultsFound, SQLAlchemyError

    from deposition_toolkit.ledger.depositions import MissingDepositionSession

    if isinstance(exc, MissingDepositionSession):
        return "Existing registry entry has no saved OneDep session ID; reconcile the registry before retrying."
    if isinstance(exc, ValidationError):
        fields = sorted({str(error["loc"][0]) for error in exc.errors(include_input=False) if error["loc"]})
        return (
            "Invalid or missing registry identity/database configuration fields: "
            + ", ".join(fields)
            + ". Dataset identity is derived from manifest source_tarball."
        )
    if isinstance(exc, MultipleResultsFound):
        return "Multiple registry entries match this identity; reconcile duplicates and check the unique constraint."
    if isinstance(exc, SQLAlchemyError):
        sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
        reasons = {
            "42P01": "Registry table is missing or not visible in the database search path; check ledger current/upgrade and schema settings.",
            "42703": "Registry column is missing; check ledger current/upgrade and schema consistency.",
            "42501": "Database role lacks permission to read the registry table or its schema.",
        }
        if sqlstate in reasons:
            return reasons[sqlstate]
        return f"Database lookup failed ({type(exc).__name__}); check connectivity, registry schema and database permissions."
    return "Invalid registry lookup configuration or identity; check manifest source_tarball and structure_id."


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("deposit", help="Upload each active structure through OneDep.")
    parser.add_argument("work_dir")
    parser.add_argument("--email", default=get_settings().wwpdb_email)
    parser.add_argument("--users", default=get_settings().wwpdb_users)
    parser.add_argument("--country", default="UK")
    parser.add_argument("--experiment-type", default="XRAY")
    parser.add_argument("--no-poll", action="store_true")
    parser.add_argument("--poll-interval", type=int, default=5)
    parser.add_argument("--max-polls", type=int, default=64)
    parser.add_argument("--dry-run", action="store_true")
    parser.set_defaults(func=run)


def run(
    args: argparse.Namespace,
    *,
    session_lookup: Callable[[str, str], str | None] | None = None,
) -> int:
    """Look up sessions and persist results at the command boundary only."""
    work_dir = Path(args.work_dir).resolve()
    structure_dirs = require_structures(work_dir, STEP_DEPOSITION)
    if not structure_dirs:
        return 1

    pending = []
    for structure_dir in structure_dirs:
        step = load_manifest(structure_dir)["steps"].get(STEP_DEPOSITION, {})
        if step.get("status") != "done" or step.get("reports", {}).get("dry_run"):
            pending.append(structure_dir)
    skipped = len(structure_dirs) - len(pending)
    print(f"Skipping {skipped} entries as they are marked as deposited; "
          f"{len(pending)} entries to {'check (dry run)' if args.dry_run else 'deposit'}.")
    structure_dirs = pending
    if not structure_dirs:
        return 0

    if not args.dry_run:
        from sqlalchemy.exc import SQLAlchemyError

        from deposition_toolkit.ledger.depositions import find_session_id, save_deposition

        lookup = session_lookup if session_lookup is not None else find_session_id

    log_root = results_path(work_dir, "logs", "deposition")
    any_failed = False
    processed = []
    names = [str(path.relative_to(work_dir)) for path in structure_dirs]
    success_label = "Dry-run passed" if args.dry_run else ("Submitted" if args.no_poll else "Deposited")
    with BatchProgress(names, label="Deposition", show_lists=True, success_label=success_label) as progress:
        for structure_dir in structure_dirs:
            processed.append(structure_dir)
            name = str(structure_dir.relative_to(work_dir))
            with progress.track(name, lambda: load_manifest(structure_dir)["steps"][STEP_DEPOSITION]["status"]):
                log_path = log_root / f"{name}.log"
                with (
                    stage_log_handler(logging.getLogger(), log_path),
                    structure_log(work_dir, structure_dir, STEP_DEPOSITION),
                ):
                    manifest = load_manifest(structure_dir)
                    session_id = None
                    if not args.dry_run:
                        try:
                            progress.stage("Checking the deposition registry")
                            session_id = lookup(dataset_from_manifest(manifest), manifest["structure_id"])
                        except (ValueError, SQLAlchemyError) as exc:
                            reason = _registry_lookup_failure_reason(exc)
                            error = (
                                "Deposition registry lookup failed; no upload was started. "
                                + reason
                            )
                            LOGGER.error(
                                "Deposition registry lookup failed for %s; no upload was started. %s",
                                manifest["structure_id"], reason,
                            )
                            update_step(
                                structure_dir, STEP_DEPOSITION, "failed",
                                error=error,
                            )
                            any_failed = True
                            break
                    DEPOSITION_LOGGER.info("Starting deposition for %s", manifest["structure_id"])
                    result = deposit_structure(
                        structure_dir,
                        session_id=session_id,
                        email=args.email,
                        users=args.users,
                        country=args.country,
                        experiment_type=args.experiment_type,
                        poll=not args.no_poll,
                        poll_interval=args.poll_interval,
                        max_polls=args.max_polls,
                        dry_run=args.dry_run,
                        progress=progress.stage,
                    )
                    DEPOSITION_LOGGER.log(
                        logging.ERROR if result.status == "failed" else logging.INFO,
                        "Deposition result for %s: status=%s deposition_id=%s error=%s",
                        result.structure_id, result.status, result.deposition_id or "none", result.error or "none",
                    )
                    result_dict = dataclass_to_dict(result)
                    any_failed = any_failed or result.status == "failed"
                    if result.deposition_id:
                        set_top_level_fields(
                            structure_dir,
                            deposition_id=result.deposition_id,
                            session_id=result.session_id,
                        )
                        result_dict["deposition_record"] = result.to_record()
                    update_step(
                        structure_dir,
                        STEP_DEPOSITION,
                        result.status,
                        output=relative_to_work_dir(log_path, work_dir),
                        error=result.error or None,
                        extra=result_dict,
                    )
                    if not args.dry_run and result.deposition_id and result.session_id:
                        try:
                            progress.stage("Saving the deposition registry entry")
                            save_deposition(result.to_record())
                        except (ValueError, SQLAlchemyError):
                            LOGGER.error(
                                "Could not save deposition registry entry for %s. Deposition %s and session %s "
                                "are saved in its manifest; reconcile the registry before retrying.",
                                result.structure_id, result.deposition_id, result.session_id,
                            )
                            update_step(
                                structure_dir, STEP_DEPOSITION, "failed",
                                error="Registry save failed; reconcile the registry before retrying.",
                                extra={**result_dict, "status": "failed"},
                            )
                            any_failed = True
                            break
    if len(processed) < len(structure_dirs):
        print(f"Stopped early: {len(structure_dirs) - len(processed)} structures not run.")
    failed = print_run_summary(work_dir, STEP_DEPOSITION, processed)
    return 1 if any_failed or failed else 0
