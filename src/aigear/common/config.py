from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Type, TypeVar

from pydantic import BaseModel

from aigear.common.dynamic_type import DataModelType, InputFileType, generate_schema
from aigear.common.logger import Logging
from aigear.common.schema.config_schema import Bucket, Config

T = TypeVar("T", bound=BaseModel)
logger = Logging(log_name=__name__).console_logging()

_env_override = os.environ.get("AIGEAR_ENV_PATH")
ENV_PATH = Path(_env_override) if _env_override else Path.cwd() / "env.json"


def _load_bucket(value) -> Bucket:
    legacy = isinstance(value, dict) and {
        "bucket_name", "bucket_name_for_release"
    }.issubset(value)
    if legacy:
        value = dict(value)
        value["train_bucket"] = {"bucket_name": value.pop("bucket_name")}
        value["release_bucket"] = {"bucket_name": value.pop("bucket_name_for_release")}
    bucket = Bucket.model_validate(value)
    if legacy:
        # Old projects keep their bucket behavior and skip trash management.
        bucket.train_bucket.trash_retention_days = None
    return bucket


# ─── Raw config loader ───────────────────────────────────────────────────────


def _load_raw(env_path: Path = ENV_PATH) -> dict:
    """
    Load and return the raw env.json as a dict.
    Raises FileNotFoundError if the file does not exist.
    """
    if not env_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {env_path}")
    with open(env_path, "r", encoding="utf-8") as f:
        return json.load(f)


# ─── Unified config ──────────────────────────────────────────────────────────


def validate_runtime(cfg):
    options = cfg.get("runtime", {})
    if not isinstance(options, dict) or set(options) - {"images", "input_version", "training_step", "auto_recover", "input_resolver"}:
        raise ValueError("Unknown pipeline runtime setting")
    for key in ("training_step", "input_version", "input_resolver"):
        if key in options and (not isinstance(options[key], str) or not options[key].strip()):
            raise ValueError(f"Invalid runtime {key}")
    if "auto_recover" in options and type(options["auto_recover"]) is not bool:
        raise ValueError("Invalid automatic recovery setting")
    images = options.get("images", {})
    if not isinstance(images, dict) or any(step not in cfg or not isinstance(image, str) or not image.strip()
                                           for step, image in images.items()):
        raise ValueError("Invalid step images")
    if "idempotency_key" in cfg.get("scheduler", {}):
        raise ValueError("Recurring jobs cannot reuse a constant idempotency key")


