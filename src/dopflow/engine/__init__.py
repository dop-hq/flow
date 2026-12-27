"""Deterministic step engine for `dop plan`, `dop run --only <TASK-ID>` and the wave run.

One module per job; `StepEngine` combines the mixins of the modules that run a task:

- `core`: `StepEngine`, a run of one task through the entry flow and the land flow, and its outcome
- `context`: the template context of a node, `when` and `requires` evaluation, prompt files
- `nodes`: node execution, exec nodes and their logs, snapshots
- `agent`: agent nodes and their harness sessions
- `routing`: account routing of agent nodes, quota waits and parking
- `edges`: `on_fail` and `on_findings` edges and findings loops
- `file_tasks`: the `file-tasks` control step, which creates board tasks from a node's task drafts
- `landing`: what a run writes back to the board and the lane
- `wave`: the wave run of a workflow with a pool, and its pools' unit runs
- `node_outputs`: a node's declared outputs, read from its text or its output files
- `run_files`: the files a run keeps beside its journal
- `resume_config`: module fingerprints and resume configuration comparison
- `plan`: the read-only plan of `dop plan` and the resume plan
- `errors`: the exceptions that end a run early
"""

from __future__ import annotations

from dopflow.choices import HarnessSwitchMode
from dopflow.engine.context import (
    eval_when,
    parse_requires,
    path_matches,
    render_template,
)
from dopflow.engine.core import RunOutcome, StepEngine
from dopflow.engine.edges import FAILURE_ERROR_MAX_CHARS, truncate_tail
from dopflow.engine.errors import IntakeRefused, ResumeConfigChanged
from dopflow.engine.node_outputs import extract_outputs
from dopflow.engine.nodes import ExecResult, ExecRunner, default_exec_runner
from dopflow.engine.plan import PlannedStep, PlanReport, ResumePlanItem, build_plan
from dopflow.engine.resume_config import module_fingerprint
from dopflow.engine.routing import SleepFn
from dopflow.engine.run_files import (
    code_checkout,
    journaled_spec,
    overtaken_unit_runs,
    resumable_workflows,
    runs_left_to_resume,
    unfinished_extends_runs,
    unfinished_merged_workflow,
)
from dopflow.engine.wave import (
    EmptyWave,
    NoWaveToResume,
    UnitEnd,
    WaveOutcome,
    WaveRefused,
    failed_wave_message,
    failed_waves,
    interrupted_wave_message,
    interrupted_waves,
    wave_lane,
)
from dopflow.outputs import DEPRECATED_OUTPUTS, OutputError

__all__ = [
    "DEPRECATED_OUTPUTS",
    "FAILURE_ERROR_MAX_CHARS",
    "EmptyWave",
    "ExecResult",
    "ExecRunner",
    "HarnessSwitchMode",
    "IntakeRefused",
    "NoWaveToResume",
    "OutputError",
    "PlanReport",
    "PlannedStep",
    "ResumeConfigChanged",
    "ResumePlanItem",
    "RunOutcome",
    "SleepFn",
    "StepEngine",
    "UnitEnd",
    "WaveOutcome",
    "WaveRefused",
    "build_plan",
    "code_checkout",
    "default_exec_runner",
    "eval_when",
    "extract_outputs",
    "failed_wave_message",
    "failed_waves",
    "interrupted_wave_message",
    "interrupted_waves",
    "journaled_spec",
    "module_fingerprint",
    "overtaken_unit_runs",
    "parse_requires",
    "path_matches",
    "render_template",
    "resumable_workflows",
    "runs_left_to_resume",
    "truncate_tail",
    "unfinished_extends_runs",
    "unfinished_merged_workflow",
    "wave_lane",
]
