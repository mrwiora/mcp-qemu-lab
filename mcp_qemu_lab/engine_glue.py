"""Wiring of the labtest engine into the daemon (kept apart so the core VM code does not depend on it)."""

from __future__ import annotations

from .labtest.engine import Engine, Limits
from .labtest.store import RunStore
from .manager import Manager


def make_engine(m: Manager) -> Engine:
    c = m.cfg
    limits = Limits(max_steps=c.labtest_max_steps, step_output_bytes=c.labtest_step_output_kb * 1024,
                    evidence_item_bytes=c.labtest_evidence_item_kb * 1024,
                    evidence_run_bytes=c.labtest_evidence_run_mb * 2**20,
                    bundle_bytes=c.labtest_bundle_mb * 2**20, max_vms_per_run=c.labtest_max_vms_per_run,
                    max_active_runs_per_tenant=c.labtest_max_active_runs_per_tenant)
    return Engine(m, RunStore(c.state_dir / "runs", c.runs_keep_days, c.runs_quota_mb), limits)
