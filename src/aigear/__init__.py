from importlib.metadata import version

__version__ = version("aigear")

from aigear.management.assets import Assets
from aigear.management.pipeline_runtime import PipelineRuntime
