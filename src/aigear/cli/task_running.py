import argparse
import json
import sys
import os
import time
from aigear.common.config import AigearConfig, PipelinesConfig
from aigear.common.lifecycle_log import emit_lifecycle_log
from aigear.common.logger import Logging
from aigear.common.loading_module import LoadModule
from aigear.common.run_log_context import RunLogContext
from aigear.common.asset_runtime import managed_worker, run_local_pipeline, workflow_step
from aigear.service.grpc.grpc_service import grpc_service


def _event(*args, **kwargs):
    try:
        emit_lifecycle_log(*args, **kwargs)
    except Exception:
        pass


def run_workflow(pipeline_version: str, step_name: str) -> bool:
    aigear_config = AigearConfig.get_config()
    ctx = RunLogContext.install_from_env(
        gcp_logging=aigear_config.gcp.logging,
        project_id=aigear_config.gcp.gcp_project_id,
    )
    logger = Logging(log_name=__name__).for_task()
    try:
        pipeline_config = PipelinesConfig.get_version_config(pipeline_version)
        if not pipeline_config:
            logger.error(f"No config found for version: {pipeline_version}")
            return False
        expected_steps = [name for name, settings in pipeline_config.items()
                          if isinstance(settings, dict) and settings.get("pipeline_step")]
        if not step_name and expected_steps:
            try:
                def execute(name):
                    module_path = pipeline_config[name]["pipeline_step"]
                    LoadModule(module_path).load_module()(pipeline_version=pipeline_version)

                run_local_pipeline(pipeline_version, aigear_config, expected_steps, execute, training_step=pipeline_config.get("runtime", {}).get("training_step", "training"))
                return True
            except Exception as exc:
                logger.error(f"Error while executing pipeline {pipeline_version}: {exc}")
                return False
        module_path = pipeline_config.get(step_name, {}).get("pipeline_step")
        if not module_path:
            logger.error(
                f"No pipeline_step found for step '{step_name}' "
                f"in version '{pipeline_version}'"
            )
            return False

        step_started_at: float | None = None
        business_returned = False
        try:
            with workflow_step(pipeline_version, step_name, aigear_config, training_step=pipeline_config.get("runtime", {}).get("training_step", "training"),
                               expected_steps=expected_steps) as execute:
                if not execute:
                    return True
                if ctx:
                    step_started_at = time.monotonic()
                    _event("pipeline_step_started", ctx)
                if execute:
                    function_module = LoadModule(module_path).load_module()
                    function_module(pipeline_version=pipeline_version)
                    business_returned = True
            if ctx:
                extra: dict[str, int] = {}
                if step_started_at is not None:
                    extra["duration_ms"] = int(
                        (time.monotonic() - step_started_at) * 1000
                    )
                _event(
                    "pipeline_step_finished",
                    ctx,
                    extra=extra or None,
                )
            return True
        except Exception as e:
            if ctx and step_started_at is not None:
                extra = {
                    "error_message": str(e),
                    "error_type": type(e).__name__,
                    "failure_layer": "pipeline",
                }
                if step_started_at is not None:
                    extra["duration_ms"] = int(
                        (time.monotonic() - step_started_at) * 1000
                    )
                extra["failure_stage"] = "commit" if business_returned else "pipeline_step"
                _event("pipeline_step_unconfirmed" if business_returned else "pipeline_step_failed", ctx, extra=extra)
            logger.error(f"Error while executing {module_path}: {e}")
            return False
    finally:
        RunLogContext.clear()


def get_argument() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    workflow_parser = subparsers.add_parser(
        "workflow", help="Run a pipeline step function"
    )
    workflow_parser.add_argument(
        "--version", default="", help="Version of the pipeline"
    )
    workflow_parser.add_argument(
        "--step",
        default="",
        help="Step name (e.g. fetch_data). "
        "Omit to run all configured workflow steps in order.",
    )

    workflow_parser.add_argument("--idempotency-key")
    inspect_parser = subparsers.add_parser("inspect", help="Check once for scheduled recovery")
    inspect_parser.add_argument("--version", required=True)
    inspect_parser.add_argument("--apply", action="store_true")
    inspect_parser.add_argument("--json", action="store_true")
    for name in ("status", "history", "recover", "resume"):
        command = subparsers.add_parser(name)
        command.add_argument("--version", required=True)
        command.add_argument("--json", action="store_true")
        if name == "history":
            command.add_argument("--limit", type=int, default=20)
            command.add_argument("--before")
        else:
            command.add_argument("--run-id", required=name != "status")
        if name in ("recover", "resume"):
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--apply", action="store_true")
            mode.add_argument("--dry-run", action="store_true")
            command.add_argument("--plan-id")
            if name == "recover":
                command.add_argument("--verify-deployment", action="store_true")

    grpc_parser = subparsers.add_parser("grpc", help="Run a gRPC model service")
    grpc_parser.add_argument("--version", default="", help="Version of the pipeline")

    args = parser.parse_args()
    if args.subcommand in ("recover", "resume") and args.apply != bool(args.plan_id):
        parser.error("--apply and --plan-id must be supplied together")
    return args


