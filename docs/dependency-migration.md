# Move an existing project to uv manually

Existing environments remain under your control. Start on a branch and
record a working image tag, package versions and a representative model
prediction. Keep the original dependency files until verification is complete.

1. Create a **separate** project with `aigear-init --name workspace_reference`
   using the desired published Aigear version. Use a fresh directory.
2. Copy its `uv_env/` into the project you are migrating. Compare the
   Dockerfiles, Compose files and ignore rules before applying changes.
   Preserve custom OS packages, entry points, environment names and secrets handling.
3. Review the training and serving requirements. Put shared constraints and
   model-loading libraries in the root project. Put each role's direct packages
   in the corresponding member. Resolve conflicting pins explicitly.
   Translate private sources and local paths separately.
4. Run `uv lock --project uv_env` and `uv lock --project uv_env --check`.
   Compare the resolved versions with the working environment.
5. Use the reference Dockerfiles to replace the installation steps. Include
   the full workspace in both builds and retain the paths referenced by
   `venv_pl` and `model_service.venv_ms`. Verify the Cloud Build context too.
6. Build both images. Load the saved model, compare its prediction with the
   baseline, then train a new model and serve it. Check all pipeline versions.
7. Remove obsolete requirements and references once all consumers have
   switched. Commit the manifests, lock and build configuration together.

If verification fails, revert the migration changes together and redeploy
the recorded image tags with the matching model. See the
[dependency guide](dependency-management.md) for commands and optional wheels.
