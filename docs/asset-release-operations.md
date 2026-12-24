# Snapshot registration and delivery

Stop old writers and finish existing operations using the original SDK.
Use isolated prefixes for the new protocol. Upgrade the scheduler, function,
worker image, maintenance commands and consumers together.

## Register training outputs

Call registration after the final training upload. The configured training
step defaults to `training`. All preceding requested steps must have committed.
Registration verifies the inputs and outputs and freezes the production
revision. Further writes and new inputs are rejected. Publication inside
training selects this run's sealed snapshot. Both operations take effect
immediately, so a subsequent task failure does not undo them.

```python
training_management.upload(model_name)
assets.register_snapshot()
assets.publish_model(extra_files=["features/scaler_model.pkl"])
```

By default, `publish_model()` includes every registered file under `training/`.
Use `extra_files` to add other files. If the training directory also contains
logs or checkpoints, replace the publish call above with an exact list.

```python
assets.publish_model(files=["training/logistic_regression.pkl", "features/scaler_model.pkl"])
```

The nonempty `files` list replaces automatic selection. Paths are relative to
the sealed snapshot and its recorded dependencies. Each must resolve to one
file. Do not combine `files` and `extra_files`. Published names are flattened,
so basenames must be unique. Omitted files from the previous release are
removed from the active group. Preview with `dry_run=True` before replacing
a release. Local mode skips publication and reads the full snapshot.

A later task in the same run can also register committed training outputs.
A completed run can also be registered from outside the workflow.

```python
from aigear import AssetLocation, AssetManager, AssetType

with AssetManager.from_config("v2") as assets:
    history = assets.switch(AssetType.FEATURES)
    path = history.download("features_data.pkl", source=AssetLocation.ASSETS, version="v1")
    # Consume the temporary copy inside this context.
```

The first implicit selection is pinned per source version and task. Explicit
IDs do not replace it. Latest means sealed and available. It says nothing
about evaluation. Use `assets.lineage(asset_id=...)` to inspect production
records. Registration copies only owned outputs and necessary Running inputs.
A snapshot holds references to related historical producers.

## Register a manually trained model

Use one import option per call. Each import creates an independent sealed
snapshot with a new asset ID and a `manual` producer. It leaves the running
workspace untouched. Without either option, registration uses pipeline outputs.

```python
from aigear import AssetManager

with AssetManager.from_config("logistic_regression") as assets:
    snapshot = assets.register_snapshot(
        files={
            "training/logistic_regression.pkl": "./models/model.pkl",
            "features/scaler_model.pkl": "./models/scaler.pkl",
        },
        description="Notebook training",
        tags={"source": "manual"},
    )
    print(snapshot.asset_id)
```

Alternatively, place those two files under `./export/training/` and
`./export/features/` using their intended snapshot filenames. Import the
entire tree with `snapshot = assets.register_snapshot(directory="./export")`.
The import includes every regular file recursively. Use a dedicated directory
with category subdirectories and no links, root files or reserved manifest names.
Keep sources stable during import. Use a mapping to omit unrelated files.

To publish, explicitly select the returned ID. This prevents a concurrent
training run from changing the selection.

```python
with AssetManager.from_config("logistic_regression") as assets:
    assets.publish_model(asset_id=snapshot.asset_id,
                         files=["training/logistic_regression.pkl", "features/scaler_model.pkl"])
```

Local readers select the latest sealed snapshot. GCS serving changes only
after publication. A failed upload is never exposed through a partial manifest.
### Recover interrupted manual imports

Before uploading, the SDK saves a per-import journal under
`runtime/manual-imports/<version>/`. The next manual registration checks
these journals automatically, then creates a new snapshot for the new call.
To recover without starting another import, run the following from the same
workspace with the same bucket configuration.

```python
with AssetManager.from_config("logistic_regression") as assets:
    print(assets.recover_manual_snapshots())
```

The result maps each journal's asset ID to its outcome. An empty mapping
means there are no pending journals. No source files are required for recovery.

- `cleaned` means incomplete uploads and sidecars owned by the import were
  removed using generation checks. Run registration again to import the model.