def runtime_command(args):
    from aigear.management.pipeline_runtime import PipelineRuntime, digest
    from aigear.management.asset_errors import ExecutionConflict, OperationIncomplete
    from aigear.common.schema.bucket_schema import ObjectNotFound

    try:
        runtime = PipelineRuntime(args.version)
        if args.subcommand in ("status", "resume", "inspect", "recover", "workflow"):
            def resolve(version):
                settings = PipelinesConfig.get_version_config(args.version).get("runtime", {})
                return LoadModule(settings["input_resolver"]).load_module()(version)
            runtime.input_resolver = resolve
        if args.subcommand == "status":
            result = runtime.status(args.run_id)
        elif args.subcommand == "history":
            result = runtime.history(args.limit, before=args.before)
        elif args.subcommand == "inspect":
            settings = PipelinesConfig.get_version_config(args.version).get("runtime", {})
            if args.apply and settings.get("auto_recover") is not True:
                raise OperationIncomplete("Automatic recovery disabled", phase="inspect")
            result = runtime.inspect(apply=args.apply)
        elif args.subcommand == "resume" and runtime.status(args.run_id).get("executor_type") == "cloud":
            result = runtime.resume(args.run_id, plan_id=args.plan_id)
        elif args.subcommand == "recover":
            result = runtime.recover(args.run_id, plan_id=args.plan_id, verify_deployment=args.verify_deployment)
        else:
            revision = os.environ.get("AIGEAR_RUNTIME_REVISION")
            inputs = os.environ.get("AIGEAR_INPUT_VERSION")
            if not revision or not inputs or os.environ.get("AIGEAR_OWNER_TOKEN") or os.environ.get("AIGEAR_STEP_ATTEMPT_TOKEN"):
                raise OperationIncomplete("Fixed local revision and inputs required", phase="plan")
            config = PipelinesConfig.get_version_config(args.version)
            expected = [name for name, settings in config.items()
                        if isinstance(settings, dict) and settings.get("pipeline_step")]
            if args.subcommand == "resume":
                state = runtime.status(args.run_id)
                requested = state["requested_steps"]
                scope = state["scope"]
            else:
                requested = [args.step] if args.step else expected
                scope = "single" if args.step else "full"
            if not requested or any(step not in expected for step in requested):
                raise ExecutionConflict("Missing configured steps", phase="plan")
            fingerprint = digest([args.version, config, revision, inputs, scope, requested, expected])

            def execute(name):
                LoadModule(config[name]["pipeline_step"]).load_module()(pipeline_version=args.version)

            if args.subcommand == "resume":
                result = runtime.resume(args.run_id, fingerprint=fingerprint, execute=execute, plan_id=args.plan_id)
            else:
                status = run_local_pipeline(args.version, runtime.config, requested, execute, training_step=config.get("runtime", {}).get("training_step", "training"),
                                            fingerprint=fingerprint, key=args.idempotency_key,
                                            replayable_steps=[step for step in requested
                                                              if config[step].get("runtime_replay") == "managed_pure"],
                                            expected_steps=expected, scope=scope,
                                            versions=dict(code_revision=revision, input_version=inputs,
                                                          config_digest=digest(config),
                                                          sources=resolve(inputs) if config.get("runtime", {}).get("input_resolver") else {},
                                                          required_inputs={name: config[name]["external_inputs"] for name in requested
                                                                           if config[name].get("external_inputs")}))
                result = {"status": status}
        print(json.dumps(result, ensure_ascii=False, indent=None if getattr(args, "json", False) else 2))
        if args.subcommand == "workflow" and result["status"] != "succeeded":
            raise SystemExit(1 if result["status"] == "failed" else 3)
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__, "phase": getattr(exc, "phase", None)}), file=sys.stderr)
        if isinstance(exc, ExecutionConflict):
            raise SystemExit(3)
        if isinstance(exc, OperationIncomplete):
            raise SystemExit(4)
        if isinstance(exc, ObjectNotFound):
            raise SystemExit(5)
        raise SystemExit(1)



def task_run() -> None:
    project_root = os.getcwd()
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    args = get_argument()
    if managed_worker() and args.subcommand in ("workflow", "resume", "recover", "inspect"):
        if args.subcommand != "workflow" or not args.step or getattr(args, "idempotency_key", None):
            raise SystemExit(3)
        if not run_workflow(args.version, args.step):
            raise SystemExit(1)
        return
    if args.subcommand in ("status", "history", "recover", "resume", "inspect") or (
        args.subcommand == "workflow" and (getattr(args, "idempotency_key", None)
                                           or (os.environ.get("AIGEAR_RUNTIME_REVISION") and os.environ.get("AIGEAR_INPUT_VERSION")))
    ):
        runtime_command(args)
    elif args.subcommand == "workflow":
        if not run_workflow(args.version, args.step):
            raise SystemExit(1)
    elif args.subcommand == "grpc":
        pipeline_config = PipelinesConfig.get_version_config(args.version)
        model_class_path = (
            pipeline_config.get("model_service", {}).get("model_class_path")
            if pipeline_config
            else None
        )
        grpc_service(args.version, model_class_path)
