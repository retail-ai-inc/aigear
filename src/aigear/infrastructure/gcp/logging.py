from __future__ import annotations

import json
import sys
from typing import Any

from aigear.common import run_sh


def read_logs(filter_expr: str, project_id: str, limit: int) -> list[dict[str, Any]]:
    """Read Cloud Logging entries via gcloud."""
    output = run_sh(
        [
            "gcloud",
            "logging",
            "read",
            filter_expr,
            "--project",
            project_id,
            "--limit",
            str(limit),
            "--format=json",
        ]
    )
    if not output.strip():
        return []
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        print("Cloud Logging response unreadable. Check access and query limits.", file=sys.stderr)
        return []
    return data if isinstance(data, list) else []