- `committed` means the snapshot was already committed or the SDK verified
  and committed the saved manifest. Use the returned ID to publish explicitly.
- `retired` leaves an existing Trash snapshot intact.
- `active_or_unknown` leaves the journal and files untouched. The SDK checks
  host, boot time, PID and process creation time. For an unknown executor,
  pass `confirm_stopped=verify_worker_exit` only when that callback can
  independently verify termination for the given (asset_id, executor).
  A known live process cannot be overridden.

Conflicting ownership or changed versions stop recovery. Investigate the
conflict before retrying. The journal is removed last, so cleanup can be
retried after another interruption. Recovery never publishes automatically.
Imports interrupted before this journal was introduced lack ownership
evidence and require separate inspection.

## Evaluate and release

Set separate train and release buckets. Use the same version for the root and
target. A custom path must begin with the manager version. Targets cannot
overlap their ancestors or descendants. The training files and selected
extras are delivered as one group, flattened by file name. For ambiguous
extras use a Python dictionary with `path`, `version` and `asset_id` to
select an associated producer.

```powershell
aigear-assets register-to-release-gcs --version v2 --asset-id RUN_ID --extra-file features/scaler_model.pkl --dry-run --json
aigear-assets register-to-release-gcs --version v2 --asset-id RUN_ID --extra-file features/scaler_model.pkl --expected-plan-id PLAN_ID --json
aigear-assets status --version v2 --operation-id OP_ID --json
aigear-assets resume --version v2 --operation-id OP_ID --json
aigear-assets rollback --version v2 --dry-run --json
```

Review the root, manifest generation, file origins, target, removals and
backup action. Changed conditions require a new preview. For evaluated
delivery, commit a metrics file with the expected producer, root, exact
evaluated keys and generations, result and plan ID. Verify the producer
record and every field before execution. See
[the sklearn task functions](../tests/management/sklearn_release_acceptance.py).
A delivery operation can complete before its task commits. Check the journal
before attempting recovery. A live or unknown executor must retain ownership.
When an owner remains in the journal, the SDK requires an explicit
`confirm_stopped` callback for that owner.

## Load a complete group

```python
with AssetManager.from_config("v2") as assets:
    scaler_path, model_path = assets.release_files_path("scaler_model.pkl", "logistic_regression.pkl")
    service.models = decode_pair(scaler_path, model_path)
```

One name returns a Path. Multiple names return paths in argument order.
Without names the method returns a read-only mapping by basename. The first
read pins the group for that prefix until the manager closes. Create a new
manager to reload a newer release.

Decode only trusted artifacts. On error retain the previous pair and keep a
new service unready. Local mode skips GCS publication and
loads the latest sealed snapshot, including all registered files by basename.
Duplicate names are rejected. GCS loads only the published group. In either
mode, finish reading before leaving the context.

## Retention and recovery

Inspect the training bucket lifecycle before rollout. Preview removal using
`merge_trash_lifecycle(current.rules, days)`. Check existing trash and reference
records, verify ownership of the exact legacy rule, then call
`Bucket.ensure_trash_lifecycle(days, remove_legacy=True)`. Recheck the bucket
metageneration and remaining rules. Stop on overlapping deletes.
Grant object reads and conditional writes for the reference controls under
`runtime/references/`. Lifecycle maintenance also requires bucket metadata
permissions. Historical readers need no write access to snapshot files.

Preview `assets.retire(keep_latest=1, dry_run=True)`. Protected roots are
retained in addition to the most recent assets. Trash keeps its upstream
references. Restore trash with `assets.restore(run_id)` before copying it to
an idle workspace with `assets.restore(run_id, target="running")`.
The source stays in Assets. Local maintenance and GCS delivery return skipped.

```powershell
aigear-assets purge-trash --version v2 --older-than-days 30 --json
aigear-assets purge-trash --version v2 --older-than-days 30 --execute --json
```

Only execute after reviewing the candidate set and retention settings.
Rerun interrupted purge against the same workspace to finish its fixed
operation. Never remove holders by elapsed time. Inspect runtime status
and confirm executor shutdown before recovery. For an abandoned independent
reader use `release_stopped_reader` with the source and exact reader holder.
