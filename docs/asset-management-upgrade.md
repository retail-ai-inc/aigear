# Upgrade to managed asset scopes

Upgrade every manifest reader first, including the scheduler, maintenance tools,
CLI, training images and prediction services. Old readers may reject a workspace
as soon as an extended category appears. Finish pending runs and operations
using their original plan. Keep the old images, manifests and volumes intact.

## Choose the backend

Set `aigear.gcp.bucket.on` in env.json. Both modes use the configured training
bucket. Share the entire local `asset/` volume, including `.aigear-local/`.
SQLite file locking must work across all writers. Different containers can
mount the same volume under different paths. Never copy just the visible files.

Inside a managed step, create a scope for each category. A scope binds a fixed
category. The manager holds no current category.

```python
from aigear import AssetManager, AssetType

with AssetManager.from_config("v1") as assets:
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

## Load a consistent model group

Hold one reader token until both files have been decoded. For example, given
a trusted model loader, load the complete pair before updating the service.

```python
def load_pair(version, load_model):
    with AssetManager.from_config(version) as assets, assets.read_session():
        scaler = load_model(assets.switch("features").download("scaler_model.pkl"))
        model = load_model(assets.switch("training").download("logistic_regression.pkl"))
        return scaler, model
```

Nested reads on the same manager and thread share the outer token. Exceptions
release it. A forcibly terminated process cannot run cleanup. Confirm that
the reader has stopped before using the existing stopped-reader recovery API.
Only managed writers participate in this protocol. Do not modify the volume
directly while the service is loading.

Use `download` for reads after step commit. In GCS mode each call fetches the
pinned generation. Consume paths before the step or manager exits. Locally the
returned file is the current output and may be overwritten on the next run.
Treat it as read-only and load models after training. An interrupted writer
invalidates its outputs. Confirm the worker stopped before recovery, then rerun
the failed step. Never take over solely on the basis of elapsed time.

## Recover interrupted local operations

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
independently. The scoped API no longer exposes a public bucket client.

| Operation | Local | GCS |
| --- | --- | --- |
| Current | asset/B/V/TYPE/FILE | gs://B/running/V/TYPE/FILE |
| Explicit register | asset/B/assets/V/RUN/TYPE/FILE | gs://B/assets/V/RUN_TIMESTAMP/TYPE/FILE |
| List | Committed backups | Snapshots, optionally trash |
| Restore, retire, publish, rollback | skipped, local_mode | Version-fenced operations |

Register after the final training upload or after training commits. No local backup is created
automatically. Re-registering identical content reuses the backup. Keep
checkpoint, metrics and report files outside training. The default release
contains every valid training member, with explicit extras flattened by name.
Only deploy when the result status is completed. Use `assets.register_snapshot()` to seal the run, `assets.publish_model()` to publish it and `assets.rollback_release()` to restore the previous release.
Use `assets.release_files_path()` inside the AssetManager context
for a verified group of local paths. Load the entire group before switching
the serving reference. The legacy bytes reader remains available.

## Existing projects

New categories are dataset, features, training, checkpoint, metrics and report.
A nonempty StrEnum passed as `asset_type_enum` replaces that set for the session.
Keep values stable. Existing `AssetManagement(v, "feature", ...)` reads feature.
Only explicit custom declarations enable feature through the new API.

For sklearn, retrain in a fresh volume or isolated cloud workspace. Compare
predictions before switching the training and service images together.

| Previous relative key | New key | Published name |
| --- | --- | --- |
| dataset/breast_cancer.pkl | dataset/breast_cancer.pkl | excluded |
| feature/features_data.pkl | features/features_data.pkl | excluded |
| feature/scaler_model.pkl | features/scaler_model.pkl | scaler_model.pkl via extra_files |
| training/logistic_regression.pkl | training/logistic_regression.pkl | logistic_regression.pkl |

Use `assets.publish_model(extra_files=["features/scaler_model.pkl"])` to include all training files. To publish only named files, use `assets.publish_model(files=["training/logistic_regression.pkl", "features/scaler_model.pkl"])` instead.
For rollback use `assets.rollback_release()` or point the service to the previous
validated deployment. Keep the upgraded readers for mixed-category manifests.

For version 2 release groups, upgrade every consumer to `assets.release_files_path()`
or `read_release` before the first new publish. Finish any version 1 pending
operation with its original parameters. Stop legacy writers on that target.
The new publisher uses a bucket-wide prefix registry and an independent
operation journal. See the [release runbook](asset-release-operations.md).

## Isolate previous formats

Keep previous volumes and bucket prefixes separate. Old snapshots have no
reference records. Start a fresh workspace and retrain before enabling
registration or retention. An offline import cannot establish historical
reference ownership.

For models trained outside a pipeline, [import local files or a directory](asset-release-operations.md#register-a-manually-trained-model) with `register_snapshot(files=...)` or `register_snapshot(directory=...)`. Pass the returned asset ID to `publish_model()`.

Manual imports now require list, read, write and delete access to the training bucket journal under `runtime/manual-imports/<version>/`. See [manual recovery](asset-release-operations.md#recover-interrupted-manual-imports) for retry and cleanup behavior.
