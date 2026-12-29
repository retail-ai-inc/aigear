# Asset management

## Overview

A pipeline writes files to a **workspace**. Register a **snapshot** to preserve
a consistent set of outputs and their inputs. Publish a **release** to choose
which files a service loads from Google Cloud Storage (GCS).

In the [scikit-learn tutorial](tutorial.md), preprocessing fits a scaler and
training produces a classifier. Serving needs both files from the same
training run. Keep the two files together through registration, publication
and loading.

| Task | Where to start |
| --- | --- |
| Configure shared storage | [Storage backends](#storage-backends) and [directory structure](#asset-types-and-directory-structure) |
| Add a pipeline input or output | [Reading and writing assets](#reading-and-writing-assets) |
| Save or inspect a trained model | [Snapshot management](#snapshot-management) |
| Publish, load or roll back a release | [Model release](#model-release) |
| Retire, restore or purge snapshots | [Retention and cleanup](#retention-and-cleanup) |
| Resolve an interrupted operation | [Recovery](#recovery) |
| Track the version of a dataset read outside Aigear | [Advanced external input tracking](#advanced-external-input-tracking) |
| Upgrade an older project | [Migration from legacy versions](#migration-from-legacy-versions) |

## Storage backends

Set [`aigear.gcp.bucket.on`](configuration.md#211-storage-bucket-bucket)
in `env.json`. Use `AssetManager.from_config(version)` for either backend.

### Local storage

With `on=false`, the training bucket name identifies a local directory.
Mount the entire `asset/` tree, including `.aigear-local/`, in both containers.
The mount paths can differ. Keep the control directory and data on the same
filesystem with SQLite locking available to all writers.

Registration creates a local snapshot. The service reads the latest sealed
snapshot. Publication, rollback, retirement, purge and restore return a
skipped result locally.

### Google Cloud Storage

With `on=true`, configure separate training and release buckets. The training
bucket holds the workspace, snapshots, trash and runtime records. The release
bucket holds the files selected for serving and the previous release backup.
Publishing a new model changes what a fresh service can load. Existing Pods
keep their loaded model until they reload or restart.

## Asset types and directory structure

`AssetType` defines six categories. Pass a nonempty `StrEnum` as
`asset_type_enum` to replace this set for a manager. Keep the values stable
across writers and readers.

| Category | Typical content |
| --- | --- |
| `dataset` | Raw inputs |
| `features` | Prepared data and fitted transformations |
| `training` | Model files included in a release by default |
| `checkpoint` | Intermediate training state |
| `metrics` | Evaluation results |
| `report` | Reports and diagnostics |

The table uses `B` for the training bucket, `R` for the release bucket,
`V` for the pipeline version and `ID` for the snapshot ID. File paths
inside the workspace and snapshots start with a category.

| Contents | Local directory | GCS prefix |
| --- | --- | --- |
| Workspace | `asset/B/V/` | `gs://B/running/V/` |
| Snapshot | `asset/B/assets/V/ID/` | `gs://B/assets/V/ID_TIMESTAMP/` |
| Retired snapshot | — | `gs://B/trash/V/ID_TIMESTAMP/` |
| Default release | Latest sealed snapshot | `gs://R/V/` |
| Previous release | — | `gs://R/backup/V/` |

Use the managed APIs to access files. Copying files into a directory bypasses
the manifest records that identify the producer and verify the content.

## Reading and writing assets

### Write outputs inside a step

A scope binds a category. Calling `switch()` creates a new scope and leaves
existing scopes unchanged. The example below runs inside a managed workflow
step for the `logistic_regression` pipeline.

```python
from aigear import AssetManager, AssetType

with AssetManager.from_config("logistic_regression") as assets:
    features = assets.switch(AssetType.FEATURES)
    file = features.get_local_path("transforms/scale.json")
    file.write_text('{"scale": 2}', encoding="utf8")
    address = features.upload("transforms/scale.json")
```

Inside a managed step, `get_local_path` declares a write on both backends.
Call `upload` for each requested output before returning. Use `download` for
inputs and `exists` for presence checks. A step cannot commit with outstanding
writes. Local output bytes must still match their registered CRC32C and size
when the step commits. A mismatched file blocks cleanup. Preserve the file
and investigate the writer before recovering the run.

Rerunning a producer invalidates dependent outputs. A run keeps ownership
across steps and cloud VM handoffs.

### Read a consistent working set

Inside a step, `download()` reads a committed input and records its lineage.
Outside the workflow, use `read_session()` to hold one reader token while
loading related workspace files. For serving, [load a complete group](#load-a-complete-group)
from a snapshot or release.

```python
from aigear import AssetManager


def load_pair(version, load_model):
    with AssetManager.from_config(version) as assets, assets.read_session():
        scaler = load_model(assets.switch("features").download("scaler_model.pkl"))
        model = load_model(assets.switch("training").download("logistic_regression.pkl"))
        return scaler, model
```

Nested sessions on the same thread and manager share the outer token.
An active reader blocks new runs and workspace restoration. Leaving the
context releases the token, including on exceptions. See [recovery](#recovery)
if a reader process terminates unexpectedly.

GCS downloads fetch a specific object generation. Consume the file before
the step or manager exits. A local path points to the current output and can
change on the next run. Treat it as read-only and decode it inside the session.

## Snapshot management

### Register training outputs

The training step defaults to `training`. Register after uploading the final
output, once all requested predecessors have committed. In the tutorial,
the last lines of the training step are equivalent to the following.

```python
training.upload(name)
snapshot = assets.register_snapshot()
assets.publish_model(extra_files=["features/scaler_model.pkl"])
```

Registration verifies the inputs and outputs and freezes the training
revision. Finish all writes and input declarations first. A later task can
also register committed training outputs, or you can register after a successful
run. Identical retries reuse the snapshot. Pipeline snapshots use the Run ID
as their asset ID.

Registration and publication take effect immediately. A later task failure
does not undo either operation. If approval is required, omit the publication
call and [evaluate the snapshot](#evaluate-and-release) separately.

### Register a manually trained model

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

To publish just the imported pair, select the returned asset ID explicitly.
This keeps the selection fixed if a concurrent training run finishes.

```python
with AssetManager.from_config("logistic_regression") as assets:
    plan = assets.publish_model(
        asset_id=snapshot.asset_id,
        files=["training/logistic_regression.pkl", "features/scaler_model.pkl"],
        dry_run=True,
    )
    print(plan)
```

Review the preview before [publishing](#evaluate-and-release).
Manual imports need list, read, write and
delete access to the journal under `runtime/manual-imports/<version>/`.
See [interrupted imports](#recover-interrupted-manual-imports) before
repeating an import.

### Historical assets and lineage

```python
from aigear import Assets

assets = Assets("logistic_regression")
for snapshot in assets.list(include_trash=True):
    print(snapshot.run_id)
```

`list()` and `get(run_id)` report metadata. They do not verify file contents
or repair pending operations. An unknown run ID raises `SnapshotNotFound`.

To reuse a previous pipeline version's data in a new step, select
`AssetLocation.ASSETS`. This example assumes versions `v1` and `v2`.

```python
from aigear import AssetLocation, AssetManager, AssetType

with AssetManager.from_config("v2") as assets:
    history = assets.switch(AssetType.FEATURES)
    path = history.download("features_data.pkl", source=AssetLocation.ASSETS, version="v1")
    # Consume the temporary copy inside this context.
```

The first implicit selection stays fixed for that source version and task.
Supply `asset_id` to read a specific snapshot without changing that selection.
The latest available snapshot may still need evaluation. Use
`assets.lineage(asset_id=...)` to inspect its producers. Registration copies
owned outputs and required workspace inputs and preserves references to
historical snapshots.

## Model release

### Evaluate and release

Use separate training and release buckets. The default release prefix is
the pipeline version. A custom path must start with that version and cannot
overlap another release prefix. Managed Scheduler deployments use the
default prefix.

`publish_model()` includes every registered file under `training/`.
Keep metrics, checkpoints and reports in their own categories. Choose
one selection method for additional files.

| Argument | Files published |
| --- | --- |
| `extra_files=["features/scaler_model.pkl"]` | All training files plus the scaler |
| `files=["training/logistic_regression.pkl", "features/scaler_model.pkl"]` | Only the named model and scaler |

Each path must resolve to one committed file in the snapshot or its recorded
dependencies. For ambiguous extras, use a dictionary with `path`, `version`
and `asset_id` to select the associated producer. Files are published by
basename, so names must be unique. A changed release replaces the complete
group, including removal of omitted files, and preserves the previous group
under `backup/<release_path>/`. An identical publication can return `unchanged`.

For a separate approval step, replace `ASSET_ID` with the exact snapshot
you evaluated. Preview the release first.

```sh
aigear-assets register-to-release-gcs --version logistic_regression --asset-id ASSET_ID --extra-file features/scaler_model.pkl --dry-run --json
```

Check the root asset, manifest generation, file origins, target, removals
and backup. Compare the selected files and generations with the evaluation
record. The [scikit-learn task functions](../tests/management/sklearn_release_acceptance.py)
show how to record the producer, result and plan ID in a metrics file.
Use the reviewed `PLAN_ID` only with the same selection.

```sh
aigear-assets register-to-release-gcs --version logistic_regression --asset-id ASSET_ID --extra-file features/scaler_model.pkl --expected-plan-id PLAN_ID --json
```

If conditions change, review a new preview. Record the returned release
operation ID for [delivery diagnostics](#diagnose-a-failed-delivery).
For deployment options, see [publication and deployment](architecture.md#publication-and-deployment).

### Load a complete group

The scikit-learn service reads both files from the same verified group. Decode them inside the context. The paths point to temporary files.

```python
import pickle
from aigear import AssetManager


def load_models():
    with AssetManager.from_config("logistic_regression") as assets:
        with assets.read_release_files() as group:
            scaler = pickle.loads(group.files["scaler_model.pkl"].read_bytes())
            model = pickle.loads(group.files["logistic_regression.pkl"].read_bytes())
            release_id = getattr(group.manifest, "operation_id", None)
            return scaler, model, release_id
```

On GCS, `read_release_files()` checks the pipeline identity and any `AIGEAR_RELEASE_ID` supplied by the deployment. Expose the loaded operation ID as `ModelService.aigear_release_id` for the gRPC response trailer. Local snapshots can lack a release operation ID.

For callers that only need paths, `assets.release_files_path(*names)` pins the first read of each prefix until the manager closes. One name returns a path, multiple names return a tuple in argument order, and no names returns a read-only mapping. Use a fresh manager to load a later release.

Only deserialize trusted artifacts. During a reload, switch to the new pair
after both objects decode successfully. On initial load, a failure should
keep the service unready. Local loading includes every registered file by
basename and rejects duplicate names. GCS loading includes only the
published group.

### Roll back a deployed model

Preview with `aigear-assets rollback --version VERSION --dry-run --json` and check the target, backup root and file group. Apply the reviewed plan with `--expected-plan-id PLAN_ID` in place of `--dry-run`. A rollback updates the release bucket. Existing Pods retain their loaded objects.

For managed GKE serving, schedule a deployment-only job with `--scope single --step_names model_service` against the restored release. Use a separate job name so the recurring training job keeps its original queue. A full job with deployment expects the release root to match its own new Run ID. After rollout, verify both the release operation ID and a prediction that distinguishes the two models.

## Retention and cleanup

### Retire older snapshots

On GCS, [`train_bucket.keep_latest`](configuration.md#211-storage-bucket-bucket)
controls how many recent snapshots to keep per pipeline version. The scaffold
sets it to five. Omit it or set it to `null` to disable automatic retirement.
A successful training run needs a committed, sealed snapshot for retirement
to run. Registration after successful completion can also trigger the policy.
Failed runs, unregistered outputs and legacy settings skip automatic retirement.

The newest snapshots are selected by seal time, falling back to registration
time, then by descending Run ID. Active, unsealed and referenced snapshots
remain protected, so more than the configured count may remain. Retired
snapshots keep their upstream references. Retirement leaves releases intact.

Preview the effect of keeping three snapshots without changing the policy.

```python
from aigear import AssetManager

with AssetManager.from_config("logistic_regression") as assets:
    print(assets.retire(keep_latest=3, dry_run=True))
```

An explicit count overrides the policy for one call. `assets.set_keep_latest(10)`
overrides the current run, including subsequent steps, or just the current
handle outside a run. `assets.set_keep_latest(None)` resets that override.
Omit the count in `retire()` to use the effective policy. Passing `None`
directly to `retire` is invalid. **Calling `retire` without `dry_run=True`
moves eligible snapshots immediately.**

In a scheduled run, the final VM checks for terminal success after publishing
its callback. It needs the matching SDK, training bucket and permissions.
A maintenance timeout leaves the training result intact. Check
`asset_auto_retire_failed` or `asset_retention_probe_failed` and review
`assets.retire(dry_run=True)` before retrying.

### Restore a snapshot or workspace

Restore a retired snapshot in two stages. Use `assets.restore(run_id, target="assets")`
to move it from trash back into the snapshot collection. This preserves the
original registration time, producer identities and sealed state. If you also
need the files in the workspace, use `assets.restore(run_id, target="running")`
to copy the sealed snapshot from the collection. The snapshot remains available.
Retry an interrupted operation with the same run ID and target.

Restoring the workspace requires an idle version with no active readers.
A run waiting for another VM still owns the workspace. The restore replaces
the managed file set, removing previously managed files absent from the
snapshot. It leaves untracked files alone. Producer identities and historical
inputs remain intact. The workspace revision and object generations change,
`last_run_id` is cleared and the replay watermark is retained. Restored
objects do not inherit trash Custom-Time.

Workspace restoration leaves the serving release unchanged. To change the
deployed model, [roll back the release](#roll-back-a-deployed-model).

### Purge trash

The retention clock starts when a snapshot moves to trash. The SDK records
the same UTC `retired_at` as Custom-Time on the files and manifest, even
across retries. Purge uses the greater of `older_than_days` and
`train_bucket.trash_retention_days`, which defaults to 30. Reaching this age
does not trigger deletion. Preview the candidate set first.

```sh
aigear-assets purge-trash --version logistic_regression --older-than-days 30 --json
```

Review the candidates and outstanding references before deleting files.
**Purged snapshots cannot be restored through Aigear.** To execute the
reviewed operation, repeat the command with `--execute`. The corresponding
Python method is `assets.purge_trash(older_than_days=30, dry_run=True)`.
Set `dry_run=False` only for deletion.

## Recovery

Start with the operation type and the identifier returned by the original
command. Keep manifests, journals and ownership records intact. Confirm the
original worker has stopped before taking over. Elapsed time alone cannot
establish that a worker stopped.

| Interrupted work | Next step |
| --- | --- |
| Workflow or deployment | Inspect the Run ID and [allowed recovery actions](troubleshooting-logs.md#recover-an-interrupted-run). |
| Manual registration | [Reconcile the import journal](#recover-interrupted-manual-imports) before creating a new snapshot. |
| Publication or rollback | [Inspect the delivery](#diagnose-a-failed-delivery) using its operation ID. |
| Retirement, restore or purge | [Resume the storage operation](#resume-storage-maintenance) with the original parameters. |
| Local copy or migration | [Preserve the local metadata](#recover-interrupted-local-operations) and check the file identity. |

### Recover interrupted manual imports

Before uploading, the SDK saves a per-import journal under
`runtime/manual-imports/<version>/`. The next manual registration checks
these journals automatically, then creates a new snapshot for the new call.
To recover without starting another import, run the following from the same
workspace with the same bucket configuration.

```python
from aigear import AssetManager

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

### Diagnose a failed delivery

Save the delivery `operation_id` and query `aigear-assets status --version VERSION --operation-id OP_ID --json`. Inspect `phase`, `recoverable`, `owner` and `backup_available`. A delivery ID identifies a publication or rollback. A Run ID identifies the pipeline execution. A plan ID protects a preview against changed inputs.

| JSON error | What to check |
| --- | --- |
| `INVALID_ARGUMENT` or `VALIDATION_FAILED` | Confirm the version, asset ID, release prefix and exact extra file paths. |
| `SOURCE_MISSING` or `INTEGRITY_FAILED` | Inspect the sealed snapshot, producer references, object generations and checksums. Preserve evidence of missing or changed data. |
| `PLAN_CONFLICT` or `GENERATION_CONFLICT` | Inspect the active operation before creating a fresh preview. Discard stale plan IDs. |
| `OWNERSHIP_CONFLICT` or `OPERATION_PENDING` | Check the operation journal and confirm that the prior executor has stopped. Resume the same delivery when allowed. |
| `BACKUP_UNAVAILABLE` or `BACKUP_INTEGRITY_FAILED` | Verify the backup manifest and every recorded object. A first publication may have no previous release to restore. |
| `ACCESS_DENIED`, `STORAGE_ERROR` or `RELEASE_TOO_LARGE` | Check storage permissions and availability or reduce the selected file set and metadata as appropriate. |

Use `aigear-assets resume` only for a recoverable delivery. If a journal still records an owner, the CLI cannot supply the proof of termination. The Python method `assets.resume_release(operation_id, confirm_stopped=verify_owner)` accepts a callback that must independently verify the exact owner. Do not remove the journal or infer termination from elapsed time.

A delivery can finish before the workflow step commits. Check the journal
even if the step failed. Once the operation is recoverable and has no owner,
run `aigear-assets resume --version VERSION --operation-id OP_ID --json`.

### Resume storage maintenance

Check the operation ID, phase, cause and partial result in `OperationIncomplete`.
Inspect any conflicting generations before retrying. Snapshot queries are
read-only and cannot repair an interrupted transfer.

- **Retirement** verifies the destination before removing the original
  generations, with the manifest removed last. A retry reconciles any
  pending move before recalculating retention.
- **Restore** requires the same snapshot ID and target. Check for a newer
  run before retrying a workspace replacement.
- **Purge** resumes its recorded operation against the same workspace.
  Avoid manually deleting reference records or unfinished transfers.

For a stopped workspace reader, verify the exact token before using
`RunOwnership.recover_stopped_reader`. For an independent snapshot reader,
`assets.release_stopped_reader(asset_id, holder, confirm_stopped=verify_reader)`
requires the exact reader holder and a callback that verifies termination.

### Recover interrupted local operations

Keep the entire control directory on the same filesystem as the bucket.
Managed backup and migration copies use temporary files and small operation
records. On the next writable transaction, the local store checks SQLite
membership and the recorded file identity before removing an interrupted
copy. A completed deletion can be reconciled only for its original generation.
Preserve the control directory if a mismatch prevents recovery. Retry an
interrupted migration after resolving any conflicts. Empty directories left
by an earlier attempt are allowed. Existing destination files are protected.

File queries validate each matching producer once per query. POSIX metadata
checks can reuse the registered checksum when the file identity, size and
timestamps still match. Windows and older entries without this information
use the full checksum. Downloads and destructive operations verify content
independently.

## Advanced external input tracking

The [tutorial](tutorial.md#3-implement-the-pipeline) works without extra
tracking. When preprocessing calls `download()`, Aigear automatically records
which managed dataset it read. To also identify the original data that
`fetch_data` loaded from scikit-learn, record its external version.

### Record a source version

If your data source already provides an immutable snapshot ID, pass that ID
to `Assets.record_input()` after verifying which snapshot you read. For the
tutorial dataset, compute an ID from the feature values and labels instead.
Add these imports and the helper to `fetch_data/data_from_sklearn.py`.

```python
import hashlib

from aigear import Assets


def dataset_version(data):
    raw = data.data.astype("<f8").tobytes() + data.target.astype("<i8").tobytes()
    return "sha256:" + hashlib.sha256(raw).hexdigest()
```

Inside `fetch_data()`, immediately after `data = load_breast_cancer()`, add
the following two lines. Keep the existing file write and `upload()`.

```python
    actual = dataset_version(data)
    Assets.record_input("breast_cancer", version=actual)
```

`breast_cancer` is a source name you choose. `actual` identifies the data
this step read. The call saves metadata in the current step's manifest.
It does not store a copy of the source. Use it inside a managed workflow
step before snapshot registration. Keep credentials out of the metadata.

### Verify the same data on resume

For a run that may need to continue after an interruption, fix the input
version **before starting the run**. In this single-source example, the
requested version is the dataset hash. Add `import os` to the module and
define this function at module level.

```python
def resolve_input(version):
    actual = dataset_version(load_breast_cancer())
    if actual != version:
        raise ValueError("Requested dataset version is unavailable")
    return {"breast_cancer": actual}
```

Replace the two lines inside `fetch_data()` above with this check. It verifies
the data loaded by the worker even if the source changed after planning.

```python
    actual = dataset_version(data)
    expected = os.environ.get("AIGEAR_INPUT_VERSION")
    if expected is not None and expected != actual:
        raise ValueError("Dataset version changed")
    Assets.record_input("breast_cancer", version=actual)
```

Merge these fields into `pipelines.logistic_regression` in `env.json`.
Preserve the existing `fetch_data` parameters, resources and entry point.
The name in `external_inputs` must match both the resolver's key and the
name passed to `record_input()`.

```json
{
  "runtime": {
    "input_resolver": "src.pipelines.logistic_regression.fetch_data.data_from_sklearn.resolve_input"
  },
  "fetch_data": {
    "external_inputs": ["breast_cancer"]
  }
}
```

To obtain the version, run the following in a POSIX shell from the tutorial
project root. Use the same scikit-learn version wherever the resolver runs,
including the host that creates a scheduled job.

```sh
docker compose -f docker-compose-pl.yml run --build --rm -T pipeline_training \
    /opt/venv/pl/bin/python - <<'PY'
from sklearn.datasets import load_breast_cancer
from src.pipelines.logistic_regression.fetch_data.data_from_sklearn import dataset_version

print(dataset_version(load_breast_cancer()))
PY
```

| Execution | How to pin the run |
| --- | --- |
| Local | Pass the printed value as `AIGEAR_INPUT_VERSION` and the actual code revision as `AIGEAR_RUNTIME_REVISION` to the worker. With Compose, pass each variable using `run -e NAME=value`. |
| Scheduled | Set `runtime.input_version` to the printed value and pin each requested image by digest in `runtime.images`. Rebuild the changed images and update the Scheduler job before starting the run. |

If the recorded version differs from the plan or the resolver can no longer
verify the source, the runtime blocks continuation. A matching version is
only one prerequisite. Check [allowed recovery actions](troubleshooting-logs.md#recover-an-interrupted-run)
before using `resume`. Only opt into `runtime_replay: managed_pure` for a
local step that is safe to repeat and uses managed I/O exclusively.

## Migration from legacy versions

1. Back up the configuration, manifests, images and volumes. Finish pending
   operations with the original SDK and parameters. Stop legacy writers.
2. Move to nested [training and release bucket settings](configuration.md#211-storage-bucket-bucket).
   Remove both legacy bucket fields and regenerate typed configuration with
   `aigear-env-schema --generate --force` if used.
3. Upgrade manifest readers before enabling new writers. Upgrade the CLI,
   maintenance tools, Cloud Function, Scheduler jobs and worker images together.
   Before publishing a version 2 release, switch consumers to
   [verified group reads](#load-a-complete-group). Older releases can retain
   their original paths after rollback.
4. Use an isolated workspace or volume. Retrain to establish producer
   records and historical references. For an existing external model,
   [import its files explicitly](#register-a-manually-trained-model).
   An offline import cannot recreate historical reference ownership.
5. Verify the model and scaler against known predictions before switching
   traffic. Keep the old deployment available until verification succeeds.

### Map legacy feature paths

Legacy `AssetManagement(v, "feature", ...)` uses the singular category.
The built-in `AssetType.FEATURES` uses `features`. Keeping the singular
name in a new scope requires a custom enum.

| Previous relative key | New key | Published name |
| --- | --- | --- |
| dataset/breast_cancer.pkl | dataset/breast_cancer.pkl | excluded |
| feature/features_data.pkl | features/features_data.pkl | excluded |
| feature/scaler_model.pkl | features/scaler_model.pkl | scaler_model.pkl via extra_files |
| training/logistic_regression.pkl | training/logistic_regression.pkl | logistic_regression.pkl |

### Check bucket lifecycle rules

Before enabling retention, review existing trash and reference records.
Grant reads and conditional writes for reference controls under
`runtime/references/`. Historical readers need no write access to snapshot
files. Lifecycle maintenance requires bucket metadata permissions.

Run `aigear-infra --update` to check the configured bucket. Aigear does
not install a timed Delete rule. If the check identifies a legacy rule,
preview the proposed rule list with `merge_trash_lifecycle(current.rules, days)`.
Verify ownership of the exact rule before using
`bucket.ensure_trash_lifecycle(days, remove_legacy=True)` on the training
bucket. Recheck the metageneration and remaining rules. Stop if another
Delete rule overlaps managed storage.
