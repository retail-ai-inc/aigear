import argparse
import sys
import os
import time
from aigear.common.config import AigearConfig, PipelinesConfig
from aigear.common.lifecycle_log import emit_lifecycle_log
from aigear.common.logger import Logging
from aigear.common.loading_module import LoadModule
from aigear.common.run_log_context import RunLogContext
from aigear.common.asset_runtime import run_local_pipeline, workflow_step
from aigear.service.grpc.grpc_service import grpc_service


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

                run_local_pipeline(pipeline_version, aigear_config, expected_steps, execute)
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
        try:
            if ctx:
                step_started_at = time.monotonic()
                emit_lifecycle_log("pipeline_step_started", ctx)
            with workflow_step(pipeline_version, step_name, aigear_config,
                               expected_steps=expected_steps) as execute:
                if execute:
                    function_module = LoadModule(module_path).load_module()
                    function_module(pipeline_version=pipeline_version)
            if ctx:
                extra: dict[str, int] = {}
                if step_started_at is not None:
                    extra["duration_ms"] = int(
                        (time.monotonic() - step_started_at) * 1000
                    )
                emit_lifecycle_log(
                    "pipeline_step_finished",
                    ctx,
                    extra=extra or None,
                )
            return True
        except Exception as e:
            if ctx:
                extra = {
                    "error_message": str(e),
                    "error_type": type(e).__name__,
                    "failure_layer": "pipeline",
                }
                if step_started_at is not None:
                    extra["duration_ms"] = int(
                        (time.monotonic() - step_started_at) * 1000
                    )
                emit_lifecycle_log("pipeline_step_failed", ctx, extra=extra)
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

    grpc_parser = subparsers.add_parser("grpc", help="Run a gRPC model service")
    grpc_parser.add_argument("--version", default="", help="Version of the pipeline")

    return parser.parse_args()


def task_run() -> None:
    project_root = os.getcwd()
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

    args = get_argument()
    if args.subcommand == "workflow":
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
