"""Explicit runtime plans for ownership and storage contract tests."""
from aigear.management.pipeline_runtime import RuntimePlan, digest, process_identity


def acquire_run(owner, run_id, started_at, steps=("features", "training")):
    plan = RuntimePlan(scope="full", requested_steps=list(steps), digest=digest(steps), executor=process_identity())
    return owner.acquire(run_id, started_at, plan=plan, expected_steps=steps)
