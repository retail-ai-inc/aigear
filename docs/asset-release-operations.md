# Release operations

Use one upgraded SDK for the CLI, publishers, maintenance jobs and consumers.
Inventory existing release prefixes, backup manifests, generations, sizes and
checksums before switching. Drain v1 operations with their original version,
path and extra files. Stop old writers. The legacy `Assets` API retains its v1
writer for compatibility. Use `AssetManager` and `aigear-assets` for v2 writes.
Never run both protocols against the same target.

The updated v1 writer checks the v2 registry and temporarily owns the prefix
while reserving its v1 manifest. It refuses a prefix registered by v2, even
after the v2 operation finishes. Older installed binaries cannot enforce this
check. Upgrade all writers before enabling v2.

## Choose a complete group

Configure `aigear.gcp.bucket.on=true` and the train and release bucket names
in the project configuration. The release target is always relative to the
configured release bucket. It defaults to the pipeline version. Use an unused
sibling prefix for a canary. A target and its ancestors and descendants are
mutually exclusive. Grant the publisher read and list access to sources,
read and list access to the release bucket and conditional write and delete
access to its delivery, backup and control objects. A workspace publish also
needs write access to its control manifest.

| Selection | Members and target paths |
| --- | --- |
| No source | Valid outputs under `training/`, flattened to file names |
| `--primary-type model` | Replace the primary directory with `model/` |
| `--extra-file features/scaler_model.pkl` | Add one exact managed file. Repeat to add more |
| `--snapshot-id RUN` | Apply the same rules to one sealed active snapshot |
| `--source ./bundle/` or `--source gs://candidate/v12/` | Preserve every relative file path, including hidden files |
| `--source ./best.pkl` or `--source gs://candidate/v12/best.pkl` | Publish just `best.pkl` |
| `--source-map files.json` | Map output paths to individual files or objects |

A new group replaces the entire previous group. Missing managed members
are removed. Unmanaged objects block publication. An exact GCS object
and a prefix ending in `/` have different meanings. Source-map paths resolve
relative to the JSON file. Direct local paths resolve from the current directory.
Use a dedicated delivery directory. A directory can contain unintentional data.
For local sources, the working-directory-relative path participates in the
plan. Outside the working directory the publisher records an opaque directory
label and the file name. Keep the same logical layout between preview and
publication. Repeat the preview after moving a source or upgrading the SDK.

```json
{
  "model.pkl": "export/best.pkl",
  "scaler.pkl": "gs://candidate/v12/scaler.pkl",
  "config/service.json": "settings/service.json"
}
```

## Hand off an evaluated snapshot

Register after a successful run. Supplying metadata is optional. The sidecar
is immutable after recording and follows the snapshot through trash and
restore. All specified tag pairs must match. Keep credentials out of metadata.
Registration validates the workspace before writing any metadata intent.
The pending registration holds the original metadata and operation ID.
After interruption, call `assets.register()` on the same workspace to complete
the frozen operation. A different metadata payload is rejected. A metadata
operation must finish in Python before the Node finalizer can seal the run.

```python
from aigear import AssetManager

with AssetManager.from_config("logistic_regression") as assets:
    snapshot = assets.register(description="Candidate", tags={"algorithm": "lr"})
    print(snapshot.run_id)
```

In the evaluation job select this run, inspect the exact object versions in
`plan.files` and evaluate only these versions. Persist the selection, evaluation
result and plan ID together in a trusted handoff. A plan ID supplies a
consistency check. Authorization is separate.

```sh
aigear-assets publish --version logistic_regression --path canary/lr \
  --snapshot-id "$RUN_ID" --extra-file features/scaler_model.pkl --dry-run --json
```

Review `added`, `changed`, `removed_files`, `unchanged`, `staging_bytes`
and `backup_action`. Preview performs reads only and cannot guarantee write
permission. After approval, use exactly the same selection and target.

```sh
aigear-assets publish --version logistic_regression --path canary/lr \
  --snapshot-id "$RUN_ID" --extra-file features/scaler_model.pkl \
  --expected-plan-id "$PLAN_ID" --json
```

A stale plan stops before writing. Preview and evaluate again after a conflict.
A new identical request reports `unchanged` without rotating the backup.
With local mode enabled, lifecycle commands return `skipped` and `local_mode`
without reading sources. Require `completed` or `unchanged` for deployment.

