# Snapshot registration and delivery

Stop old writers and finish existing operations using the original SDK.
Use isolated prefixes for the new protocol. Upgrade the scheduler, function,
worker image, maintenance commands and consumers together.

## Register after training

Run training and registration as separate tasks of the same run. The
training boundary defaults to `training`. Set `runtime.training_step` for
a different name. All requested steps through that boundary must have
committed. A fresh registration-only run cannot reuse another run's model.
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
    with assets.read_release_files() as group:
        candidate = decode_pair(group.files["scaler_model.pkl"], group.files["logistic_regression.pkl"])
    service.models = candidate
```

Decode only trusted artifacts. On error retain the previous pair and keep a
new service unready. Use a single `read_session()` for local Running files.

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
