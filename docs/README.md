# Aigear documentation

Start with the [scikit-learn tutorial](tutorial.md) to train a classifier and
send a gRPC prediction from your machine. The local walkthrough uses Python
3.12, uv and Docker Compose. You can stop after the [first prediction](tutorial.md#4-train-and-serve-locally)
or continue to [Kubernetes](tutorial.md#5-deploy-to-docker-desktop-kubernetes)
and [scheduled runs on Google Cloud](tutorial.md#6-schedule-a-staging-run-on-gcp).

## Build and configure a pipeline

| Task | Guide |
| --- | --- |
| Understand how a run becomes a deployed model | [Architecture](architecture.md) |
| Configure storage, pipeline steps, scheduling and gRPC | [Configuration reference](configuration.md) |
| Find a command, its options and examples | [CLI reference](cli-reference.md) |
| Share packages across training and serving images | [Dependency management](dependency-management.md) |
| Move an existing project to uv | [Migration steps](dependency-management.md#migrate-an-existing-project-to-uv) |
| Read inputs, write outputs and register snapshots | [Asset management](asset-management.md) |
| Verify external data versions before resuming a run | [Advanced external input tracking](asset-management.md#advanced-external-input-tracking) |
| Upgrade existing datasets, features and models | [Asset migration](asset-management.md#migration-from-legacy-versions) |

## Operate a deployed pipeline

| Task | Guide |
| --- | --- |
| Publish, load or roll back a model | [Model releases](asset-management.md#model-release) |
| Review storage retention and purge eligible snapshots | [Retention and cleanup](asset-management.md#retention-and-cleanup) |
| Trace a failed step or recover an interrupted run | [Troubleshooting](troubleshooting-logs.md) |
| Check predictions and routing after a rollout | [Verify serving](troubleshooting-logs.md#verify-sklearn-serving) |

These guides describe the code in this revision. Run `python -m pip show aigear`
to identify your installed version. When using a published release, consult
the corresponding repository tag if available.