class AppConfig:
    """
    Single entry point for all configuration access.

    Loads env.json once and exposes typed accessors for each section.
    All methods are classmethods — no instantiation needed.

    Sections:
        AppConfig.project_name()          → str
        AppConfig.environment()           → str
        AppConfig.aigear()                → Config  (validated Pydantic model)
        AppConfig.pipelines()             → dict    (full pipelines block)
        AppConfig.pipeline(version)       → dict    (single pipeline version)
        AppConfig.raw()                   → dict    (entire env.json, unvalidated)
        AppConfig.raw_as(model)           → T       (entire env.json as Pydantic model)
        AppConfig.generate_env_schema(…)  → None    (generates Pydantic schema file)
    """

    _raw: dict | None = None
    _aigear: "Config | None" = None

    @classmethod
    def _ensure_loaded(cls) -> dict:
        if cls._raw is None:
            cls._raw = _load_raw()
        return cls._raw

    # ── Top-level fields ─────────────────────────────────────────────────────

    @classmethod
    def project_name(cls) -> str | None:
        return cls._ensure_loaded().get("project_name")

    @classmethod
    def environment(cls) -> str | None:
        return cls._ensure_loaded().get("environment")

    # ── aigear section ───────────────────────────────────────────────────────

    @classmethod
    def aigear(cls) -> Config:
        """Return the validated aigear config as a typed Pydantic model."""
        if cls._aigear is None:
            value = cls._ensure_loaded().get("aigear", {})
            gcp = value.get("gcp") if isinstance(value, dict) else None
            if isinstance(gcp, dict) and "bucket" in gcp:
                gcp = {**gcp, "bucket": _load_bucket(gcp["bucket"])}
                value = {**value, "gcp": gcp}
            cls._aigear = Config.model_validate(value)
        return cls._aigear

    # ── pipelines section ────────────────────────────────────────────────────

    @classmethod
    def pipelines(cls) -> dict:
        """Return the full pipelines block."""
        return cls._ensure_loaded().get("pipelines", {})

    @classmethod
    def pipeline(cls, version: str) -> dict:
        """
        Return the config for a single pipeline version.

        Example:
            AppConfig.pipeline("logistic_regression")
            → {"scheduler": {...}, "fetch_data": {...}, ...}
        """
        cfg = cls.pipelines().get(version)
        if cfg is None:
            logger.warning(f"Pipeline version '{version}' not found in config.")
            return {}
        validate_runtime(cfg)
        return cfg

    # ── Raw access ───────────────────────────────────────────────────────────

    @classmethod
    def raw(cls) -> dict:
        """Return the entire env.json as an unvalidated dict."""
        return cls._ensure_loaded()

    @classmethod
    def raw_as(cls, model: Type[T]) -> T:
        """Validate bucket policy before loading a project-specific schema."""
        raw = cls._ensure_loaded()
        aigear = raw.get("aigear")
        gcp = aigear.get("gcp") if isinstance(aigear, dict) else None
        if isinstance(gcp, dict) and "bucket" in gcp:
            bucket = _load_bucket(gcp["bucket"])
            if bucket.train_bucket.trash_retention_days is not None:
                # Supply defaults to generated project schemas without changing
                # the raw cache. Old project schemas still see their old fields.
                gcp = {**gcp, "bucket": bucket.model_dump(exclude_none=True)}
                raw = {**raw, "aigear": {**aigear, "gcp": gcp}}
        return model.model_validate(raw)

    # ── Schema generation ────────────────────────────────────────────────────

    @classmethod
    def generate_env_schema(cls, forced_generate: bool = False) -> None:
        """Generate a Pydantic schema file from env.json."""
        output_path = Path.cwd() / "config_schema/env_schema.py"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        (output_path.parent / "__init__.py").touch(exist_ok=True)

        if output_path.exists() and not forced_generate:
            logger.info(f"The 'env_schema' already exists: {output_path}.")
            return

        if ENV_PATH.is_file():
            for cfg in _load_raw(ENV_PATH).get("pipelines", {}).values():
                validate_runtime(cfg)
        generate_schema(
            input_path=ENV_PATH,
            input_file_type=InputFileType.Json,
            output=output_path,
            output_model_type=DataModelType.PydanticV2BaseModel,
            class_name="EnvSchema",
            forced_generate=forced_generate,
        )
        if output_path.is_file():
            # JSON inference makes the sample count mandatory. Keep generated
            # projects loadable after removing the setting or resetting to null.
            source = output_path.read_text(encoding="utf-8")
            updated = re.sub(
                r"(?m)(^class TrainBucket\(BaseModel\):\n(?:    .*\n)*?    keep_latest: ).*$",
                r"\g<1>int | None = None", source,
            )
            if updated != source:
                output_path.write_text(updated, encoding="utf-8")

    @classmethod
    def delete_env_schema(cls) -> None:
        """Delete the generated env schema file."""
        output_path = Path.cwd() / "config_schema/env_schema.py"
        if not output_path.exists():
            logger.info(f"The 'env_schema' does not exist: {output_path}.")
            return
        output_path.unlink()
        logger.info(f"Deleted 'env_schema': {output_path}.")

    @classmethod
    def show_env_schema(cls) -> None:
        """Print the content of the generated env schema file."""
        output_path = Path.cwd() / "config_schema/env_schema.py"
        if not output_path.exists():
            logger.warning(f"The 'env_schema' does not exist: {output_path}.")
            return
        print(output_path.read_text(encoding="utf-8"))


# ─── Backwards-compatible aliases ────────────────────────────────────────────
# These allow existing code that imports AigearConfig / PipelinesConfig / EnvConfig
# to keep working without modification.


class AigearConfig:
    @classmethod
    def get_config(cls) -> Config:
        return AppConfig.aigear()


class PipelinesConfig:
    @classmethod
    def get_config(cls) -> dict:
        return AppConfig.pipelines()

    @classmethod
    def get_version_config(cls, pipeline_version: str | None = None) -> dict:
        if not pipeline_version:
            logger.info("The parameter 'pipeline_version' is empty.")
            return {}
        return AppConfig.pipeline(pipeline_version)


class EnvConfig:
    @classmethod
    def get_config_with_json(cls) -> dict:
        return AppConfig.raw()

    @classmethod
    def get_config_with_schema(cls, model: Type[T]) -> T:
        return AppConfig.raw_as(model)

    @classmethod
    def generative_env_schema(cls, forced_generate: bool = False) -> None:
        logger.info("Generating env schema...")
        AppConfig.generate_env_schema(forced_generate)
        logger.info("Env schema generation complete.")

    @classmethod
    def delete_env_schema(cls) -> None:
        logger.info("Deleting env schema...")
        AppConfig.delete_env_schema()

    @classmethod
    def show_env_schema(cls) -> None:
        AppConfig.show_env_schema()


# ─── Module-level helpers (backwards compatible) ─────────────────────────────


def get_project_name() -> str | None:
    return AppConfig.project_name()


def get_environment() -> str | None:
    return AppConfig.environment()