## Load before switching

Use only trusted model files. Load every member before replacing a single
in-memory reference. Keep the previous reference if decoding or verification
fails. A first startup that cannot load a complete group must stay unready.
The temporary paths expire when the context exits.

```python
from aigear import AssetManager

def load_pair(load_model):
    with AssetManager.from_config("logistic_regression") as assets:
        with assets.read_release_files(path="canary/lr") as group:
            if set(group.files) != {"scaler_model.pkl", "logistic_regression.pkl"}:
                raise ValueError("Unexpected serving group")
            return (load_model(group.files["scaler_model.pkl"]),
                    load_model(group.files["logistic_regression.pkl"]))
```

Smoke-test the loaded pair against a known prediction. Promote to the intended
production prefix using a separate plan for that prefix.

## Recovery and rollback

```sh
aigear-assets status --version logistic_regression --operation-id "$OP_ID" --json
aigear-assets resume --version logistic_regression --operation-id "$OP_ID" --json
aigear-assets rollback --version logistic_regression --path canary/lr --dry-run --json
aigear-assets rollback --version logistic_regression --path canary/lr \
  --expected-plan-id "$ROLLBACK_PLAN_ID" --json
```

* During preparation the online group stays untouched. To supply missing
  local files, repeat the original `--source` or `--source-map` on resume.
  A changed selection fails verification. Resume without missing local data
  can abort preparation, leaving the old group intact.
* If an owner is present, stop the original executor and resolve outstanding
  writes. An operator can then call `assets.resume_release(op_id,
  confirm_stopped=verify_stop)`, where `verify_stop(owner)` checks independent
  executor evidence. Never use elapsed time as proof. The CLI cannot force
  takeover. Resume a stopped operation before attempting a new rollback.
* Backup and publication use generation conditions. A partial destination
  has a pending manifest. After staging, the publishing and backup phases
  can resume with only the release bucket. The group reader rejects pending
  manifests, missing files, generation drift and checksum mismatches.
* Inspect `_aigear/releases/<operation_id>/operation.json` for progress.
  In journal v3 this record pins one immutable `plan.json`. The zero-byte
  receipts in `progress/<target-key-digest>/<generation>` record individual
  copies. Retain the receipts and the plan together. Journal v2 operations
  resume using the existing single record. Release manifests remain v2.
  Preserve the journal, the prefix registry and any referenced staging objects.
  Conditional cleanup removes staging objects after commit or aborted preparation.
  The previous complete group lives under `backup/<target>/`. First publication
  has no backup. Rollback retains its backup and publishes new object generations.
* If validation fails, stop new writes and retain the last loaded model.
  Keep v2 readers and recovery tools after any v2 write. Redeploying a v1
  binary cannot roll back a v2 manifest.

### Diagnose a failed delivery

For JSON errors, use `error_code`, `phase`, `operation_id` and `recoverable`.
The diagnostic text omits underlying SDK exception details and source paths.

| Signal | Next action |
| --- | --- |
| `BACKUP_INTEGRITY_FAILED` | Stop automatic retries. Verify the frozen backup manifest and each generation. Preserve the active operation and last loaded model. Re-uploading identical bytes creates a different generation. Use a separately verified target if the original backup is lost. |
| `RELEASE_TOO_LARGE` | Reduce the number of files or the size of producer metadata. Preview bounds the UTF-8 release, backup and control records before any write. |
| `OWNERSHIP_CONFLICT` | Inspect the current owner and overlapping prefixes. Never remove the registry to bypass an active operation. |
| `PLAN_CONFLICT` or `GENERATION_CONFLICT` | Recheck the selected run, file generations and target. Generate a fresh preview. |
| `INTEGRITY_FAILED` | Identify unexpected or replaced versions. Do not overwrite an unrecognized object. |

If a **declared member is missing** from the current group, preview a rollback
and inspect `missing_current`. The backup must be complete. A missing member
present in the backup is recreated with a create-only generation condition.
An unexpected replacement, unknown object, pending manifest or changed plan
blocks repair. Normal publication still requires a complete current group.

| CLI exit | Handling |
| --- | --- |
| 0 | Check the JSON status and operation phase |
| 2 | Correct arguments or source-map syntax |
| 3 | Investigate a validation, version or target conflict |
| 4 | Check storage access and configuration |
| 5 | Inspect the pending operation before resuming |
