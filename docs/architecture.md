# Aigear architecture

Aigear runs Python pipeline steps in order and serves trained models over
gRPC. A project defines its steps, storage and service in [`env.json`](configuration.md).
The [scikit-learn tutorial](tutorial.md) uses one pipeline version,
`logistic_regression`, to train a classifier and serve it with the scaler
fitted during preprocessing.

## From training to prediction

The classifier needs the same feature transformation at inference time.
The training step registers a snapshot containing both artifacts. Local
serving loads the latest sealed snapshot. On Google Cloud, the project
publishes selected files to a release bucket for the service to load.

```mermaid
flowchart TD
    A["fetch_data"] -->|Dataset| B["preprocessing"]
    B -->|Scaled features| C["training"]
    B -->|Fitted scaler| D["Sealed snapshot"]
    C -->|Classifier| D
    D -->|Local load| E["Local gRPC service"]
    D -->|Publish selected files| F["GCS release bucket"]
    F -->|Load on Pod startup| G["gRPC service on GKE"]
```

The diagram follows the files. The training code explicitly calls
`register_snapshot()` after its last upload and then calls
`publish_model(extra_files=["features/scaler_model.pkl"])`. The extra file
is necessary because default publication selects files under `training/`.
Projects that require approval can [evaluate and publish](asset-management.md#evaluate-and-release)
the sealed snapshot separately.

| Identity | What it identifies | Where to check |
| --- | --- | --- |
| Pipeline version | A named configuration and its workspace | `pipelines` in `env.json` |
| Run ID | One execution across its requested steps | `aigear-task history` or `status` |
| Asset ID | A sealed snapshot. Pipeline snapshots use the Run ID. Manual imports receive their own ID. | `snapshot.asset_id` |
| Release operation ID | The publication or rollback that produced a release | Release manifest and optional `aigear-release-id` response trailer |
| Image digest | The container code and dependencies used by a deployment | The image reference in the Pod template |

## Local execution

The generated project has two images. The pipeline image runs
`aigear-task workflow`. The service image runs `aigear-task grpc`. Each has
its own Python environment, and both use the [same dependency lock](dependency-management.md).

1. The workflow command runs entries with a `pipeline_step` in configuration
   order under one Run ID. With `--step`, it runs just the selected step,
   which needs its upstream inputs to be available.
2. Each step reads committed inputs and stages its outputs through
   [`AssetManager`](asset-management.md#write-outputs-inside-a-step). The runtime
   tracks which step produced each file. Rerunning a producer invalidates
   dependent outputs so an old feature set cannot silently stand in for a new one.
3. With `aigear.gcp.bucket.on=false`, both containers share the entire
   `asset/` directory, including the hidden `.aigear-local/` metadata.
   Publication returns `skipped`. Start the service after registration so
   `read_release_files()` can load the sealed snapshot.

The execution environment and storage backend are separate choices. A
workflow launched from a developer machine can also use GCS when the bucket
is enabled and the process has credentials.

## Scheduled execution on Google Cloud

The [Scheduler command](cli-reference.md#aigear-scheduler) writes an ordered
list of tasks into a Cloud Scheduler job. The job captures step settings and
image references when created or updated. Editing a local `env.json` leaves
an existing job unchanged.

```mermaid
sequenceDiagram
    participant S as Cloud Scheduler
    participant P as Pub/Sub
    participant F as Cloud Function
    participant T as Training bucket
    participant V as Compute Engine VM
    S->>P: Publish the requested tasks
    P->>F: Deliver the request through Eventarc
    loop Each requested step in order
        F->>T: Reserve the step attempt
        F->>V: Start a VM for this step
        V->>T: Claim the attempt
        V->>V: Run the step or deploy the service
        V->>T: Commit the step
        V->>P: Publish completion and remaining tasks
        P->>F: Deliver the callback
        F->>T: Verify the committed step and remaining plan
    end
    F->>T: Finalize the run and archive its summary
```

This is the successful path. Each iteration uses a temporary VM. The
Cloud Function checks the callback against the active run and attempt
before dispatching the next step. The run keeps ownership of the workspace
between VMs. A failed or unconfirmed step stops normal progression.

The training bucket holds the current workspace under `running/<version>/`,
sealed snapshots under `assets/<version>/` and run summaries under
`runtime/<version>/runs/<run_id>/summary.json`. The workspace manifest
records ownership and committed steps. Conditional writes prevent a stale
worker from replacing a newer workspace state. Use [run status and logs](troubleshooting-logs.md#find-the-execution)
to inspect progress.

## Publication and deployment

Publication changes the files available in the release bucket. A running
service keeps the objects it already loaded. For example, if run B publishes
a new classifier while Pods still serve release A, predictions can continue
to use A until those Pods reload or are replaced.

The scheduled deployment path has three checks.

1. **Select the release.** The Scheduler includes `model_service` only when
   requested and `model_service.release` is true. In a full run, the deployment
   VM requires a committed release whose root asset belongs to this run.
   A deployment-only job can use an existing release, including a
   [restored release](asset-management.md#roll-back-a-deployed-model).
2. **Bind the image and model.** The VM extracts the environment's Kubernetes
   manifest from the service image, sets the image digest and injects the
   release operation ID as `AIGEAR_RELEASE_ID` into the Pod template. It
   applies the manifest, waits for Deployment readiness and checks the
   release again before committing the step.
3. **Load and verify.** At startup, the tutorial service calls
   [`read_release_files()`](asset-management.md#load-a-complete-group).
   The reader checks the expected release ID when supplied. The service
   decodes the scaler and classifier together before the temporary paths expire.

Once the deployment is ready, send a known prediction and check its release
trailer. A successful gRPC Health probe establishes readiness. The prediction
checks the model's behavior. The default scaffold shares port 50051 for both.
The tutorial dedicates 50052 to Health and enables a headless `-rr` Service
for clients that route directly to Ready Pods. See [serving diagnostics](troubleshooting-logs.md#verify-sklearn-serving).

## Interrupted runs

Start with `aigear-task status --version VERSION --run-id RUN_ID --json`.
Check the committed steps, blockers and allowed actions. A missing callback
can leave a step committed even when the next VM never starts.

| Observed state | Next step |
| --- | --- |
| The run finished but its summary is missing | Preview `recover` to repair the archive. |
| A step committed but the next VM never started | Check that the previous VM stopped and the saved plan has immutable inputs and image digests. Preview `resume` if allowed. |
| A Kubernetes apply returned an uncertain result | Use `recover --verify-deployment` to compare the recorded intent with live resources before considering another deployment. |
| A publication or rollback was interrupted | Inspect the [delivery operation](asset-management.md#diagnose-a-failed-delivery) with its operation ID. |

Automatic recovery is off by default. Enabling `runtime.auto_recover` allows
an external caller to invoke `aigear-task inspect --apply` for limited repairs
and verified handoffs. It creates no timer and cannot restart a model fit
from a training checkpoint. Review the [recovery procedure](troubleshooting-logs.md#recover-an-interrupted-run)
before applying a plan.
