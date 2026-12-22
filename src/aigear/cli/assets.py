"""Manual release commands. Never serialize exception messages or local paths."""

import argparse
from contextlib import redirect_stdout
from dataclasses import asdict
import json
from pathlib import Path
import sys
from aigear import AssetManager
from aigear.common.schema.bucket_schema import (
    StorageError,
    VersionMismatch,
    PreconditionFailed,
    ObjectNotFound,
)
from aigear.management.asset_errors import (
    AssetError,
    OperationIncomplete,
    BackupIntegrityError,
    BackupUnavailable,
    ExecutionConflict,
    IntegrityError,
    ReleaseSizeError,
    SnapshotConflict,
)
from aigear.management.release_sources import parse


def diagnostic(exc, code):
    """Never include user-controlled paths, exception messages or credentials."""
    cause = exc.cause if isinstance(exc, OperationIncomplete) and exc.cause else exc
    errors = (
        (BackupIntegrityError, "BACKUP_INTEGRITY_FAILED", "Verify the frozen backup before resuming."),
        (BackupUnavailable, "BACKUP_UNAVAILABLE", "No committed backup is available."),
        (ReleaseSizeError, "RELEASE_TOO_LARGE", "Reduce the file set or its metadata."),
        (ExecutionConflict, "OWNERSHIP_CONFLICT", "Check the active operation before retrying."),
        (IntegrityError, "INTEGRITY_FAILED", "Check the committed files and their generations."),
        (SnapshotConflict, "PLAN_CONFLICT", "Verify the selection and preview again."),
        (PermissionError, "ACCESS_DENIED", "Check storage permissions."),
        ((FileNotFoundError, ObjectNotFound), "SOURCE_MISSING", "Verify the selected objects exist."),
        (
            (VersionMismatch, PreconditionFailed),
            "GENERATION_CONFLICT",
            "Preview the current generations again.",
        ),
    )
    for kind, name, message in errors:
        if isinstance(cause, kind):
            return name, message
    return {
        2: ("INVALID_ARGUMENT", "Check command arguments and the source map."),
        3: ("VALIDATION_FAILED", "Review the selection and target."),
        4: ("STORAGE_ERROR", "Check configuration and storage availability."),
        5: ("OPERATION_PENDING", "Inspect operation status before resuming."),
    }[code]


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        if "--json" in self.arguments:
            print(
                json.dumps(
                    dict(
                        status="error",
                        error_code="INVALID_ARGUMENT",
                        message="Check command arguments.",
                        recoverable=False,
                    )
                )
            )
            self.exit(2)
        super().error(message)


def unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("Duplicate key")
    return dict(items)


def mapping(path):
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(data, dict) or not data:
        raise ValueError("Expected mapping")
    result = {}
    for k, v in data.items():
        if not isinstance(v, str) or v.endswith("/"):
            raise ValueError("Expected single files")
        result[k] = v if parse(v)[0] else path.parent / v
    return result


def dispatch(args):
    with AssetManager.from_config(args.version) as assets:
        if args.command == "status":
            return assets.release_status(args.operation_id)
        if args.command == "rollback":
            return assets.rollback_release(
                path=args.path, dry_run=args.dry_run, expected_plan_id=args.expected_plan_id
            )
        source = args.source
        if args.source_map is not None:
            if not args.source_map.strip():
                raise ValueError("Empty map path")
            if args.command == "publish" and (args.primary_type is not None or args.extra_file is not None):
                raise ValueError("Invalid combination")
            if assets.bucket_on:
                source = mapping(Path(args.source_map))
            elif args.command == "publish" and args.dry_run:
                return assets._deliver(args.path, "mapping", None, None, None, [], True, None)
        if args.command == "resume":
            return assets.resume_release(args.operation_id, source=source)
        return assets.publish_to_release_bucket(
            path=args.path,
            source=source,
            snapshot_id=args.snapshot_id,
            extra_files=args.extra_file,
            primary_type=args.primary_type,
            dry_run=args.dry_run,
            expected_plan_id=args.expected_plan_id,
        )


def main(argv=None):
    parser = SafeParser(prog="aigear-assets", allow_abbrev=False)
    parser.arguments = sys.argv[1:] if argv is None else argv
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("publish", "rollback", "status", "resume"):
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.arguments = parser.arguments
        sub.add_argument("--version", required=True)
        sub.add_argument("--json", action="store_true")
        if name in ("publish", "rollback"):
            sub.add_argument("--path")
            sub.add_argument("--dry-run", action="store_true")
            sub.add_argument("--expected-plan-id")
        else:
            sub.add_argument("--operation-id", required=True)
        if name in ("publish", "resume"):
            select = sub.add_mutually_exclusive_group()
            select.add_argument("--source")
            select.add_argument("--source-map")
            if name == "publish":
                select.add_argument("--snapshot-id")
                sub.add_argument("--primary-type")
                sub.add_argument("--extra-file", action="append")
    args = parser.parse_args(argv)
    code = 0
    try:
        with redirect_stdout(sys.stderr):
            result = dispatch(args)
        if isinstance(result, dict):
            data = result
        else:
            data = result.model_dump(mode="json") if hasattr(result, "model_dump") else asdict(result)
            data.update(status=result.status, reason=result.reason)
            if data.get("operation_status"):
                data.update(
                    phase=data["operation_status"],
                    backup_available=bool(data.get("backup_uri")),
                    recoverable=False,
                )
    except Exception as exc:
        if isinstance(exc, OperationIncomplete):
            code = 5
        elif isinstance(exc, (ObjectNotFound, VersionMismatch, PreconditionFailed, FileNotFoundError)):
            code = 3
        elif isinstance(exc, (StorageError, OSError)):
            code = 4
        elif isinstance(exc, AssetError):
            code = 3
        elif isinstance(exc, (ValueError, TypeError)):
            code = 2
        else:
            code = 4
        error_code, message = diagnostic(exc, code)
        data = dict(
            error_code=error_code,
            message=message,
            status="pending" if code == 5 else "error",
            error=type(exc).__name__,
            operation_id=getattr(exc, "operation_id", None),
            phase=getattr(exc, "phase", None),
            recoverable=code == 5
            and bool(getattr(exc, "operation_id", None))
            and error_code != "BACKUP_INTEGRITY_FAILED",
        )
    print(json.dumps(data, ensure_ascii=False, indent=None if args.json else 2))
    return code


if __name__ == "__main__":
    sys.exit(main())
